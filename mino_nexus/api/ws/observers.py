"""用户实时通道：认证连接、归属过滤、吊销后不再发送。"""
from __future__ import annotations

import asyncio
import json
import platform
from typing import Any

from fastapi import Query, WebSocket, WebSocketDisconnect

from mino_nexus.api.ws.observer_dispatch import ObserverDispatcher, SHARED_DEVICE
from mino_nexus.platform import auth_store
from mino_nexus.core.log import SLog
from mino_nexus.core.mdns import mdns_status, public_urls
from mino_nexus.resources.node_registry import get_registry
from mino_nexus.resources.ui_devices import ui_devices, ui_nodes
from mino_nexus.api.ws.node import NEXUS_VERSION

TAG = "Observers"

_DISPATCHER: ObserverDispatcher | None = None


def set_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _DISPATCHER
    _DISPATCHER = ObserverDispatcher(loop, _event_owner, auth_store.observer_session_owners)


async def stop() -> None:
    global _DISPATCHER
    dispatcher, _DISPATCHER = _DISPATCHER, None
    if dispatcher is not None:
        await dispatcher.stop()


async def revoke(*, token: str = "", owner: str = "") -> None:
    dispatcher = _DISPATCHER
    if dispatcher is not None:
        await dispatcher.revoke(token=token.strip(), owner=owner)


def broadcast_sync(payload: dict[str, Any]) -> None:
    from mino_nexus.platform.identity import current_user_id
    dispatcher = _DISPATCHER
    if dispatcher is not None:
        try:
            dispatcher.offer(payload, current_user_id())
        except Exception as exc:
            SLog.d(TAG, f"broadcast_sync failed: {type(exc).__name__}")


from mino_nexus.contract.events import register_event_sink

register_event_sink(broadcast_sync)


def _event_owner(route: tuple[str, str, str, str]) -> str | object:
    from mino_nexus.casework import run_store
    from mino_nexus.resources.access_scope import device_owner_id, is_physical_device, node_owner_id

    rid, node_id, sn, publisher = route
    if rid:
        doc = run_store.get(rid)
        owner = str((doc or {}).get("owner_user_id") or "")
        return owner if not publisher or owner == publisher else ""
    # Physical devices, unlike their execution history, are shared by authenticated users.
    if sn and is_physical_device(sn):
        return SHARED_DEVICE
    if node_id:
        return node_owner_id(node_id)
    if sn:
        return device_owner_id(sn)
    return publisher


def _reply(req_id: str, action: str, data: Any = None, *, code: int = 200, msg: str = "") -> dict[str, Any]:
    body: dict[str, Any] = {"req_id": req_id, "action": action, "code": code, "ok": code == 200}
    if msg:
        body["msg"] = msg
    if data is not None:
        body["data"] = data
    return body


def _server_info() -> dict[str, Any]:
    from mino_nexus.platform.identity import current_user_id
    nodes = [n for n in get_registry().nodes() if n.owner_user_id == current_user_id()]
    urls = public_urls()
    return {
        "hostname": platform.node(),
        "service": "MinoNexus",
        "version": NEXUS_VERSION,
        "role": "nexus",
        "lan_host": urls["lan_host"],
        "http_url": urls["http_url"],
        "node_ws_url": urls["node_ws_url"],
        "candidate_urls": [urls["http_url"]] if urls["http_url"] else [],
        "token": "",
        "mdns": mdns_status(),
        "node_count": len(nodes),
        "nodes_alive": sum(1 for n in nodes if n.alive),
    }


def _node_status(sess: dict[str, Any]) -> dict[str, Any]:
    from mino_nexus.resources.node_store import filter_nodes
    nodes = filter_nodes(ui_nodes(), sess)
    return {"role": "nexus", "connected": True, "is_master": True, "candidates": [], "sn": "",
            "node_count": len(nodes), "nodes_alive": sum(bool(n.get("online")) for n in nodes), "nodes": nodes}


def handle_action(action: str, payload: dict[str, Any], sess: dict[str, Any]) -> dict[str, Any]:
    if action == "get_server_info":
        return {"code": 200, "data": _server_info()}
    if action == "get_node_status":
        return {"code": 200, "data": _node_status(sess)}
    if action == "get_device_list":
        return {"code": 200, "data": ui_devices()}
    if action in ("join_cluster", "leave_cluster", "update_server_config"):
        return {"code": 400, "msg": "本版本不支持集群配网。Nexus 地址在构建时写死。"}
    return {"code": 404, "msg": f"未实现的动作：{action}"}


def register_routes(app: Any) -> None:
    @app.websocket("/ws")
    async def ui_endpoint(websocket: WebSocket, token: str = Query(default="")) -> None:
        from mino_nexus.core.browser_origins import browser_origin_allowed
        if not browser_origin_allowed(websocket.headers.get("origin"), (websocket.scope.get("server") or ("",))[0], str(websocket.url.replace(scheme="https" if websocket.url.scheme == "wss" else "http", path="", query=""))):
            await websocket.close(code=1008, reason="工作台来源未获允许")
            return
        await websocket.accept()
        sess = await asyncio.to_thread(auth_store.session_of, token)
        if not sess or not sess.get("user_id"):
            await websocket.close(code=1008, reason="请先登录")
            return
        uid = str(sess["user_id"])
        dispatcher = _DISPATCHER
        if dispatcher is None:
            await websocket.close(code=1013, reason="实时通道暂不可用")
            return
        client = dispatcher.attach(websocket, token, uid)
        writer = client.writer
        SLog.i(TAG, f"UI 连入 logged_in={bool(sess)}")
        try:
            while True:
                raw = await websocket.receive_text()
                sess = await asyncio.to_thread(auth_store.session_of, token)
                if not dispatcher.contains(client):
                    break
                if not sess or str(sess.get("user_id") or "") != uid:
                    closing = dispatcher.close(client, code=1008, reason="登录已失效")
                    if closing is not None:
                        await asyncio.shield(closing)
                    break
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    await writer.send(json.dumps({"code": 400, "msg": "无效 JSON"}, ensure_ascii=False))
                    continue
                if not isinstance(msg, dict):
                    continue
                req_id = str(msg.get("req_id") or "")
                action = str(msg.get("action") or msg.get("type") or "")
                from mino_nexus.platform.identity import execution_user
                with execution_user(uid):
                    result = await asyncio.to_thread(handle_action, action, msg, sess)
                await writer.send(json.dumps(
                    _reply(req_id, action, result.get("data"), code=int(result.get("code") or 200), msg=str(result.get("msg") or "")),
                    ensure_ascii=False,
                ))
        except WebSocketDisconnect:
            SLog.i(TAG, "UI 断开")
        except Exception as exc:
            if dispatcher.contains(client):
                SLog.e(TAG, f"UI 连接异常: {type(exc).__name__}")
                closing = dispatcher.close(client, code=1013, reason="实时消息发送暂不可用")
                if closing is not None:
                    await asyncio.shield(closing)
        finally:
            dispatcher.detach(client)
