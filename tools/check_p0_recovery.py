#!/usr/bin/env python3
"""Inject socket/worker stalls; use production MCP routes with disposable SQLite."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class Socket:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.messages = []
        self.failure = False

    async def send_text(self, raw):
        self.messages.append(json.loads(raw))
        self.started.set()
        if self.failure:
            raise OSError("injected send failure")
        await self.release.wait()


async def check_transport():
    from mino_nexus.api.ws import node as ws
    from mino_nexus.core import protocol as P
    from mino_nexus.resources.node_registry import NodeRegistry, NodeSession

    registry = NodeRegistry()
    for mode in ("timeout", "cancel", "failure", "reply_timeout", "success"):
        socket = Socket()
        conn = ws.NodeConnection(socket)
        conn.node_id = "fixture-node"
        registry._nodes[conn.node_id] = NodeSession(node_id=conn.node_id, send=conn.request,
            owner_user_id="fixture-owner", scout_process_generation="process", node_connection_generation="connection")
        request = P.Execute(run_id="original-task", step_idx=7, sn="fixture-sn", capability_id="record.status")
        if mode in {"reply_timeout", "success"}:
            socket.release.set()
        socket.failure = mode == "failure"
        with patch.object(ws, "get_registry", return_value=registry):
            task = asyncio.create_task(conn.request(P.MsgType.EXECUTE, request, timeout=.08))
            await asyncio.wait_for(socket.started.wait(), 1)
            if mode == "cancel":
                task.cancel()
            if mode == "success":
                sent = socket.messages[0]
                response = P.Envelope(type=P.MsgType.RESULT, msg_id="reply", ts="", reply_to=sent["msg_id"],
                    payload=P.Result(run_id=request.run_id, step_idx=request.step_idx, status=P.EventStatus.PASS))
                await conn.on_text(json.dumps(P.dumps(response)))
            result = await asyncio.wait_for(task, 1)
            assert not conn._waiters and not conn._request_identities, mode
            assert len(socket.messages) == 1, "Transport replayed a request"
            if mode == "success":
                assert isinstance(result, P.Result) and not conn._expired_requests
            else:
                assert result is None and len(conn._expired_requests) == 1, mode
                receipt, identity = next(iter(conn._expired_requests.items()))
                assert (identity["run_id"], identity["step_idx"]) == ("original-task", 7)
                observed = []
                async def reconcile(original, response, receipt_id):
                    observed.append((original, response, receipt_id))
                    conn._reconciling.discard(receipt_id)
                with patch.object(conn, "_record_late_result", side_effect=reconcile):
                    late = P.Envelope(type=P.MsgType.RESULT, msg_id="late", ts="", reply_to=receipt,
                        payload=P.Result(run_id="original-task", step_idx=8, status=P.EventStatus.PASS))
                    await conn.on_text(json.dumps(P.dumps(late)))
                    assert not observed
                    late.payload.step_idx = 7
                    await conn.on_text(json.dumps(P.dumps(late)))
                    await asyncio.gather(*conn._late_tasks)
                assert len(observed) == 1 and observed[0][2] == receipt
    print("PASS: stalled send, send cancellation/failure, response timeout, original late identity and success cleanup")


def check_bridge():
    from mino_nexus.core import async_util

    loop = asyncio.new_event_loop()
    blocked, release = threading.Event(), threading.Event()
    executed = []
    def block_loop():
        blocked.set()
        assert release.wait(5)
    loop.call_soon(block_loop)
    thread = threading.Thread(target=loop.run_forever, name="fixture-stalled-loop", daemon=True)
    thread.start()
    assert blocked.wait(1)
    original_loop = async_util._MAIN_LOOP
    async_util.set_main_loop(loop)
    async def action():
        executed.append(True)
        return "unexpected"
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(async_util.run_sync, action(), timeout=.08)
            try:
                pending.result(timeout=1)
            except TimeoutError:
                assert pending.done(), "Synchronous worker is still blocked"
            else:
                raise AssertionError("Bridge ignored its deadline")
        release.set()
        asyncio.run_coroutine_threadsafe(asyncio.sleep(.01), loop).result(timeout=1)
        assert not executed, "Queued action executed after bridge cancellation"
    finally:
        release.set()
        async_util.set_main_loop(original_loop)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        assert not thread.is_alive()
        loop.close()
    async def local():
        await asyncio.Event().wait()
    async_util.set_main_loop(None)
    try:
        try:
            async_util.run_sync(local(), timeout=.03)
        except TimeoutError:
            pass
        else:
            raise AssertionError("Local bridge ignored its deadline")
    finally:
        async_util.set_main_loop(original_loop)
    print("PASS: bridge deadline frees the caller during a stalled event loop; cancelled queued action never dispatches")


async def check_recovery():
    from fastapi import FastAPI
    import httpx
    from mino_nexus.api import rMcp, rCaseRunner
    from mino_nexus.api.ws import node as ws
    from mino_nexus.assistant import assistant_tools
    from mino_nexus.casework import run_store
    from mino_nexus.core import async_util, protocol as P
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.device_reservation import DeviceReservation
    from mino_nexus.models.execution_resource import ExecutionResource
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.platform.identity import current_user_id, execution_user

    owner, task_id, session_id, attempt_id = "fixture-owner", "original-task", "original-session", "original-attempt"
    with execution_user(owner):
        run_store.put({"run_id": task_id, "owner_user_id": owner, "status": "running",
            "project_id": "fixture-project", "app_id": "fixture-app", "sn": "fixture-sn", "platform": "android",
            "resource_isolated": True, "cases": [{"case_id": "C1", "sn": "fixture-sn", "status": "running",
                "report_run_id": session_id, "execution_unit_id": "original-unit", "attempt_id": attempt_id,
                "execution_started": "unknown", "resource_isolated": True}]})
        with session_scope() as db:
            db.add(ScoutRecord(session_id=session_id, attempt_id=attempt_id, task_id=task_id,
                owner_user_id=owner, node_id="fixture-node", case_id="C1", sn="fixture-sn", status="running",
                summary_version=1, updated_at="2026-12-09T00:00:00+00:00",
                payload={"platform": "android"}, context={}, summary={"sealed": False, "execution_started": "unknown"}))
            db.add(ExecutionResource(resource_key="device:fixture-sn", project_id="fixture-project", owner_user_id=owner,
                run_id=task_id, execution_unit_id="original-unit", attempt_id=attempt_id, sn="fixture-sn",
                epoch=7, state="isolated", expires_at=0))
            assert db.get(DeviceReservation, "device:fixture-sn").run_id == task_id

    app = FastAPI()
    app.include_router(rMcp.router)
    app.include_router(rCaseRunner.router)
    app.dependency_overrides[rCaseRunner.current_session] = lambda: {"user_id": current_user_id()}
    original_app = assistant_tools._APP
    assistant_tools.bind_app(app)
    release = threading.Event()
    entered = {name: 0 for name in ("device_list", "session_events", "debug_case_close")}
    guard = threading.Lock()
    original_handle = rMcp._handle_owned
    def handle(uid, msg, scope):
        name = (msg.get("params") or {}).get("name")
        if name in entered:
            with guard:
                entered[name] += 1
            assert release.wait(10)
            return {"jsonrpc": "2.0", "id": msg["id"], "result": {"fixture": True}}
        if name == "debug_case_cancel":
            return {"jsonrpc": "2.0", "id": msg["id"], "result": {"cancel_lane_available": True}}
        return original_handle(uid, msg, scope)

    socket = Socket()
    conn = ws.NodeConnection(socket)
    wire = None
    held = []
    latencies = {}
    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(rMcp, "_handle_owned", side_effect=handle))
            stack.enter_context(patch.object(rMcp.assistant_store, "resolve_probe_token", return_value=False))
            stack.enter_context(patch.object(rMcp.assistant_store, "resolve_mcp_token",
                side_effect=lambda raw: "other-owner" if raw.endswith("other") else owner))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://offline.invalid") as client:
                async def call(name, rid, arguments=None, *, other=False, timeout=3):
                    start = time.monotonic()
                    response = await asyncio.wait_for(client.post("/mcp",
                        headers={"Authorization": "Bearer mino_mcp_" + ("other" if other else "fixture")},
                        json={"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                              "params": {"name": name, "arguments": arguments or {}}}), timeout)
                    latencies[str(rid)] = round(time.monotonic() - start, 3)
                    assert response.status_code == 200
                    return response.json()

                async def fill(name, count, first):
                    for n in range(count):
                        held.append(asyncio.create_task(call(name, first + n, timeout=12)))
                        async with asyncio.timeout(2):
                            while entered[name] != n + 1:
                                await asyncio.sleep(.001)

                await fill("device_list", 8, 1)
                overloaded = await call("device_list", 20)
                assert overloaded["error"]["data"]["reason_code"] == "mcp_overloaded"
                await fill("session_events", 4, 30)
                assert (await call("debug_case_cancel", 40))["result"]["cancel_lane_available"]
                await fill("debug_case_close", 2, 41)

                wire = asyncio.create_task(conn.request(P.MsgType.EXECUTE,
                    P.Execute(run_id=task_id, step_idx=7, sn="fixture-sn", capability_id="record.status"), timeout=5))
                await asyncio.wait_for(socket.started.wait(), 1)
                assert all(not task.done() for task in held)

                def body(response):
                    assert "error" not in response, response
                    return json.loads(response["result"]["content"][0]["text"])
                read = body(await call("task_get", 50, {"task_id": task_id}))
                assert read["ok"] and read["data"]["task_id"] == task_id, read
                page = body(await call("tool_invoke", 51,
                    {"name": "task.snapshot", "arguments": {"task_id": task_id, "view": "summary"}}))
                assert page["ok"] and page["data"]["resource_isolated"], page
                cancelled = body(await call("task.cancel", 52, {"task_id": task_id}))
                assert cancelled["ok"] and cancelled["data"]["pending"], cancelled
                after = body(await call("task_snapshot", 53, {"task_id": task_id, "view": "summary"}))
                assert after["data"]["cancel_requested"] and after["data"]["execution_pending"], after
                denied = body(await call("task_get", 54, {"task_id": task_id}, other=True))
                assert not denied["ok"], "Recovery routing bypassed task ownership"
                assert not wire.done() and len(socket.messages) == 1
                assert all(not task.done() for task in held)
                with execution_user(owner), session_scope() as db:
                    assert db.get(AppRegressionRun, task_id).payload["cancel_requested"] is True
                    record = db.get(ScoutRecord, session_id)
                    assert record.cancel_requested and record.attempt_id == attempt_id and record.status == "running"
                    assert record.summary == {"sealed": False, "execution_started": "unknown"}
                    assert db.query(ScoutRecord).count() == 1
                    resource = db.get(ExecutionResource, "device:fixture-sn")
                    assert resource.state == "isolated" and resource.epoch == 7
                    assert db.get(DeviceReservation, "device:fixture-sn") is not None
                print("PASS: authenticated MCP → real task routes → SQLite query/cancel while 8 execution, 4 evidence, 2 remote-close workers and a socket send are stalled")
                print("PASS: original task/attempt retained; cancellation durable but stop unconfirmed; unknown-write isolation and ownership preserved")
                print("Recovery call seconds: " + json.dumps({key: value for key, value in latencies.items() if int(key) >= 50}))
    finally:
        release.set()
        if wire is not None:
            wire.cancel()
            await asyncio.gather(wire, return_exceptions=True)
        await asyncio.gather(*held, return_exceptions=True)
        assistant_tools.bind_app(original_app)
        async_util.set_main_loop(None)


def main():
    with tempfile.TemporaryDirectory(prefix="mino-p0-recovery-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db
        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        asyncio.run(check_transport())
        check_bridge()
        asyncio.run(check_recovery())
    print("Offline synthetic evidence only; no target device, business database or live service was accessed.")


if __name__ == "__main__":
    main()
