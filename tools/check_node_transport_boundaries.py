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


async def check_refused_registration():
    from mino_nexus.api.ws import node as ws
    from mino_nexus.core import protocol as P
    from mino_nexus.resources.node_registry import NodeRegistry

    registry = NodeRegistry()
    node_id = "refusedfixture"
    incumbent, rejected = ws.NodeConnection(Socket()), ws.NodeConnection(Socket())
    incumbent.node_id = node_id
    req = registration(node_id)
    req.slot_managed, req.slot_generation, req.host_instance_id = True, 2, "current"
    registry.register(req, send=incumbent.request, owner_user_id="owner")
    req.slot_generation, req.host_instance_id = 1, "retired"
    identity = {"user_id": "owner", "node_id": node_id, "node_token": "", "warnings": []}
    raw = json.dumps(P.dumps(P.Envelope(type=P.MsgType.REGISTER, msg_id="stale", ts="", payload=req)))
    with patch.object(ws, "get_registry", return_value=registry), \
         patch("mino_nexus.resources.runtime_tokens.authenticate_registration", return_value=identity):
        try:
            await rejected.on_text(raw)
            response = P.loads(json.loads(rejected.ws.frames[0]))
            assert response.reply_to == "stale" and not response.payload.accepted
            assert response.payload.reason == "slot_generation_stale" and rejected.ws.close_code == 1008
            assert registry.get_node(node_id).send == incumbent.request and not incumbent._closed
        finally:
            await rejected.aclose()
            await incumbent.aclose()
    print("PASS: rejected slot takeover receives the original negative REGISTERED and only its own socket closes")


async def check_result_disposition(*, duplicate):
    from time import time
    from types import SimpleNamespace
    from mino_nexus.api.ws import node as ws
    from mino_nexus.core import protocol as P
    from mino_nexus.resources.node_registry import NodeRegistry, NodeSession

    registry = NodeRegistry()
    conn = ws.NodeConnection(Socket())
    conn.node_id = "resultfixture"
    registry._nodes[conn.node_id] = NodeSession(node_id=conn.node_id, send=conn.request, owner_user_id="owner",
        scout_process_generation="process", node_connection_generation="connection")
    clock = [100.]
    request = P.Execute(run_id="original", step_idx=5, sn="phone", capability_id="write_stop_status")
    with patch.object(ws, "get_registry", return_value=registry), \
         patch.object(ws, "time", SimpleNamespace(time=time, monotonic=lambda: clock[0])), \
         patch("mino_nexus.casework.write_reconciliation.record_late_result", return_value=True) as persist:
        pending = asyncio.create_task(conn.request(P.MsgType.EXECUTE, request, timeout=1 if duplicate else .1))
        await asyncio.wait_for(conn.ws.entered.wait(), .5)
        sent = P.loads(json.loads(conn.ws.frames[-1]))
        result = json.dumps(P.dumps(P.Envelope(type=P.MsgType.RESULT, msg_id="response", ts="",
            reply_to=sent.msg_id, payload=P.Result(run_id="original", step_idx=5, status=P.EventStatus.PASS))))
        if duplicate:
            # No event-loop yield between identical frames and request cleanup.
            await conn.on_text(result)
            await conn.on_text(result)
            assert (await pending).status == P.EventStatus.PASS
            await asyncio.gather(*conn._late_tasks)
            persist.assert_not_called()
        else:
            # Only the connection's clock advances; the in-process wire timeout still fires normally.
            clock[0] += 1000.
            assert await pending is None
            await conn.on_text(result)
            await asyncio.gather(*conn._late_tasks)
            persist.assert_called_once()
            assert persist.call_args.kwargs["receipt_id"] == sent.msg_id
        assert not conn._waiters and not conn._expired_requests and len(conn.ws.frames) == 1
        await conn.aclose()
    print("PASS:", "duplicate on-time RESULT is never a late receipt" if duplicate else
          "long request retains its original late receipt identity for a window after timeout")


