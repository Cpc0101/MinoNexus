#!/usr/bin/env python3
"""Receipt lookup timeout, resource quarantine, and recovery of the original attempt."""
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def wait_until(check, seconds=7):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(.025)
    raise AssertionError("condition did not become true")


def drive_attempt(tasks, records, sid):
    """Drive independent pulses under the fixture's own finite deadline."""
    end = time.monotonic() + 15
    while time.monotonic() < end:
        result = tasks.wait_attempt(records.get(sid))
        if not result.get("execution_pending"):
            return result
        time.sleep(.025)
    raise AssertionError("receipt fixture exceeded its pulse budget")


def main():
    with tempfile.TemporaryDirectory(prefix="mino-receipt-verification-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        from mino_nexus.casework import bundle_resources, execution_resources, run_store
        from mino_nexus.core import protocol as P
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.loop import scout_record_tasks
        from mino_nexus.loop.lease_reaper import reap_expired_account_leases
        from mino_nexus.models.device_reservation import DeviceReservation
        from mino_nexus.models.execution_resource import ExecutionResource
        from mino_nexus.models.pool_account import PoolAccount
        from mino_nexus.models.resource_ops import DeviceResourceLease
        from mino_nexus.platform.identity import execution_user, user_thread
        from mino_nexus.resources import pool_account_store, scout_record_store as records, scout_receipt_verification as check

        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        owner, node_id, sn, project, app = "owner", "scout", "A", "pool", "app"
        store_id, package = "a" * 32, "demo.app"
        node = SimpleNamespace(node_id=node_id, owner_user_id=owner, alive=True, send=True, record_api_version=1,
            devices={sn: object()}, runtime_capabilities=[{"id": "case.execution", "contract_version": 1,
                "features": [P.SCRIPT_STORE_FEATURE]}])
        registry = SimpleNamespace(resolve=lambda _: (node, ""), get_node=lambda _: node)
        with session_scope() as db:
            db.add(PoolAccount(id="pinned", project_id=project, app_ids=[app], env="test"))

        def register(rid, *, with_account=False):
            raw = {"case_id": "C", "platform": "android", "script_path": "tests/C.py",
                   "inputs": {"account_slots": {"buyer": "pinned"}} if with_account else {}}
            case = run_store.seed_case(rid, raw, 0, sn=sn)
            doc = run_store.put({"run_id": rid, "owner_user_id": owner, "project_id": project, "app_id": app,
                "status": "running", "env_profile": "test", "sn": sn, "sns": [sn], "platform": "android",
                "cases": [case], **({"resource_queue": {}} if with_account else {}),
                "device_targets": {sn: {"sn": sn, "node_id": node_id, "platform": "android"}}})
            case = doc["cases"][0]
            with execution_resources.admission(doc, case, project_id=project, package=package, platform="android") as req:
                if with_account:
                    assert bundle_resources.wait_turn(doc, "device:A", case, req,
                        {"package": package, "platform": "android", "env_surface": ""}) == (True, "")
                else:
                    req = {}
                sid = case["report_run_id"]
                payload = {"task_id": rid, "run_id": rid, "session_id": sid, "attempt_id": sid, "owner_user_id": owner,
                    "node_id": node_id, "case_id": "C", "sn": sn, "platform": "android", "script_path": "tests/C.py",
                    "execution_unit_id": case["execution_unit_id"], "execution_timeout_sec": 60}
                records.register(node_id=node_id, payload=payload, context={"scoped_store": True,
                    "dynamic_account_requeue": True, "resource_request": req, "scout_admission_deadline_at": time.time() - 1})
            records.bind_admission_store(sid, store_id)
            assert records.begin_scoped_submission(sid, store_id) == 1
            return payload

        calls, results = [], []
        allow_receipt = threading.Event()
        with (
            execution_user(owner),
            patch("mino_nexus.resources.node_registry.get_registry", return_value=registry),
            patch("mino_nexus.resources.access_scope.node_owner_id", return_value=owner),
            patch("mino_nexus.loop.observe.persist_run_finish.persist_run_finish"),
            patch("mino_nexus.loop.observe.agent_stream.emit_testing_task"),
            patch.object(check, "VERIFY_SECONDS", .25),
        ):
            payload = register("lost", with_account=True)
            sid = payload["session_id"]
            assert scout_record_tasks.project(records.get(sid))
            terminal = {**payload, "record_store_id": store_id, "status": "skipped", "summary_version": 3, "sealed": True,
                        "reason_code": "synthetic_done", "execution_started": "no", "execution_stopped": True}

            def wire(row, node, cap, params):
                calls.append(cap)
                assert cap == "record.status"
                data = terminal if allow_receipt.is_set() else P.script_admission_receipt(
                    "not_accepted", "record_not_found", {**params, "record_store_id": store_id})
                return P.Result(run_id=row["task_id"], status=P.EventStatus.PASS, data=data)

            with patch.object(scout_record_tasks, "_request", side_effect=wire):
                job = user_thread(target=lambda: results.append(drive_attempt(scout_record_tasks, records, sid)), daemon=True)
                job.start()
                try:
                    def timed_out():
                        doc = run_store.to_task_json(run_store.get("lost"), include_cases=True)
                        return doc if any(wait.get("reason_code") == check.TIMEOUT for wait in doc["waiting_resources"]) else None

                    task = wait_until(timed_out)
                    assert task["resource_isolated"] and task["execution_pending"] and not task["finished_at"]
                    wait = task["waiting_resources"][0]
                    assert (wait["attempt_id"], wait["session_id"], wait["node_id"], wait["verification_reason"]) == (
                        sid, sid, node_id, "record_history_unconfirmed")
                    incident = records.get(sid)["context"]["receipt_verification"]
                    assert incident["state"] == "timed_out" and incident["deadline_at"] - incident["started_at"] == .25
                    assert records.get(sid)["summary_version"] == 0
                    with session_scope() as db:
                        fence_rows = db.query(ExecutionResource).filter_by(run_id="lost").all()
                        assert len(fence_rows) == 2 and all(
                            row.state == "isolated" and row.detail["scout_receipt_hold"] == sid for row in fence_rows)
                        for resource in fence_rows:
                            resource.expires_at = 0
                        lease = db.get(PoolAccount, "pinned")
                        lease.lease = {**lease.lease, "expires_at": "2000-01-01T00:00:00+00:00"}
                    assert not reap_expired_account_leases(now=time.time(), grace_sec=0)
                    assert pool_account_store.clear_leases_for_run(project, "lost") == 0
                    assert not records.settle_resources(records.get(sid))
                    with run_store._LOCK:
                        run_store._LIVE.pop("lost", None)
                    assert timed_out()["waiting_resources"][0] == wait
                    # The caller's cancellation request must not hide or bypass verification.
                    assert run_store.cancel_run("lost")["pending"]
                    assert timed_out()["waiting_resources"][0] == wait
                    probes = len(calls)
                    wait_until(lambda: len(calls) > probes)
                    assert records.get(sid)["context"]["receipt_verification"] == incident
                    with session_scope() as db:
                        assert db.get(DeviceReservation, "device:A").run_id == "lost"
                        assert db.get(PoolAccount, "pinned").lease["run_id"] == "lost"
                finally:
                    allow_receipt.set()
                    job.join(8)
                assert not job.is_alive() and results and results[0]["status"] == "skipped", (calls, results)
                assert len(calls) >= 3 and all(cap == "record.status" for cap in calls)
            end = run_store.to_task_json(run_store.get("lost"), include_cases=True)
            assert end["finished_at"] and not end["waiting_resources"] and not end["resource_isolated"]
            assert end["cases"][0]["attempt_id"] == sid
            assert records.get(sid)["context"]["receipt_verification"]["state"] == "confirmed"
            assert len(records.for_task("lost")) == 1
            with session_scope() as db:
                assert db.get(DeviceReservation, "device:A") is None
                assert not db.get(PoolAccount, "pinned").lease
                assert db.query(DeviceResourceLease).filter_by(run_id="lost").count() == 0
                assert {row.state for row in db.query(ExecutionResource).filter_by(run_id="lost")} == {"released"}
            print("PASS: expired verification keeps the original attempt visible and resources quarantined; only its restored sealed receipt closes and releases")

            from concurrent.futures import ThreadPoolExecutor
            from fastapi import FastAPI, Request
            from fastapi.testclient import TestClient
            from mino_nexus.api import rCaseRunner
            from mino_nexus.contract.ownership import bind_user, reset_user
            from mino_nexus.models.resource_ops import ResourceAllocationLog

            http = FastAPI()
            http.include_router(rCaseRunner.router)
            identities = {"owner": "admin", "reviewer": "admin", "other": "user"}

            @http.middleware("http")
            async def fixture_identity(request: Request, call_next):
                actor = request.headers["x-fixture-user"]
                token = bind_user(actor)
                try:
                    return await call_next(request)
                finally:
                    reset_user(token)

            def fixture_session(request: Request):
                actor = request.headers["x-fixture-user"]
                return {"user_id": actor, "role": identities[actor]}

            http.dependency_overrides[rCaseRunner.current_session] = fixture_session
            manual = register("manual", with_account=True)
            sid = manual["session_id"]
            with session_scope() as db:
                from mino_nexus.models.run import AppRegressionRun
                run = db.get(AppRegressionRun, "manual")
                run.payload = {**run.payload, "write_safety": {"external-write-1": {
                    "state": "isolated", "attempt_id": sid, "sn": sn,
                    "execution_unit_id": manual["execution_unit_id"]}}}
            with run_store._LOCK:
                run_store._LIVE.pop("manual", None)

            manual_calls, manual_results = [], []

            stop_fixture = threading.Event()

            def missing(row, node, cap, params):
                if stop_fixture.is_set():
                    return P.Result(run_id="manual", status=P.EventStatus.PASS, data={**manual, "record_store_id": store_id,
                                    "status": "skipped", "summary_version": 1, "sealed": True})
                manual_calls.append(cap)
                assert cap == "record.status"
                return P.Result(run_id="manual", status=P.EventStatus.PASS, data=P.script_admission_receipt(
                    "not_accepted", "record_not_found", {**params, "record_store_id": store_id}))

            def assert_isolated():
                with session_scope() as db:
                    assert db.get(DeviceReservation, "device:A").run_id == "manual"
                    assert db.get(PoolAccount, "pinned").lease["run_id"] == "manual"
                    rows = db.query(ExecutionResource).filter_by(run_id="manual").all()
                    assert len(rows) == 2 and {row.state for row in rows} == {"isolated"}
                    return {row.resource_key: row.epoch for row in rows}

            with patch.object(scout_record_tasks, "_request", side_effect=missing), TestClient(http) as client:
                job = user_thread(target=lambda: manual_results.append(drive_attempt(scout_record_tasks, records, sid)),
                                  daemon=True)
                job.start()
                try:
                    wait_until(lambda: check.active(records.get(sid)["context"]).get("state") == "timed_out")
                    original_epochs = assert_isolated()
                    endpoint = f"{rCaseRunner.router.prefix}/tasks/manual/receipt-closures/{sid}"
                    headers = lambda actor: {"x-fixture-user": actor}
                    inspect = lambda actor: client.get(endpoint, headers=headers(actor))
                    submit = lambda evidence: client.post(endpoint, headers=headers(owner), json={"attempt_id": sid, "evidence": evidence})
                    approve = lambda actor, review_id, stopped=True, writes=True: client.post(
                        endpoint + "/approve", headers=headers(actor), json={"review_id": review_id, "stopped": stopped,
                                                                             "writes_resolved": writes})
                    item = inspect(owner).json()["data"]
                    assert item["scope"]["attempt_id"] == sid and item["scope"]["devices"][0]["sn"] == sn
                    assert item["scope"]["accounts"][0]["account_id"] == "pinned" and item["scope"]["write_actions"] == ["external-write-1"]
                    assert inspect("other").status_code == 404 and inspect("reviewer").status_code == 404
                    assert submit({}).status_code == 422
                    evidence = {"stop_ref": "ops-audit:110", "stop_finding": "Original worker tree and execution channel stopped",
                                "write_ref": "business-audit:220", "write_finding": "Original transaction definitely committed",
                                "write_outcome": "committed"}
                    assert submit({**evidence, "write_outcome": "unknown"}).status_code == 422
                    assert submit({**evidence, "stop_ref": "   "}).status_code == 422
                    review = submit(evidence).json()["data"]["review"]
                    assert inspect("reviewer").json()["data"]["can_approve"]
                    assert approve("other", review["review_id"]).status_code == 403
                    assert approve(owner, review["review_id"]).status_code == 409
                    assert approve("reviewer", review["review_id"], stopped=False).status_code == 409
                    assert approve("reviewer", review["review_id"], writes=False).status_code == 409
                    assert assert_isolated() == original_epochs

                    new_review = submit({**evidence, "write_ref": "business-audit:221"}).json()["data"]["review"]
                    assert approve("reviewer", review["review_id"]).status_code == 409
                    assert assert_isolated() == original_epochs
                    # A subsequent exact-attempt write invalidates the reviewed scope.
                    with session_scope() as db:
                        run = db.get(AppRegressionRun, "manual")
                        run.payload = {**run.payload, "write_safety": {**run.payload["write_safety"],
                            "external-write-2": {"state": "pending", "attempt_id": sid, "sn": sn}}}
                    assert approve("reviewer", new_review["review_id"]).status_code == 409
                    assert assert_isolated() == original_epochs
                    print("PASS: missing/unknown evidence, self-approval and changed write scope cannot release the isolated original device or account")

                    current = submit({**evidence, "write_finding": "Both original transactions definitively committed"}).json()["data"]["review"]
                    with ThreadPoolExecutor(max_workers=2) as executor:
                        responses = list(executor.map(lambda _: approve("reviewer", current["review_id"]), range(2)))
                    assert [response.status_code for response in responses] == [200, 200]
                    assert responses[0].json() == responses[1].json()
                    closed = responses[0].json()["data"]["review"]
                    assert closed["state"] == "closed" and closed["approved_by"] == "reviewer"
                    job.join(6)
                    assert not job.is_alive() and manual_results[0]["reason_code"] == "record_manually_closed"
                    assert manual_calls and set(manual_calls) == {"record.status"}

                finally:
                    stop_fixture.set()
                    job.join(8)

            assert records.begin_scoped_submission(sid, store_id) is None
            assert len(records.for_task("manual")) == 1
            late = {**manual, "record_store_id": store_id, "status": "skipped", "summary_version": 8, "sealed": True}
            from mino_nexus.loop import script_callback
            ack = script_callback.handle(node_id, P.Execute(run_id="manual", step_idx=-1, sn=sn,
                platform="android", capability_id="record.sync", params=late))
            assert ack.status == P.EventStatus.PASS and ack.data["ack_version"] == 8
            index = records.get(sid)
            assert index["summary_version"] == 0 and index["summary"] == {} and index["status"] == "blocked"
            assert not records.web_stop_recovery_candidate({**index, "payload": {"platform": "web"}})
            with run_store._LOCK:
                run_store._LIVE.pop("manual", None)
            closed_doc = run_store.get("manual")
            assert closed_doc["finished_at"] and closed_doc["status"] == "blocked"
            assert closed_doc["cases"][0]["reason_code"] == "record_manually_closed"
            assert all(item["state"] == "recovered" for item in closed_doc["write_safety"].values())
            assert not run_store.to_task_json(closed_doc)["waiting_resources"]
            with session_scope() as db:
                assert not db.get(PoolAccount, "pinned").lease
                assert db.get(DeviceReservation, "device:A") is None
                assert db.query(DeviceResourceLease).filter_by(run_id="manual").count() == 0
                rows = db.query(ExecutionResource).filter_by(run_id="manual").all()
                assert all(row.state == "released" and row.epoch == original_epochs[row.resource_key] + 1 for row in rows)
                assert db.query(ResourceAllocationLog).filter_by(run_id="manual", action="lease_release").count() == 1
            print("PASS: evidence-backed independent approval commits exactly once; duplicates and late receipts never replay or overwrite the attempt")

            known = register("rollback")
            sid = known["session_id"]
            acknowledged = {**known, "record_store_id": store_id, "status": "running", "summary_version": 4,
                            "sealed": False, "execution_started": "yes", "last_event_seq": 9}
            assert records.receive(node_id, acknowledged)["summary_version"] == 4
            assert check.note(records.get(sid), reason="record_store_rollback")
            assert records.receive(node_id, {**acknowledged, "summary_version": 3}, verified_lookup=True)["summary_version"] == 4
            assert check.active(records.receive(node_id, acknowledged)["context"])
            assert not check.active(records.receive(node_id, acknowledged, verified_lookup=True)["context"])
            print("PASS: stale and same-watermark outbox records do not clear a rollback; the original authenticated current lookup does")


if __name__ == "__main__":
    main()
