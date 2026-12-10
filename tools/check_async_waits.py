#!/usr/bin/env python3
"""In-process task wait transport, durable notification races and cleanup."""
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import threading
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def until(condition, timeout=4):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.002)


def rpc(name, args, request_id=1, meta=None):
    params = {"name": name, "arguments": args}
    if meta is not None:
        params["_meta"] = meta
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": params}


def data(reply):
    return json.loads(reply.json()["result"]["content"][0]["text"])


async def check_debug(client, owner, headers, mcp_headers):
    from mino_nexus.api.ws import node as node_api
    from mino_nexus.core import protocol as P
    from mino_nexus.core.database import session_scope
    from mino_nexus.core.wait_signals import signals
    from mino_nexus.loop import debug_cases
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.resources import scout_record_store

    class Socket:
        def __init__(self):
            self.frames = asyncio.Queue()

        async def send_text(self, raw):
            self.frames.put_nowait(P.loads(json.loads(raw)))

    def connect(connection_generation, process="original-process"):
        socket = Socket()
        connection = node_api.NodeConnection(socket)
        connection.node_id = "debug-node"
        node = SimpleNamespace(node_id=connection.node_id, owner_user_id=owner, alive=True, send=connection.request,
                  scout_process_generation=process, node_connection_generation=connection_generation,
                  runtime_capabilities=[{"id": "case.flow", "contract_version": 1, "features": ["debug.wait"]}])
        return socket, connection, node

    def fixture(name, process="original-process"):
        fields = {"task_id": f"debug-{name}", "run_id": f"debug-{name}", "session_id": f"debug-{name}::C1",
                  "attempt_id": f"attempt-{name}", "node_id": "debug-node", "owner_user_id": owner, "case_id": "C1",
                  "sn": "debug-web", "platform": "web", "script_path": "fixture.py", "execution_kind": "debug"}
        with session_scope() as db:
            db.add(ScoutRecord(**{key: fields[key] for key in ("task_id", "session_id", "attempt_id", "node_id",
                    "owner_user_id", "case_id", "sn")}, status="running", payload=fields, summary_version=2,
                    summary={**fields, "state": "running", "scout_process_generation": process},
                    updated_at="2026-12-09"))
        return fields

    default_command = object()

    def reply(connection, frame, fields, command=default_command, **extra):
        result = P.Result(run_id=fields["run_id"], status=P.EventStatus.PASS, data={**fields, "summary_version": 3,
            "next_version": 3, "changed": True, "wait_timed_out": False,
            "command": {"request_id": "original-command", "state": "completed"} if command is default_command else command,
            "terminal_only": True, "sealed": False, **extra})
        connection._waiters[frame.msg_id].set_result(result)

    def route(fields):
        return f'/case-runner/debug/{fields["session_id"]}/wait'

    socket, connection, peer = connect("first-connection")
    registry = SimpleNamespace(get_node=lambda node_id: peer if node_id == "debug-node" else None)
    args = {"after_version": 2, "wait_timeout_sec": 10, "client_request_id": "original-command", "terminal_only": True}
    with (patch.object(node_api, "get_registry", return_value=registry),
          patch.object(debug_cases, "get_registry", return_value=registry),
          patch.object(debug_cases, "run_sync", side_effect=AssertionError("debug wait used a sync bridge"))):
        target = fixture("reconnect")
        waiting = asyncio.create_task(client.post("/mcp", headers=mcp_headers, json=rpc(
            "debug_case_wait", {"session_id": target["session_id"], **args})))
        first = await asyncio.wait_for(socket.frames.get(), 3)
        assert first.payload.capability_id == "debug.wait" and len(connection._waiters) == 1
        old_conn = connection
        socket, connection, peer = connect("second-connection")
        old_conn.close(replaced=True)
        second = await asyncio.wait_for(socket.frames.get(), 3)
        assert not old_conn._waiters and second.payload.capability_id == "debug.wait"
        fields = ("task_id", "session_id", "attempt_id", "owner_user_id", "client_request_id", "after_version", "terminal_only")
        assert {k: first.payload.params[k] for k in fields} == {k: second.payload.params[k] for k in fields}
        assert second.payload.params["wait_timeout_sec"] <= first.payload.params["wait_timeout_sec"]
        reply(connection, second, target)
        out = data(await asyncio.wait_for(waiting, 3))["data"]
        assert out["command"]["request_id"] == args["client_request_id"] and out["next_version"] == 3
        assert not connection._waiters and signals._active == 0
        print("PASS: async debug MCP wait preserves original receipt across authenticated same-process reconnect")

        target = fixture("new-process")
        waiting = asyncio.create_task(client.post(route(target), headers=headers, json=args))
        await asyncio.wait_for(socket.frames.get(), 3)
        old_conn = connection
        socket, connection, peer = connect("other-connection", process="other-process")
        old_conn.close(replaced=True)
        expired = await asyncio.wait_for(waiting, 3)
        assert expired.status_code == 409 and expired.json()["detail"]["reason_code"] == "debug_session_expired"
        assert not old_conn._waiters and socket.frames.empty()
        print("PASS: async debug wait does not adopt another Scout process generation")

        socket, connection, peer = connect("unversioned-old", process="")
        target = fixture("unverified-reconnect", process="")
        waiting = asyncio.create_task(client.post(route(target), headers=headers, json=args))
        await asyncio.wait_for(socket.frames.get(), 3)
        old_conn = connection
        socket, connection, peer = connect("unversioned-new", process="")
        old_conn.close(replaced=True)
        expired = await asyncio.wait_for(waiting, 3)
        assert expired.status_code == 409 and expired.json()["detail"]["reason_code"] == "debug_session_expired"
        assert not old_conn._waiters and socket.frames.empty()
        print("PASS: legacy Scout can read on the original socket but cannot rebind without process evidence")

        socket, connection, peer = connect("return-connection")
        target = fixture("terminal")
        pending = asyncio.create_task(client.post(route(target), headers=headers, json=args))
        await asyncio.wait_for(socket.frames.get(), 3)
        stop = {**target, "status": "cancelled", "state": "completed", "sealed": True,
                "summary_version": 3, "execution_started": "no", "scout_process_generation": "original-process"}
        await asyncio.to_thread(scout_record_store.receive, peer.node_id, stop)
        frame = await asyncio.wait_for(socket.frames.get(), 3)
        assert frame.payload.capability_id == "debug.status" and len(connection._waiters) == 1
        reply(connection, frame, target, sealed=True, status="cancelled")
        closed = (await asyncio.wait_for(pending, 3)).json()["data"]
        assert closed["sealed"] and closed["state"] == "closed" and not closed["wait_timed_out"]
        assert closed["status"] == "cancelled" and signals._active == 0 and not connection._waiters
        print("PASS: committed terminal record cancels the outstanding remote wait and preserves terminal evidence")

        target = fixture("cancel")
        pending = asyncio.create_task(client.post(route(target), headers=headers, json=args))
        await asyncio.wait_for(socket.frames.get(), 3)
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        assert not connection._waiters and signals._active == 0
        print("PASS: caller cancellation releases debug RPC and subscriptions")

        target = fixture("contract")
        with patch.object(peer, "runtime_capabilities", []):
            legacy = await client.post(route(target), headers=headers, json=args)
        assert legacy.status_code == 409 and legacy.json()["detail"]["reason_code"] == "flow_wait_runtime_required"
        assert socket.frames.empty()
        for action, expected in (("wrong-request", "debug_wait_request_mismatch"),
                                  ("missing-request", "debug_wait_request_mismatch"),
                                  ("legacy-progress", "debug_terminal_wait_unsupported"),
                                  ("false-terminal", "debug_terminal_wait_unsupported")):
            pending = asyncio.create_task(client.post(route(target), headers=headers, json=args))
            frame = await asyncio.wait_for(socket.frames.get(), 3)
            command = None if action == "missing-request" else {
                "request_id": "new-command" if action == "wrong-request" else args["client_request_id"], "state": "running"}
            reply(connection, frame, target, command=command, terminal_only=action == "false-terminal")
            denied = await asyncio.wait_for(pending, 3)
            assert denied.status_code == 409 and denied.json()["detail"]["reason_code"] == expected
        assert signals._active == 0 and not connection._waiters
        print("PASS: debug wait preserves old-capability diagnostics and never treats another command/log as requested terminal")