async def check_pending_heartbeats():
    from mino_nexus.api.ws import node as nodes
    from mino_nexus.core import protocol as P
    from mino_nexus.resources.device_store import get_device
    from mino_nexus.resources.node_registry import NodeRegistry

    registry = NodeRegistry()

    def connection(name):
        c = nodes.NodeConnection(Socket())
        c.node_id = name
        registry.register(registration(name), send=c.request)
        return c, registry.get_node(name)

    async def send(c, live, devices, **updates):
        fields = dict(node_id=c.node_id, uptime_sec=1, device_delta=devices, executors=[],
                      executor_snapshot_version=1, runtime_capabilities=[], platform_contract_version=1,
                      node_connection_generation=live.node_connection_generation,
                      scout_process_generation=live.scout_process_generation)
        env = P.Envelope(type=P.MsgType.HEARTBEAT, ts="", msg_id="heartbeat",
                         payload=P.Heartbeat(**{**fields, **updates}))
        await c.on_text(json.dumps(P.dumps(env)))

    def device(sn, channel="connected"):
        return P.DeviceManifest(sn=sn, platform="android", channels={"adb": channel})

    with patch.object(nodes, "get_registry", return_value=registry):
        c, live = connection("coalescefixture")
        # No loop yield until the whole burst is received; the registered
        # connection's actual dispatcher and SQLite projection run afterwards.
        with patch.object(nodes, "MAX_PENDING_HEARTBEAT_DEVICES", 2):
            await send(c, live, [device("device-A")], busy=True)
            await send(c, live, [device("device-B")])
            previous_seen = live.last_seen
            await send(c, live, [device("retired-device")], node_connection_generation="old")
            await send(c, live, [device("old-process")], scout_process_generation="old")
            await send(c, live, [device("missing-epoch")], execution_binding_version=1, node_connection_generation="")
            assert live.last_seen == previous_seen
            await send(c, live, [device("device-A", "disconnected")])
            await send(c, live, [], active_runs=["newest"])
            await asyncio.wait_for(c._heartbeat_task, 2)
            assert set(live.devices) == {"device-A", "device-B"}
            assert live.devices["device-A"].channels == {"adb": "disconnected"}
            assert not live.busy and live.active_runs == ["newest"]
            assert get_device("device-B")["current_scout_id"] == c.node_id
        await c.aclose()

        from mino_nexus.core.capability_epoch import capability_revision
        c, live = connection("capburstfixture")
        executors = [P.ExecutorManifest("adb", True)]
        capabilities = [{"id": "probe", "executor": "adb", "platform": "android"}]
        rev_a, rev_b = capability_revision(executors, capabilities), capability_revision([], [])
        await send(c, live, [], executors=executors, runtime_capabilities=capabilities,
                   plugins=[{"class": "mail", "id": "gmail", "configured": True}], plugins_ready=True,
                   execution_binding_version=1, capability_revision=rev_a)
        await send(c, live, [], execution_binding_version=1, capability_revision=rev_b)
        await asyncio.wait_for(c._heartbeat_task, 2)
        assert live.capability_revision == rev_b and live.execution_binding_version == 1
        assert live.runtime_capabilities == [] and not live.executors
        assert live.plugins[0]["id"] == "gmail" and live.plugins_ready is None
        await send(c, live, [], execution_binding_version=1, capability_revision=rev_b)
        await send(c, live, [], execution_binding_version=1, capability_revision=rev_a)
        await asyncio.wait_for(c._heartbeat_task, 2)
        assert live.execution_binding_version == 0 and not live.capability_revision
        await c.aclose()

        for index, invalid in enumerate(({"executor_snapshot_version": 0}, {"executors": None},
                                         {"runtime_capabilities": None}, {"runtime_capabilities": [{}]})):
            for before_valid in (False, True):
                c, live = connection(f"badcap{index}{int(before_valid)}")
                if not before_valid:
                    await send(c, live, [device("pending")])
                await send(c, live, [device("bad-source")], **invalid)
                assert c.ws.close_code == 1008 and not live.devices and c._pending_heartbeat is None
                await c.aclose()
        for kind in ("count", "bytes", "duplicate", "slot"):
            c, live = connection("limitfixture" + kind)
            other = device("limit-B")
            with patch.object(nodes, "MAX_PENDING_HEARTBEAT_DEVICES", 1):
                await send(c, live, [device("limit-A")])
                if kind == "count":
                    await send(c, live, [other])
                elif kind == "bytes":
                    manifest = device("limit-A")
                    manifest.readiness = {"stages": [{"detail": "诊断" * 2048}]}
                    with patch.object(nodes, "MAX_PENDING_DEVICE_BYTES", 4096):
                        await send(c, live, [manifest])
                elif kind == "duplicate":
                    await send(c, live, [device("limit-A"), device("limit-A")])
                else:
                    await send(c, live, [other], slot_generation=2)
            assert c.ws.close_code == (1013 if kind in {"count", "bytes"} else 1008)
            assert c._pending_heartbeat is None and not live.devices
            await c.aclose()
    print("PASS: pending heartbeats preserve independent deltas/tombstones and latest snapshot; "
          "retired epochs discarded, queue bounds and invalid slot/duplicate SN force re-registration")
    print("PASS: capability revisions and plugin readiness follow the original latest snapshot; "
          "incomplete or invalid executor/capability frames cannot contribute queued device deltas")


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
        asyncio.run(check_refused_registration())
        asyncio.run(check_result_disposition(duplicate=True))
        asyncio.run(check_result_disposition(duplicate=False))
        asyncio.run(check_pending_heartbeats())
        asyncio.run(check_observers())
        check_registry()
        check_sqlite()
