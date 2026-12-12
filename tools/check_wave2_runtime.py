#!/usr/bin/env python3
"""Disposable DB, process-exit, recovered receipts and WS admission checks."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
from statistics import quantiles
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def durable_load(root):
    import mino_nexus.startup
    from mino_nexus.assistant.store import ensure_assistant_token
    from mino_nexus.core import database as db
    from mino_nexus.models.auth import AuthSession
    from mino_nexus.platform import auth_store
    from mino_nexus.resources import device_store, node_store

    assert db.DB_PATH.parent.resolve() == Path(root).resolve()
    records = []
    for workers in (8, 16, 32):
        gate = threading.Barrier(workers)

        def heartbeat(n):
            gate.wait(timeout=10)
            start = time.monotonic()
            node, sn = f"node{n}", f"serial{n}"
            token = ensure_assistant_token("fixtureowner")
            node_store.upsert(node, studio_id=f"studio{n}", owner_user_id="fixtureowner")
            device_store.remember(sn, platform="android", scout_id=node, studio_id=f"studio{n}")
            return token, (time.monotonic() - start) * 1000

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(heartbeat, range(workers)))
        assert len({token for token, _ in results}) == 1
        devices, studios = device_store.list_devices(), node_store.list_studios()
        assert set(devices) == {f"serial{n}" for n in range(workers)}
        assert set(studios) == {f"studio{n}" for n in range(workers)}
        assert all(devices[f"serial{n}"]["current_scout_id"] == f"node{n}" for n in range(workers))
        readings = [ms for _, ms in results]
        records.append(dict(writers=workers, retained_devices=len(devices), retained_studios=len(studios),
                            operation_p99_ms=round(quantiles(readings, n=100, method="inclusive")[98], 2)))

    with db.session_scope() as tx:
        tx.add(AuthSession(token="local-token", user_id="fixtureowner", expires_at=int(time.time()) + 60, extra={}))
    with ExitStack() as stack:
        general = [stack.enter_context(db.engine.connect()) for _ in range(db.POOL_SIZE + db.POOL_MAX_OVERFLOW)]
        general[0].exec_driver_sql("BEGIN IMMEDIATE")
        began = time.monotonic()
        assert auth_store.session_of("local-token")["user_id"] == "fixtureowner"
        assert auth_store.observer_session_owners(("local-token",)) == {"local-token": "fixtureowner"}
        assert time.monotonic() - began < 1.0
    print(json.dumps({"writers": records, "all_general_connections_held": len(general), "wal_auth_read": True}))


async def lifespan_child(*, block, block_update=False):
    from mino_nexus.app import app, lifespan
    from mino_nexus.api import rMcp, rOAuth
    from mino_nexus.core.bounded_workers import WorkerOverloaded, WorkerDeadline

    from mino_nexus.resources.scout_updates import UPDATE_DB_WORKERS
    pool = rMcp._TOOL_WORKERS
    async with lifespan(app):
        for live in (*rMcp.request_pools(), rOAuth.token_pool()):
            assert await live.run(lambda: True, timeout=1, label="lifespan-admission")
        if block_update:
            # Never release this thread. The child process must still exit under
            # the outer hard timeout, without disposing SQLite under the worker.
            started = threading.Event()
            def stuck_update_phase():
                started.set()
                threading.Event().wait()
            UPDATE_DB_WORKERS.submit(stuck_update_phase, label="permanent-fixture")
            assert await asyncio.to_thread(started.wait, 2)
        if block:
            try:
                await pool.run(threading.Event().wait, timeout=.05, label="blocked")
            except WorkerDeadline:
                pass
            else:
                raise AssertionError("worker did not block")
    assert UPDATE_DB_WORKERS.drained == (not block_update)
    try:
        await pool.run(lambda: False, timeout=.1, label="late")
    except WorkerOverloaded:
        pass
    else:
        raise AssertionError("pool admitted a shutdown request")

    # Recovery retires old claims; it may only run in a new owning process.
    try:
        async with lifespan(app):
            raise AssertionError("same interpreter started a successor after shutdown")
    except RuntimeError as exc:
        assert isinstance(exc.__cause__, BlockingIOError)


async def operator_check():
    from mino_nexus.resources import scout_updates as update, node_registry
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.scout_update import ScoutUpdate

    op = "fixed-operation"
    previous, target, owner = "old-build", "target-build", "fixtureowner"
    current = previous
    actual = {"state": "not_found"}
    async def respond(mtype, request, **kwargs):
        assert request.params["operation_id"] == op
        if request.params["action"] != "status":
            assert request.params["build_id"] == target
            result = {"state": "installing", "build_id": target}
        else:
            result = actual
        return SimpleNamespace(extra={"update": {"operation_id": op, **result},
            "execution_identity": {"node_id": "node", "scout_process_generation": "proc",
            "node_connection_generation": "conn", "build": {"build_id": current, "dirty": False}}})
    live = SimpleNamespace(node_id="node", alive=True, owner_user_id=owner, send=respond,
        scout_process_generation="proc", node_connection_generation="conn", draining=False,
        runtime_capabilities=[{"id": "node.update", "contract_version": 1}])
    with session_scope() as db:
        db.add(ScoutUpdate(operation_id=op, node_id="node", owner_user_id=owner, slot="node",
            state="waiting_idle", params={"build_id": target, "action": "update"},
            result={}, created_at=1, deadline=time.time()+600))
    registry = node_registry.NodeRegistry()
    registry._nodes["node"] = live
    with patch.object(node_registry, "get_registry", return_value=registry):
        await update.tick(op)
        with session_scope() as db:
            row = db.get(ScoutUpdate, op)
            assert row.result["last_submit_observation"]["baseline_build_id"] == previous
        await update.tick(op)
        for actual, current, released in (
            ({"state": "not_found"}, previous, False),
            ({"state": "failed"}, previous, False),
            ({"state": "failed", "build_id": target}, previous, False),
            ({"state": "rolled_back", "build_id": target, "previous_build_id": "forged",
              "running_build_id": "forged", "running_version_verified": True}, "forged", False),
            ({"state": "rolled_back", "build_id": target, "previous_build_id": previous,
              "running_build_id": previous, "running_version_verified": True}, "different-live-build", False),
            ({"state": "rolled_back", "build_id": target, "previous_build_id": previous,
              "running_build_id": previous, "running_version_verified": True}, previous, True),
        ):
            assert op not in update._active_operations()
            await update.reconcile_operator_receipt("node", op, owner)
            with session_scope() as db:
                row = db.get(ScoutUpdate, op)
                if released:
                    assert row.slot is None and row.state == "rolled_back"
                else:
                    assert row.slot == "node" and row.state == "needs_operator"

        op = "fenced-launch"
        with session_scope() as db:
            db.add(ScoutUpdate(operation_id=op, node_id="node", owner_user_id=owner, slot="node",
                state="needs_operator", params={"build_id": target}, result={}, created_at=1, deadline=2))
        actual = {"state": "failed", "build_id": target, "phase": "helper_launch_fenced", "execution_started": "no"}
        await update.reconcile_operator_receipt("node", op, "not-the-owner")
        with session_scope() as db:
            assert db.get(ScoutUpdate, op).slot == "node"
        await update.reconcile_operator_receipt("node", op, owner)
        with session_scope() as db:
            assert db.get(ScoutUpdate, op).state == "failed" and db.get(ScoutUpdate, op).slot is None


async def observer_check():
    from mino_nexus.api.ws.observer_dispatch import ObserverDispatcher

    calls, frames = [], []
    delivered = asyncio.Event()
    def owners(tokens):
        calls.append(tokens)
        if len(calls) == 1:
            raise RuntimeError("auth-read-temporarily-unavailable")
        return {"token": "owner"}
    async def send(raw):
        frames.append(raw)
        delivered.set()
    async def close(**kwargs):
        if not delivered.is_set():
            raise AssertionError("authorized socket closed on transient database error")
    pump = ObserverDispatcher(asyncio.get_running_loop(), lambda _: "owner", owners)
    try:
        client = pump.attach(SimpleNamespaceSocket(send, close), "token", "owner")
        pump.offer({"type": "testing_task", "data": {"task_id": "task", "event": "task_finished"}}, "owner")
        await asyncio.wait_for(delivered.wait(), 8)
        assert len(calls) >= 2 and len(frames) == 1 and pump.contains(client)
    finally:
        await pump.stop()


class SimpleNamespaceSocket:
    def __init__(self, send, close):
        self.send_text, self.close = send, close


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] in {"--blocked-worker", "--blocked-update", "--successor"}:
        from mino_nexus.core import database
        with patch.object(database, "close_database_on_shutdown", wraps=database.close_database_on_shutdown) as close:
            asyncio.run(lifespan_child(block=sys.argv[1] == "--blocked-worker", block_update=sys.argv[1] == "--blocked-update"))
            if sys.argv[1] == "--blocked-update":
                close.assert_not_awaited()
    else:
        with tempfile.TemporaryDirectory(prefix="nexus-wave2-") as root:
            os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root, MINO_NEXUS_MDNS="0")
            durable_load(root)
            asyncio.run(operator_check())
            asyncio.run(observer_check())
            for mode in ("--blocked-worker", "--blocked-update", "--successor"):
                subprocess.run([sys.executable, __file__, mode], check=True, timeout=20)
            from mino_nexus.core.platform_runtime import file_lock
            with file_lock(Path(root) / ".nexus-server.lock", blocking=False):
                pass
            print("PASS: original-operation reconciliation, fail-closed WS recovery, stalled real lifespan exited and fresh process served all pools")