async def run():
    import httpx
    from fastapi import FastAPI
    from mino_nexus.api import client_gate, middleware, rCaseRunner, rMcp
    from mino_nexus.assistant import agent_tasks, assistant_tools, store
    from mino_nexus.assistant.tool_discovery import schema_hash
    from mino_nexus.casework import run_store, task_snapshot
    from mino_nexus.core.database import ensure_db, session_scope
    from mino_nexus.core import wait_signals
    from mino_nexus.core.wait_signals import signals
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.platform import auth_store
    from mino_nexus.platform.identity import execution_user

    ensure_db()
    passwd = "only-fixture-password"
    owner = auth_store.create_local_user("asyncwaitowner", passwd)["user_id"]
    outsider = auth_store.create_local_user("asyncwaitother", passwd)["user_id"]
    credential = store.create_mcp_token(owner, "Async wait fixture")["token"]
    other_credential = store.create_mcp_token(outsider, "Foreign wait fixture")["token"]
    browser = auth_store.login(username="asyncwaitowner", password=passwd)["token"]
    # Make the ordinary in-process read credential available before concurrent calls.
    store.ensure_assistant_token(owner)
    store.ensure_assistant_token(outsider)
    with execution_user(owner):
        agent_tasks.create(owner, "fixture-board", "Original board fixture")

    app = FastAPI()
    app.add_middleware(middleware.ExecutionUserMiddleware)
    app.add_middleware(client_gate.ClientGateMiddleware)
    app.include_router(rCaseRunner.router)
    app.include_router(rMcp.router)
    assistant_tools.bind_app(app)

    def seed(task_id):
        doc = {"run_id": task_id, "owner_user_id": owner, "status": "running", "platform": "web",
               "cases": [{"case_id": "C1", "status": "pending"}]}
        with execution_user(owner):
            return task_snapshot.snapshot(run_store.put(doc), view="summary")["version"]

    def modify(task_id):
        with execution_user(owner):
            run_store.patch_case(task_id, "C1", status="running", summary="new durable version")

    seed("rollback-fixture")
    with signals.subscribe(owner, ("run", owner, "rollback-fixture")) as notification:
        with patch.object(run_store, "_upsert_run", side_effect=RuntimeError("fixture prevented commit")):
            try:
                await asyncio.to_thread(modify, "rollback-fixture")
            except RuntimeError as exc:
                assert str(exc) == "fixture prevented commit"
            else:
                raise AssertionError("Fixture did not simulate an unsuccessful write")
        assert not notification.is_set()
    print("PASS: rollback does not notify subscribers")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.test") as client:
        http_headers = {"Authorization": f"Bearer {browser}"}

        def wait_url(task_id):
            return f"/case-runner/tasks/{task_id}/wait"

        old = seed("race")
        captured, release = threading.Event(), threading.Event()
        original_summary = task_snapshot._owned_summary

        def staged_read(task_id, uid):
            result = original_summary(task_id, uid)
            if not captured.is_set():
                captured.set()
                assert release.wait(3)
            return result

        with (patch.object(task_snapshot, "_owned_summary", side_effect=staged_read),
              patch.object(task_snapshot, "_TASK_POLL_FALLBACK_SEC", 9.0)):
            pending = asyncio.create_task(client.get(wait_url("race"), headers=http_headers,
                                        params={"after_version": old, "timeout_sec": 7}))
            try:
                assert await asyncio.to_thread(captured.wait, 3)
                await asyncio.to_thread(modify, "race")
            finally:
                release.set()
            result = (await asyncio.wait_for(pending, 2)).json()["data"]
        assert result["changed"] and result["version"] != old and not result["wait_timed_out"]
        assert signals._active == 0
        print("PASS: commit between subscription and stale snapshot result wakes immediately")

        old = seed("legacy-writer")
        with patch.object(task_snapshot, "_TASK_POLL_FALLBACK_SEC", 0.15):
            pending = asyncio.create_task(client.get(wait_url("legacy-writer"), headers=http_headers,
                        params={"after_version": old, "timeout_sec": 3}))
            await until(lambda: signals._active == 1)
            # A writer without a notification, leaving the previous cache entry untouched.
            with session_scope() as db:
                row = db.get(AppRegressionRun, "legacy-writer")
                row.status = "done"
                row.payload = {**row.payload, "status": "done"}
            finished = (await asyncio.wait_for(pending, 1)).json()["data"]
            assert finished["changed"] and not finished["execution_pending"]
            equal = (await client.get(wait_url("legacy-writer"), headers=http_headers,
                         params={"after_version": finished["version"], "timeout_sec": 3})).json()["data"]
            assert not equal["changed"] and not equal["wait_timed_out"]
        assert signals._active == 0
        print("PASS: bounded fallback reads past stale cache and unchanged terminal returns immediately")

        old = seed("timed")
        result = (await client.get(wait_url("timed"), headers=http_headers,
                      params={"after_version": old, "timeout_sec": 0.08})).json()["data"]
        assert not result["changed"] and result["wait_timed_out"] and not result["items"]
        assert signals._active == 0
        print("PASS: timeout returns the original cursor and releases its subscription")

        with patch.object(wait_signals, "MAX_OWNER_WAITERS", 1):
            active = asyncio.create_task(client.get(wait_url("timed"), headers=http_headers,
                            params={"after_version": old, "timeout_sec": 3}))
            try:
                await until(lambda: signals._active == 1)
                excess = await client.get(wait_url("timed"), headers=http_headers,
                            params={"after_version": old, "timeout_sec": 3})
                assert excess.status_code == 429 and excess.headers["Retry-After"] == "2"
            finally:
                active.cancel()
                await asyncio.gather(active, return_exceptions=True)
        assert signals._active == 0
        print("PASS: owner admission is bounded and capacity returns on cancellation")

        mcp_headers = {"Authorization": f"Bearer {credential}"}
        init = await client.post("/mcp", headers=mcp_headers, json={
            "jsonrpc": "2.0", "id": "init", "method": "initialize"})
        assert init.status_code == 200
        mcp_headers["Mcp-Session-Id"] = init.headers["Mcp-Session-Id"]
        catalog = next(row for row in rMcp._catalog_payload() if row["name"] == "task_wait")
        args = {"task_id": "fanout", "after_version": seed("fanout"), "timeout_sec": 8}
        dispatch = rMcp._dispatch_budget

        def no_worker_budget(message):
            assert not rMcp._is_async_wait(message), "An async wait consumed a synchronous MCP worker"
            return dispatch(message)

        def call(name, arguments, request_id=1, headers=mcp_headers, meta=None):
            return client.post("/mcp", headers=headers, json=rpc(name, arguments, request_id, meta))

        with (patch.object(rMcp, "_dispatch_budget", side_effect=no_worker_budget),
              patch.object(task_snapshot, "_TASK_POLL_FALLBACK_SEC", 6.0)):
            waits = [asyncio.create_task(call("task_wait", args, request_id=i)) for i in range(11)]
            waits.append(asyncio.create_task(call("tool_invoke",
                {"name": "task_wait", "schema_hash": schema_hash(catalog), "arguments": args,
                 "agent_task_id": "fixture-board"}, request_id=12)))
            try:
                await until(lambda: signals._active == 12)
                different = await call("task_wait", args, headers={"Authorization": f"Bearer {other_credential}"})
                assert data(different)["code"] == "not_found"
                control = await asyncio.wait_for(call("task_snapshot", {"task_id": "fanout", "view": "summary"}), 2)
                assert data(control)["data"]["version"] == args["after_version"]
                mismatch = await call("tool_invoke", {"name": "task_wait", "schema_hash": "wrong", "arguments": args})
                assert data(mismatch)["code"] == "tool_schema_changed"
                invalid_id = await call("task_wait", {**args, "task_id": {"id": "not-a-string"}})
                assert data(invalid_id)["code"] == "invalid_argument"
                bad_meta = await call("task_wait", args, meta={"io.mino/idempotency-key": "$"})
                assert bad_meta.json()["error"]["data"]["reason_code"] == "mcp_idempotency_key_invalid"
                await asyncio.to_thread(modify, "fanout")
                replies = await asyncio.wait_for(asyncio.gather(*waits), 3)
            finally:
                for waiter in waits:
                    waiter.cancel()
                await asyncio.gather(*waits, return_exceptions=True)
        assert all(data(reply)["data"]["changed"] for reply in replies)
        assert data(replies[-1])["agent_task_id"] == "fixture-board"
        assert not agent_tasks.get(owner, "fixture-board")["active_calls"]
        assert signals._active == rMcp._WAIT_ADMISSION._active == 0
        assert not any(thread.name.startswith("agent-task-heartbeat") for thread in threading.enumerate())
        print("PASS: 12 MCP waits keep control available, with schema, signed session, idempotency, owner and board gates")

        old = seed("disconnect")
        body = json.dumps(rpc("task_wait", {"task_id": "disconnect", "after_version": old, "timeout_sec": 10,
                                           "agent_task_id": "fixture-board"})).encode()
        incoming = asyncio.Queue()
        sent = []
        incoming.put_nowait({"type": "http.request", "body": body, "more_body": False})
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
                 "method": "POST", "scheme": "http", "path": "/mcp", "raw_path": b"/mcp", "root_path": "",
                 "query_string": b"", "headers": [(b"host", b"fixture.test"), (b"content-type", b"application/json"),
                  (b"authorization", f"Bearer {credential}".encode())],
                 "client": ("fixture", 1), "server": ("fixture.test", 80)}

        async def send(message):
            sent.append(message)

        pending = asyncio.create_task(app(scope, incoming.get, send))
        try:
            await until(lambda: signals._active == 1)
            incoming.put_nowait({"type": "http.disconnect"})
            await asyncio.wait_for(pending, 2)
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        assert sent[0]["status"] == 499 and signals._active == rMcp._WAIT_ADMISSION._active == 0
        assert not agent_tasks.get(owner, "fixture-board")["active_calls"]
        print("PASS: ASGI disconnect removes both wait admissions and closes tracked read")

        await check_debug(client, owner, http_headers, mcp_headers)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="nexus-async-waits-") as directory:
        os.environ["MINO_NEXUS_DATA_DIR"] = os.environ["MINO_NEXUS_DEV_DATA_DIR"] = directory
        import mino_nexus.startup  # noqa: F401
        asyncio.run(run())
