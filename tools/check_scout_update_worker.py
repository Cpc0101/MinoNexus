#!/usr/bin/env python3
"""Bounded/fair update scheduling and cancellation through actual SQLite handoff."""
import asyncio
from collections import Counter
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def run():
    import mino_nexus.startup
    from mino_nexus.core.database import session_scope, DB_PATH
    from mino_nexus.models.scout_update import ScoutUpdate
    from mino_nexus.resources import node_registry, scout_updates as updates

    assert DB_PATH.parent == Path(os.environ["MINO_NEXUS_DATA_DIR"]).resolve()
    owner = "fixture-owner"
    params = {"build_id": "target", "release_tag": "v1", "action": "update", "rollback_of": "", "wait_seconds": 1800}

    def add(opid):
        with session_scope() as db:
            db.add(ScoutUpdate(operation_id=opid, node_id=opid, owner_user_id=owner, slot=opid, params=params,
                result={}, state="waiting_idle", created_at=time.time(), deadline=time.time() + 1800))

    ids = [f"operation-{i:02}" for i in range(40)]
    for op in reversed(ids):
        add(op)
    assert updates._active_operations() == ids
    limits, seen, active, cancelled = [], Counter(), set(), set()
    page = updates._active_operations
    def paged(after, end, limit):
        assert 1 <= limit <= 8
        limits.append(limit)
        return page(after, end, limit)

    release, first, last = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def tick(op):
        assert op not in active
        active.add(op)
        seen[op] += 1
        assert len(active) <= 8
        if len(active) == 8:
            first.set()
        try:
            if op == ids[0] or op == ids[-1]:
                if op == ids[-1]:
                    last.set()
                await asyncio.Event().wait()
            elif not release.is_set():
                await release.wait()
        except asyncio.CancelledError:
            cancelled.add(op)
            raise
        finally:
            active.remove(op)

    async def stop(task):
        task.cancel()
        result = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
        assert isinstance(result[0], asyncio.CancelledError)

    with patch.object(updates, "_active_operations", side_effect=paged), patch.object(updates, "tick", side_effect=tick):
        worker = asyncio.create_task(updates.worker())
        await asyncio.wait_for(first.wait(), 5)
        assert list(seen) == ids[:8]
        await asyncio.sleep(.025)
        assert len(limits) == 1  # no preloaded/semaphore-queued jobs
        release.set()
        await asyncio.wait_for(last.wait(), 5)
        assert seen == Counter(ids) and len(limits) >= 5
        await asyncio.sleep(.05)
        assert seen == Counter(ids)   # no hot polling of returning waits
        await stop(worker)
        assert not active and cancelled == {ids[0], ids[-1]}
    with session_scope() as db:
        db.query(ScoutUpdate).delete()

    def node(op):
        return SimpleNamespace(node_id=op, owner_user_id=owner, alive=True, draining=False,
            scout_process_generation="pg", runtime_capabilities=[{"id": "node.update", "contract_version": 1}])

    with patch.object(node_registry, "get_registry", return_value=SimpleNamespace(get_node=node)):
        op = "shutdown-during-prepare"
        add(op)
        entered, release_db = threading.Event(), threading.Event()
        prepare = updates._prepare_tick
        def slow_prepare(key):
            entered.set()
            assert release_db.wait(3)
            return prepare(key)
        with patch.object(updates, "_prepare_tick", side_effect=slow_prepare), patch.object(updates, "_send", new_callable=AsyncMock) as send:
            worker = asyncio.create_task(updates.worker())
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                worker.cancel()
                await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), 1)
                assert not updates.UPDATE_DB_WORKERS.drained, "cancelled await freed a live SQLite worker"
            finally:
                release_db.set()
                async with asyncio.timeout(3):
                    while not updates.UPDATE_DB_WORKERS.drained:
                        await asyncio.sleep(.01)
            send.assert_not_called()
        assert updates.get(op, op)["update_hold"]
        actions = []
        entered_send = asyncio.Event()
        async def hung_send(_live, action, opid, params=None):
            actions.append((opid, action))
            if action == "submit":
                entered_send.set()
                await asyncio.Event().wait()
            return None
        second = "shutdown-during-submit"
        add(second)
        with patch.object(updates, "_send", side_effect=hung_send):
            worker = asyncio.create_task(updates.worker())
            await asyncio.wait_for(entered_send.wait(), 5)
            await stop(worker)
            await updates.tick(second)
        assert actions.count((second, "submit")) == 1 and (second, "status") in actions
        assert (op, "submit") not in actions
        status = updates.get(second, second)
        assert status["state"] == "installing" and status["update_hold"] and status["dispatched_at"]
    print("PASS: bounded keyset pages, fair sliding window, no hot retry, owned shutdown, uncertain handoffs not replayed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mino-maintenance-worker-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        asyncio.run(run())
