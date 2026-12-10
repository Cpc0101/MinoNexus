#!/usr/bin/env python3
"""Bounded renewal and independent board heartbeat with disposable SQLite."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Event, enumerate as threads
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def until(check, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(.005)
    raise AssertionError("fixture condition did not complete")


def check_capacity():
    from mino_nexus.casework import execution_resources as leases
    from mino_nexus.core.deadline_worker import DeadlineWorker
    from mino_nexus.core.execution_pulse import ExecutionYield, bind

    timer = DeadlineWorker("fixture-deadline", 96)
    entered, blocked = Event(), Event()
    order = []

    def first(_):
        entered.set()
        assert blocked.wait(3)

    head = timer.reserve(first, delay=0)
    try:
        assert entered.wait(2)
        handles = [timer.reserve(lambda _, key=key: order.append(key), priority=key) for key in range(95)]
        assert all(handles) and timer.reserve(lambda _: None) is None
        for key in reversed(range(95)):
            assert timer.arm(handles[key], priority=key)
        blocked.set()
        until(lambda: len(order) == 95)
        assert order == list(range(95))
    finally:
        blocked.set()
        timer.revoke(head)
        assert timer.close()

    with ExitStack() as stack:
        for _ in range(96):
            stack.enter_context(leases.lease_dispatch_slot())
        with bind(lambda: True):
            try:
                with leases.lease_dispatch_slot():
                    raise AssertionError("97th scope entered")
            except ExecutionYield:
                pass
    with leases.lease_dispatch_slot():
        pass
    print("PASS: 96 reserved scopes and one deadline-ordered worker; overflow yields without retiring admitted scopes")


def make_requests():
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.execution_resource import ExecutionResource
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.scout_record import ScoutRecord

    def seed(tag, *, expiry=60.0, durable=False):
        run, attempt, sn = "run-" + tag, "resources-" + tag, "device-" + tag
        resource = "device:" + sn
        request = {"run_id": run, "attempt_id": attempt, "owner": "fixture-owner", "case_id": "C1",
                   "project_id": "project", "execution_unit_id": "U1", "platform": "android", "sn": sn,
                   "package": "fixture.app", "env": "test", "resource_epochs": {resource: 7}, "reason": ""}
        if durable:
            from mino_nexus.casework import execution_resources
            request["local_lease_contract"] = execution_resources._STRICT_LOCAL_LEASE
        with session_scope() as db:
            db.add(AppRegressionRun(run_id=run, owner_user_id="fixture-owner", status="running",
                payload={"run_id": run, "owner_user_id": "fixture-owner", "status": "running", "cases": []}))
            db.add(ExecutionResource(resource_key=resource, run_id=run, attempt_id=attempt, owner_user_id="fixture-owner",
                project_id="project", execution_unit_id="U1", sn=sn, epoch=7, expires_at=time.time() + expiry,
                state="held", detail={}))
            if durable:
                db.add(ScoutRecord(session_id="session-" + tag, attempt_id="scout-" + tag, task_id=run,
                    owner_user_id="fixture-owner", node_id="node", case_id="C1", sn=sn, status="running",
                    payload={}, context={"resource_request": dict(request)}, summary_version=1, summary={}, updated_at="fixture"))
        return request

    def read(request):
        with session_scope() as db:
            row = db.get(ExecutionResource, next(iter(request["resource_epochs"])))
            return row.attempt_id, row.epoch, row.expires_at, row.state

    return seed, read


def check_transactions(seed, read):
    from sqlalchemy.orm import Session
    from mino_nexus.casework import execution_resources as leases
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.execution_resource import ExecutionResource
    from mino_nexus.platform.identity import execution_user

    def run(request, handle, deadline, *, isolate=False):
        with execution_user(request["owner"]):
            return leases._strict_lease_pulse(request, handle, deadline, isolate=isolate)

    request = seed("cancel-interlock")
    before = read(request)
    handle = SimpleNamespace(cancelled=Event())
    staged, release = Event(), Event()
    original_flush = Session.flush

    def stop_before_commit(db, *args, **kwargs):
        original_flush(db, *args, **kwargs)
        if db.get_bind() is leases._LEASE_ENGINE:
            staged.set()
            assert release.wait(3)

    with ThreadPoolExecutor(max_workers=1) as pool, patch.object(Session, "flush", stop_before_commit):
        future = pool.submit(run, request, handle, time.monotonic() + 3)
        try:
            assert staged.wait(2)
            handle.cancelled.set()
        finally:
            release.set()
        try:
            future.result(timeout=3)
        except leases._LeaseDeadline:
            pass
        else:
            raise AssertionError("Revoked generation committed")
    assert read(request) == before

    with session_scope() as db:
        row = db.get(ExecutionResource, next(iter(request["resource_epochs"])))
        row.attempt_id, row.epoch, row.expires_at = "new-resources", 8, time.time() + 60
    expected = read(request)
    assert run(request, SimpleNamespace(cancelled=Event()), time.monotonic() + 2) == (False, None)
    run(request, SimpleNamespace(cancelled=Event()), time.monotonic() + 2, isolate=True)
    assert read(request) == expected

    expired = seed("expired-durable", expiry=-1, durable=True)
    old_expiry = read(expired)[2]
    with execution_user(expired["owner"]):
        assert not leases.renew(expired)
    assert read(expired)[2:] == (old_expiry, "isolated")
    print("PASS: cancellation before commit rolls back; an old resource epoch cannot renew or isolate its successor; expired durable lease stays fenced")


def check_busy_and_unknown(seed, read):
    from sqlalchemy.orm import Session
    from mino_nexus.casework import execution_resources as leases
    from mino_nexus.core.database import DB_PATH
    from mino_nexus.platform.identity import execution_user

    def require_blocked(request):
        try:
            leases.require_dispatch_lease(request["run_id"], request["sn"])
        except ValueError as exc:
            assert str(exc) == "resource_lease_lost"
        else:
            raise AssertionError("Unconfirmed renewal authorized dispatch")

    request = seed("busy")
    connection = sqlite3.connect(DB_PATH, timeout=0)
    try:
        with execution_user(request["owner"]), patch.object(leases, "TTL", .85), leases.heartbeat(request):
            legacy_guard = leases.local_lease_guard()
            legacy_guard()
            deadline = read(request)[2]
            connection.execute("BEGIN IMMEDIATE")
            time.sleep(.45)  # First scheduled renew and short busy budget have elapsed.
            assert read(request)[2] == deadline and not request["reason"]
            connection.rollback()
            until(lambda: read(request)[2] > deadline)
            committed = read(request)[2]
            connection.execute("BEGIN IMMEDIATE")
            until(lambda: request.get("reason"), timeout=2)
            connection.rollback()
            assert read(request)[2] == committed
            require_blocked(request)
            try:
                legacy_guard()
            except ValueError as exc:
                assert str(exc) == "resource_lease_lost"
            else:
                raise AssertionError("Legacy heartbeat incorrectly reported occupancy")
    finally:
        connection.close()
    assert read(request)[3] == "isolated"

    request = seed("commit-unknown")
    original_commit = Session.commit
    fail = Event()

    def ambiguous(db):
        if db.get_bind() is leases._LEASE_ENGINE and fail.is_set():
            fail.clear()
            original_commit(db)
            raise RuntimeError("fixture COMMIT acknowledgement missing")
        return original_commit(db)

    with (execution_user(request["owner"]), patch.object(leases, "TTL", .65),
          patch.object(Session, "commit", ambiguous), leases.heartbeat(request)):
        committed = read(request)[2]
        fail.set()
        until(lambda: request["reason"] == "resource_renewal_commit_unknown")
        require_blocked(request)
        until(lambda: read(request)[3] == "isolated")
        assert read(request)[2] == committed
    print("PASS: real short SQLite contention retries without advancing expiry; deadline/ambiguous commit fences later writes and does not report renewal")


def check_active_fleet(seed, read):
    from mino_nexus.casework import execution_resources as leases
    from mino_nexus.platform.identity import execution_user

    fleet = [seed(f"fleet-{index}") for index in range(80)]
    with execution_user("fixture-owner"), patch.object(leases, "TTL", 4.5), ExitStack() as stack:
        first = []
        for request in fleet:
            stack.enter_context(leases.lease_dispatch_slot())
            stack.enter_context(leases.heartbeat(request))
            first.append(read(request)[2])
        assert sum(worker.name == "resource-renewal" for worker in threads()) == 1
        until(lambda: all(read(request)[2] > initial for request, initial in zip(fleet, first)), timeout=6)
        assert all(not request["reason"] for request in fleet)
    print("PASS: 80 active original resource epochs get their next real SQLite renewal from one worker")


def check_board_isolation(seed, read):
    from mino_nexus.assistant import agent_task_runtime as board, agent_tasks
    from mino_nexus.casework import execution_resources as leases
    from mino_nexus.platform.identity import execution_user

    owner, task = "fixture-owner", "board-one"
    agent_tasks.create(owner, task, "Heartbeat fixture")
    entered, release = Event(), Event()
    calls = []
    touch = board._touch_board

    def paused(owner, task, handle):
        calls.append((owner, task))
        entered.set()
        assert release.wait(3)
        return touch(owner, task, handle)

    with patch.object(board, "HEARTBEAT_INTERVAL_SEC", .05), patch.object(board, "_touch_board", paused):
        with board.bound(owner, task, heartbeat=True), board.bound(owner, task, heartbeat=True):
            try:
                assert entered.wait(2)
                assert board._BOARD_USERS[(owner, task)][1] == 2 and len(calls) == 1
                request = seed("independent")
                with execution_user(owner), leases.heartbeat(request):
                    assert read(request)[2] > time.time()
                before = agent_tasks.get(owner, task)
            finally:
                release.set()
            until(lambda: agent_tasks.get(owner, task)["last_heartbeat_at"] > before["last_heartbeat_at"])
            after = agent_tasks.get(owner, task)
            assert (after["revision"], after["status"], after["active_calls"]) == (
                before["revision"], before["status"], before["active_calls"])
            ended = agent_tasks.mutate(owner, task, "event", {"event_id": "fixture-completed", "status": "completed",
                                                            "summary": "Fixture finished"})
            time.sleep(.13)
            terminal = agent_tasks.get(owner, task)
            assert terminal["revision"] == ended["revision"] and terminal["status"] == "completed"
            assert terminal["last_heartbeat_at"] == ended["last_heartbeat_at"]
    assert not board._BOARD_USERS
    print("PASS: nested board scopes coalesce; a blocked board worker cannot stop lease renewal; no revision or verdict mutation")


def main():
    with tempfile.TemporaryDirectory(prefix="nexus-heartbeat-dispatch-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root, MINO_NEXUS_MODE="development")
        import mino_nexus.startup
        from mino_nexus.assistant.agent_task_runtime import close_board_heartbeat
        from mino_nexus.casework.execution_resources import close_renewal_worker
        from mino_nexus.core.database import DB_PATH, ensure_db

        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        try:
            check_capacity()
            seed, read = make_requests()
            check_transactions(seed, read)
            check_busy_and_unknown(seed, read)
            check_active_fleet(seed, read)
            check_board_isolation(seed, read)
        finally:
            close_renewal_worker()
            close_board_heartbeat()


if __name__ == "__main__":
    main()
