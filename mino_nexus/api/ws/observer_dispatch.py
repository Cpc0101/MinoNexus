"""Bounded, lossy refresh notifications; durable execution data is read through HTTP."""
from __future__ import annotations

import asyncio
from collections import OrderedDict, defaultdict
from contextvars import Context
from dataclasses import dataclass, field
import json
import threading
from typing import Any

from mino_nexus.api.ws.frame_writer import FrameWriter
from mino_nexus.core.log import SLog

MAX_INGRESS = 256
MAX_PER_SOCKET = 32
MAX_NOTICE_BYTES = 128 * 1024
ROUTE_BATCH_SIZE = 32
COALESCE_SEC = 0.025
AUTH_SWEEP_SEC = 5.0
TAG = "Observers"
SHARED_DEVICE = object()


@dataclass(frozen=True)
class Notice:
    key: tuple[str, ...]
    route: tuple[str, str, str, str]
    text: str
    refresh: bool


@dataclass(eq=False)
class ObserverClient:
    socket: Any
    token: str
    owner: str
    writer: FrameWriter
    pending: OrderedDict[tuple[str, ...], Notice] = field(default_factory=OrderedDict)
    unverified: bool = True
    sending: asyncio.Task | None = None


class ObserverDispatcher:
    def __init__(self, loop, resolve_owner, session_owners):
        self._loop = loop
        self._resolve_owner = resolve_owner
        self._session_owners = session_owners
        self._lock = threading.Lock()
        self._ingress: OrderedDict[tuple[str, ...], Notice] = OrderedDict()
        self._reset_owners: set[str] = set()
        self._reset_all = False
        self._wake_scheduled = False
        self._accepting = True
        self._wake = asyncio.Event()
        self._clients: dict[Any, ObserverClient] = {}
        self._closing: set[asyncio.Task] = set()
        self._pump = loop.create_task(self._run(), context=Context())

    def offer(self, payload: dict[str, Any], publisher: str) -> None:
        event_type = str(payload.get("type") or "")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        run = str(data.get("task_id") or data.get("run_id") or "").split("::", 1)[0]
        # An execution notice never inherits a physical device's shared visibility.
        device_notice = not run and event_type not in {"agent_step", "testing_task"}
        route = (run, str(data.get("node_id") or "") if device_notice else "",
                 str(data.get("sn") or "") if device_notice else "", publisher)
        event = str(data.get("event") or "") if event_type == "testing_task" else ""
        app = str(data.get("app_id") or "") if event_type == "testing_task" else ""
        key = (event_type, event, app, *route)
        refresh = event_type == "testing_task" and event in {"case_finished", "task_finished"}
        raw = json.dumps({k: v for k, v in payload.items() if k != "_execution_owner"}, ensure_ascii=False, default=str)
        oversized = len(raw.encode()) > MAX_NOTICE_BYTES
        with self._lock:
            if not self._accepting:
                return
            if oversized:
                if not refresh:
                    return
                self._mark_reset(publisher)
            else:
                self._ingress.pop(key, None)
                if len(self._ingress) >= MAX_INGRESS:
                    expendable = next((k for k, item in self._ingress.items() if not item.refresh), None)
                    if expendable is not None:
                        self._ingress.pop(expendable)
                    elif not refresh:
                        return
                    else:
                        _, dropped = self._ingress.popitem(last=False)
                        self._mark_reset(dropped.route[3])
                self._ingress[key] = Notice(key, route, raw, refresh)
            if not self._wake_scheduled:
                self._wake_scheduled = True
                self._loop.call_soon_threadsafe(self._wake.set, context=Context())

    def _mark_reset(self, publisher: str):
        if not publisher or len(self._reset_owners) >= MAX_INGRESS:
            self._reset_all = True
            self._reset_owners.clear()
        elif not self._reset_all:
            self._reset_owners.add(publisher)

    def _take(self):
        with self._lock:
            notices = [self._ingress.popitem(last=False)[1] for _ in range(min(ROUTE_BATCH_SIZE, len(self._ingress)))]
            if self._ingress:
                self._wake.set()
            else:
                self._wake_scheduled = False
            owners, reset_all = self._reset_owners, self._reset_all
            self._reset_owners, self._reset_all = set(), False
        return notices, owners, reset_all

    def attach(self, socket, token: str, owner: str) -> ObserverClient:
        client = ObserverClient(socket, token.strip(), owner, FrameWriter(socket))
        self._clients[socket] = client
        self._wake.set()
        return client

    def contains(self, client: ObserverClient) -> bool:
        return self._clients.get(client.socket) is client

    def detach(self, client: ObserverClient) -> bool:
        if not self.contains(client):
            return False
        self._clients.pop(client.socket)
        client.pending.clear()
        client.writer.stop()
        if client.sending is not None and client.sending is not asyncio.current_task():
            client.sending.cancel()
        return True

    def close(self, client: ObserverClient, *, code: int, reason: str):
        if not self.detach(client):
            return None
        closing = self._loop.create_task(client.writer.close(code=code, reason=reason))
        self._closing.add(closing)
        closing.add_done_callback(self._closing.discard)
        return closing

    async def revoke(self, *, token: str = "", owner: str = ""):
        if not (token or owner):
            return
        tasks = [self.close(client, code=1008, reason="登录已失效") for client in tuple(self._clients.values())
                 if (token and client.token == token) or (owner and client.owner == owner)]
        await asyncio.gather(*(asyncio.shield(task) for task in tasks if task is not None))

    async def stop(self):
        with self._lock:
            self._accepting = False
            self._ingress.clear()
            self._reset_owners.clear()
        self._pump.cancel()
        await asyncio.gather(self._pump, return_exceptions=True)
        for client in tuple(self._clients.values()):
            self.close(client, code=1012, reason="服务正在重启")
        await asyncio.gather(*self._closing, return_exceptions=True)

    def _project(self, notices: list[Notice]):
        owners = {}
        for item in notices:
            if item.route not in owners:
                try:
                    owners[item.route] = self._resolve_owner(item.route)
                except Exception as exc:
                    owners[item.route] = ""
                    SLog.w(TAG, f"实时归属核验失败: {type(exc).__name__}")
        return [(owners[item.route], item) for item in notices if owners[item.route]]

    def _enqueue(self, client: ObserverClient, item: Notice):
        client.pending.pop(item.key, None)
        if len(client.pending) >= MAX_PER_SOCKET:
            expendable = next((k for k, old in client.pending.items() if not old.refresh), None)
            if expendable is not None:
                client.pending.pop(expendable)
            elif not item.refresh:
                return
            else:
                self.close(client, code=1013, reason="实时刷新落后，请重连")
                return
        client.pending[item.key] = item

    async def _send(self, client: ObserverClient, item: Notice):
        try:
            await client.writer.send(item.text, current=lambda: self.contains(client))
        except Exception:
            self.close(client, code=1013, reason="实时消息发送暂不可用")
        finally:
            client.sending = None
            if self.contains(client) and client.pending:
                self._wake.set()

    async def _run(self):
        sweep_at = self._loop.time() + AUTH_SWEEP_SEC
        while True:
            try:
                async with asyncio.timeout(max(0, sweep_at - self._loop.time())):
                    await self._wake.wait()
                await asyncio.sleep(COALESCE_SEC)
            except TimeoutError:
                pass
            self._wake.clear()
            sweep = self._loop.time() >= sweep_at
            if sweep:
                sweep_at = self._loop.time() + AUTH_SWEEP_SEC
            notices, lost_owners, lost_all = self._take()
            if lost_all or lost_owners:
                for client in tuple(self._clients.values()):
                    if lost_all or client.owner in lost_owners:
                        self.close(client, code=1013, reason="实时刷新落后，请重连")
            if notices and self._clients:
                projected = await asyncio.to_thread(self._project, notices)
                clients = tuple(self._clients.values())
                by_owner = defaultdict(list)
                for client in clients:
                    by_owner[client.owner].append(client)
                for owner, item in projected:
                    for client in clients if owner is SHARED_DEVICE else by_owner.get(owner, ()):
                        if self.contains(client):
                            self._enqueue(client, item)
            candidates = [client for client in self._clients.values()
                          if sweep or client.unverified or (client.pending and client.sending is None)]
            if not candidates:
                continue
            try:
                owners = await asyncio.to_thread(self._session_owners, tuple({client.token for client in candidates}))
            except Exception as exc:
                SLog.w(TAG, f"实时会话核验暂不可用: {type(exc).__name__}")
                # Keep the sockets, but withhold every frame until authorization succeeds.
                # The next sweep retries even if no new notices arrive.
                await asyncio.sleep(min(AUTH_SWEEP_SEC, 1.0))
                continue
            for client in candidates:
                if not self.contains(client):
                    continue
                if owners.get(client.token) != client.owner:
                    self.close(client, code=1008, reason="登录已失效")
                    continue
                client.unverified = False
                if client.pending and client.sending is None:
                    _, item = client.pending.popitem(last=False)
                    client.sending = self._loop.create_task(self._send(client, item))
