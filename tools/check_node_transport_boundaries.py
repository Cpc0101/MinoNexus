#!/usr/bin/env python3
"""Disposable socket, registry projection and SQLite connection-boundary checks."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class Socket:
    def __init__(self):
        self.frames = []
        self.active = self.maximum_active = 0
        self.entered = asyncio.Event()
        self.released = asyncio.Event()
        self.released.set()
        self.closed = asyncio.Event()
        self.close_code = None

    async def send_text(self, raw):
        self.active += 1
        self.maximum_active = max(self.active, self.maximum_active)
        try:
            self.entered.set()
            await self.released.wait()
            self.frames.append(raw)
        finally:
            self.active -= 1

    async def close(self, *, code, reason):
        assert not self.active, "Close overlapped an active send"
        self.close_code = code
        self.closed.set()


def registration(node_id, *, caps=(), devices=(), version=1):
    from mino_nexus.core import protocol as P
    return P.Register(node_id=node_id, token="fixture", platform="", scout_version="fixture",
        platform_contract_version=1, host={"os": "mac"}, arch="arm64",
        scout_process_generation="one-process", account_isolation_version=1,
        executors=[], runtime_capabilities=list(caps), devices=list(devices), record_api_version=version)


async def check_socket():
    from mino_nexus.api.ws import frame_writer, node as nodes
    from mino_nexus.core import protocol as P
    from mino_nexus.loop.script_dispatch import _web_runtime_capability_error
    from mino_nexus.resources.node_registry import NodeRegistry

    socket = Socket()
    socket.released.clear()
    writer = frame_writer.FrameWriter(socket)
    with patch.object(frame_writer, "MAX_PENDING_FRAMES", 2):
        first = asyncio.create_task(writer.send("first"))
        await asyncio.wait_for(socket.entered.wait(), 1)
        second = asyncio.create_task(writer.send("second"))
        await asyncio.sleep(0)
        try:
            await writer.send("over budget")
        except frame_writer.FrameUnavailable:
            pass
        else:
            raise AssertionError("Outbound frame queue exceeded its admission limit")
        socket.released.set()
        await asyncio.wait_for(asyncio.gather(first, second), 1)
    assert socket.frames == ["first", "second"] and socket.maximum_active == 1
    socket.released.clear()
    with patch.object(frame_writer, "SEND_TIMEOUT_SEC", 0.05):
        try:
            await asyncio.wait_for(writer.send("too slow"), 1)
        except TimeoutError:
            assert not socket.active and not writer._pending
        else:
            raise AssertionError("A stalled frame did not respect its deadline")
    print("PASS: per-socket ordered frames, bounded queue and send deadline")

    registry = NodeRegistry()
    node_id = "socketfixture"
    first, second, third = [nodes.NodeConnection(Socket()) for _ in range(3)]
    caps = [{"id": "web.capabilities", "executor": "playwright", "platform": "web",
             "contract_version": 1, "features": [*P.WEB_CAPABILITIES, "future_feature"]}]
    request = P.Envelope(type=P.MsgType.REGISTER, msg_id="register", ts="",
        payload=registration(node_id, caps=caps, version=2))
    raw = json.dumps(P.dumps(request))
    identity = {"user_id": "fixture-owner", "node_id": node_id, "node_token": "", "warnings": []}
    installed = registry.register_connection
    first_replacement_pending = threading.Event()
    release_first_replacement = threading.Event()

    def delay_return(*args, **kwargs):
        result = installed(*args, **kwargs)
        if kwargs["send"] == second.request:
            first_replacement_pending.set()
            assert release_first_replacement.wait(3)
        return result

    with patch.object(nodes, "get_registry", return_value=registry), \
            patch.object(registry, "register_connection", side_effect=delay_return), \
            patch("mino_nexus.resources.runtime_tokens.authenticate_registration", return_value=identity), \
            patch("mino_nexus.loop.allure_reports.recover_for_node"):
        await first.on_text(raw)
        initial = P.loads(json.loads(first.ws.frames[-1])).payload
        assert initial.accepted and registry.get_node(node_id).record_api_version == 1
        assert not _web_runtime_capability_error(registry.get_node(node_id), "web", ["navigation"])
        assert _web_runtime_capability_error(registry.get_node(node_id), "web", ["future_feature"]) == (
            "web_runtime_capability_unsupported")
        first.ws.entered.clear()
        awaiting_reply = asyncio.create_task(first.request(P.MsgType.EXECUTE, P.Execute(
            run_id="reply-pending-attempt", step_idx=1, sn="fixture", capability_id="record.status"), timeout=30))
        await asyncio.wait_for(first.ws.entered.wait(), 1)
        first.ws.entered.clear()
        first.ws.released.clear()
        pending = asyncio.create_task(first.request(P.MsgType.EXECUTE, P.Execute(
            run_id="original-attempt", step_idx=2, sn="fixture", capability_id="record.status"), timeout=30))
        await asyncio.wait_for(first.ws.entered.wait(), 1)
        replacing = asyncio.create_task(second.on_text(raw))
        try:
            assert await asyncio.to_thread(first_replacement_pending.wait, 1)
            await asyncio.wait_for(first.ws.closed.wait(), 1)
            assert await asyncio.wait_for(pending, 1) is None and first.ws.close_code == 1008
            assert await asyncio.wait_for(awaiting_reply, 1) is None
            await third.on_text(raw)
            latest = P.loads(json.loads(third.ws.frames[-1])).payload
            assert latest.accepted and latest.node_connection_generation != initial.node_connection_generation
            assert latest.node_connection_generation == registry.get_node(node_id).node_connection_generation
            assert registry.get_node(node_id).send == third.request
        finally:
            release_first_replacement.set()
            await asyncio.wait_for(replacing, 2)
        assert not second.ws.frames and second.ws.close_code == 1008
        await first.aclose()
        await second.aclose()
        assert registry.get_node(node_id).send == third.request
        incompatible = nodes.NodeConnection(Socket())
        bad = P.dumps(request)
        bad["payload"]["protocol_version"] = P.PROTOCOL_VERSION + 1
        await incompatible.on_text(json.dumps(bad))
        assert incompatible.ws.close_code == 1008 and not incompatible.ws.frames
        assert registry.get_node(node_id).send == third.request
        await third.aclose()
    print("PASS: replacement cancels blocked send, retires old socket and binds ACK to the current registration; versions fail closed")


async def check_observers():
    from mino_nexus.api.ws.observer_dispatch import ObserverDispatcher

    slow, fast, foreign = Socket(), Socket(), Socket()
    slow.released.clear()
    hub = ObserverDispatcher(asyncio.get_running_loop(), lambda route: "owner",
                             lambda tokens: {token: token for token in tokens})
    for socket, uid in ((slow, "owner"), (fast, "owner"), (foreign, "other-owner")):
        hub.attach(socket, uid, uid)
    try:
        hub.offer({"type": "agent_step", "data": {"run_id": "fixture"}}, "owner")
        await asyncio.wait_for(slow.entered.wait(), 1)
        await asyncio.wait_for(fast.entered.wait(), 1)
        assert fast.frames and not foreign.frames
    finally:
        await hub.stop()
    print("PASS: a slow observer does not block eligible peers or deliver to other users")


def check_registry():
    from mino_nexus.contract import runs
    from mino_nexus.core import protocol as P
    from mino_nexus.core.database import engine
    from mino_nexus.resources.device_store import get_device
    from mino_nexus.resources.node_registry import NodeRegistry

    registry = NodeRegistry()
    node_a, node_b, sn = "lockednode", "othernode", "shared-device"
    adb = P.DeviceManifest(sn=sn, platform="android", channels={"adb": "connected"})
    registry.register(registration(node_a, devices=[adb]), send=lambda *_: None)
    registry.register(registration(node_b), send=lambda *_: None)
    live_a = registry.get_node(node_a)
    entered = threading.Event()
    original = live_a.persist_snapshot

    def observed_persist():
        entered.set()
        original()

    def heartbeat(node, *, devices=()):
        registry.heartbeat(P.Heartbeat(node_id=node, uptime_sec=1, busy=False, active_runs=[],
            runtime_capabilities=[], executors=[],
            executor_snapshot_version=1, platform_contract_version=1, device_delta=list(devices)))

    with ThreadPoolExecutor(max_workers=3) as pool, patch.object(live_a, "persist_snapshot", observed_persist):
        with engine.connect() as writer:
            writer.exec_driver_sql("BEGIN IMMEDIATE")
            workload = pool.submit(heartbeat, node_a)
            try:
                assert entered.wait(2)
                assert not workload.done(), "Fixture did not hold the write transaction"
                readers = pool.submit(registry.nodes)
                assert len(readers.result(timeout=1)) == 2
                pool.submit(registry.note_host_mode, node_b, "asleep").result(timeout=1)
                assert registry.get_node(node_b).host["mode"] == "asleep"
            finally:
                writer.rollback()
            workload.result(timeout=3)

    heartbeat(node_b, devices=[adb])
    late = P.DeviceManifest(sn=sn, platform="android", channels={"adb": "disconnected"})
    heartbeat(node_a, devices=[late])
    assert registry.resolve(sn)[0].node_id == node_b and get_device(sn)["current_scout_id"] == node_b
    with patch.object(runs, "running_run_ids_for_sns", return_value=["original-run"]) as indexed:
        assert registry.disconnect(node_b) == ["original-run"]
        indexed.assert_called_once_with((sn,))
    print("PASS: actual blocked SQLite writer does not hold the registry lock; ordered device projection and batched disconnect index")


def check_sqlite():
    from mino_nexus.core import database, sqlite_writer_observation
    statements = []

    class TracedConnection(sqlite3.Connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.set_trace_callback(statements.append)

    with patch.object(sqlite_writer_observation, "configured_factory", return_value=TracedConnection):
        engine = database._build_engine()
    try:
        for _ in range(3):
            with engine.connect() as db:
                assert db.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
                assert db.exec_driver_sql("PRAGMA synchronous").scalar_one() == 1
                assert db.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 30000
        assert statements.count("PRAGMA journal_mode=WAL") == 0
        assert statements.count("PRAGMA synchronous=NORMAL") == 1
        assert statements.count("PRAGMA busy_timeout=30000") == 1
    finally:
        engine.dispose()

    print("PASS: WAL persists and configure-on-connect PRAGMAs are reused across checkouts")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mino-node-transport-") as directory:
        root = Path(directory)
        os.environ.update(MINO_NEXUS_DATA_DIR=directory, MINO_NEXUS_DEV_DATA_DIR=directory, MINO_NEXUS_MDNS="0")
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db
        assert DB_PATH.parent.resolve() == root.resolve()
        ensure_db()
        asyncio.run(check_socket())
        asyncio.run(check_observers())
        check_registry()
        check_sqlite()
