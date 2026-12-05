#!/usr/bin/env python3
"""Disposable production queue and record projection with a simulated authenticated Scout."""
from contextlib import ExitStack
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix="mino-dynamic-requeue-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        from mino_nexus.casework import run_store
        from mino_nexus.core import protocol as P
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.loop import case_exec, scout_record_tasks, script_callback
        from mino_nexus.loop.script_runtime import ScriptAbort
        from mino_nexus.models.device_reservation import DeviceReservation
        from mino_nexus.models.execution_resource import ExecutionResource
        from mino_nexus.models.pool_account import PoolAccount, PoolAccountFacet
        from mino_nexus.models.resource_ops import DeviceResourceLease
        from mino_nexus.platform.identity import execution_user, user_thread
        from mino_nexus.resources import scout_record_store as records, pool_account_store, resource_claim_tx
        from mino_nexus.resources.accounts import lease, app_scope

        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        owner, project, app, package, node_id = "owner", "project", "app", "demo.package", "demo"
        store_id, revision = "a" * 32, "b" * 40
        surface = "android.app"
        devices = ("A", "B")
        node = SimpleNamespace(node_id=node_id, owner_user_id=owner, devices=dict.fromkeys(devices, object()),
                               record_api_version=1, runtime_capabilities=[{"id": "case.execution", "contract_version": 1,
                                   "features": [P.SCRIPT_STORE_FEATURE, P.SCRIPT_DYNAMIC_ACCOUNT_FEATURE]}])
        registry = SimpleNamespace(resolve=lambda sn: (node if sn in devices else None, ""))
        scope = lambda sn: {"sn": sn, "node_id": node_id, "platform": "android", "target_package": package}
        calls, previous = {}, {}
        stalled, allow_report = threading.Event(), threading.Event()

        def submit(rid, sn):
            case = run_store.seed_case(rid, {"case_id": "C", "script_path": "tests/C.py",
                                            "platform": "android"}, 0, sn=sn)
            return run_store.put({"run_id": rid, "owner_user_id": owner, "project_id": project, "app_id": app,
                "status": "running", "env_profile": "test", "sn": sn, "sns": [sn], "platform": "android",
                "revision": revision, "cases": [case], "resource_queue": {}, "device_targets": {sn: scope(sn)},
                "execution_policy": {"queue_timeout_sec": 60, "batch_budget_seconds": 60, "batch_deadline_at": time.time() + 60}})

        def callback_context(run_id, sid, sn):
            return SimpleNamespace(run_id=run_id, session_id=sid, case_id="C", sn=sn,
                project_id=project, app_id=app, platform="android", env_profile="test", env_surface=surface,
                target_package=package, leased_accounts=[], leased_account_leases=[],
                leased_account_by_slot={}, picked_account={}, resource_lease={})

        def fake_dispatch(*, run_id, case, sn, **_):
            sid = case["report_run_id"]
            calls.setdefault(run_id, []).append((sid, case["execution_unit_id"]))
            attempt = dict(resource_claim_tx._claim.get())
            payload = {"task_id": run_id, "session_id": sid, "attempt_id": sid,
                       "owner_user_id": owner, "case_id": "C", "sn": sn, "platform": "android", "node_id": node_id,
                       "execution_unit_id": case["execution_unit_id"], "execution_timeout_sec": 60, "revision": revision}
            records.register(node_id=node_id, payload=payload, context={"resource_request": attempt,
                             "dynamic_account_requeue": True, "scoped_store": True})
            records.bind_admission_store(sid, store_id)
            with session_scope() as db:
                assert db.get(DeviceReservation, "device:" + sn).run_id == run_id
            if len(calls[run_id]) > 1:
                retry = case["dynamic_account_retry"]
                assert run_id == "safe" and retry["revision"] == revision
                assert retry[P.SCRIPT_STORE_KEY] == store_id and retry["node_id"] == node_id
                assert attempt["account_slots"] == {"first": "A", "seller": "matching"}
                ctx = callback_context(run_id, sid, sn)
                _, error = lease.restore_leases_for_run(ctx, run_id)
                assert not error, error
                again = SimpleNamespace(run_id=run_id, session_id=sid, node_id=node_id, ctx=ctx, case_id="C",
                                        case={**case, "admission_account_slots": attempt["account_slots"]})
                assert script_callback._account(again, {"slot": "seller", "requirements": {"all": [
                    {"facet": "role", "op": "eq", "value": "seller"}]}})["id"] == "matching"

                successor = records.get(sid)
                successor["context"]["dynamic_predecessor"] = retry["previous_session_id"]
                historic = records.get(retry["previous_session_id"])
                with patch.object(scout_record_tasks, "_request", return_value=SimpleNamespace(
                        status=P.EventStatus.PASS, data=historic["summary"])):
                    assert scout_record_tasks._predecessor_confirmed(successor, node, store_id)
                with patch.object(scout_record_tasks, "_request", return_value=SimpleNamespace(
                        status=P.EventStatus.PASS, data={**historic["summary"], "summary_version": 1})):
                    assert not scout_record_tasks._predecessor_confirmed(successor, node, store_id)
                records.receive(node_id, {**payload, "record_store_id": store_id, "status": "skipped",
                    "summary_version": 3, "sealed": True, "execution_started": "no", "execution_stopped": True,
                    "reason_code": "synthetic_completed"})
                return scout_record_tasks.wait_attempt(records.get(sid))

            ctx = callback_context(run_id, sid, sn)
            admission = SimpleNamespace(run_id=run_id, session_id=sid, node_id=node_id, case={}, ctx=ctx, case_id="C")
            first, seller = ({"slot": "first", "requirements": {"all": [{"facet": "id", "op": "eq", "value": sn}]}},
                             {"slot": "seller", "requirements": {"all": [{"facet": "role", "op": "eq", "value": "seller"}]}})
            assert script_callback._account(admission, first)["id"] == sn
            try:
                script_callback._account(admission, seller)
            except ScriptAbort as exc:
                assert exc.reason_code == "resource_account_missing", exc
                assert exc.reason_detail["dynamic_account_retry_candidate"] is True
                stored = records.get(sid)["context"]
                assert stored["dynamic_account_wait"]["selector"]["all"] == seller["requirements"]["all"]
                assert stored["runtime_account_selectors"]["first"]["all"] == first["requirements"]["all"]
            else:
                raise AssertionError("runtime miss did not abort")
            if run_id == "safe":
                stalled.set()
                assert allow_report.wait(8)
            safe = run_id == "safe"
            final = {**payload, "record_store_id": store_id, "status": "blocked", "summary_version": 3,
                     "sealed": True, "execution_started": "no" if safe else "unknown", "execution_stopped": True,
                     "reason_code": "nexus_rejected", "resource_isolated": not safe,
                     "dynamic_account_proof": {"contract": P.SCRIPT_DYNAMIC_ACCOUNT_FEATURE,
                         "code": "resource_account_missing", "external_write": "none" if safe else "unconfirmed"}}
            previous[run_id] = records.receive(node_id, final)
            return scout_record_tasks.wait_attempt(previous[run_id])

        def launch(rid):
            job = user_thread(target=case_exec._run_in_background, kwargs={"run_id": rid, "package": package,
                                  "playbook": {}, "provider_id": ""}, daemon=True)
            job.start()
            return job

        with ExitStack() as stack:
            for fixture in (
                execution_user(owner),
                patch("mino_nexus.resources.node_registry.get_registry", return_value=registry),
                patch("mino_nexus.resources.project_store.require_app", return_value={"project_id": project, "platforms": ["android"]}),
                patch("mino_nexus.resources.project_store.project_env", return_value={"channels": [
                    {"id": surface, "app_id": app, "platform": "android", "kind": "android", "field": "package"}],
                    "profiles": {"test": {surface: {"package": package}}}}),
                patch.object(lease, "list_test_accounts", side_effect=lambda *a, **k: pool_account_store.list_accounts(project)),
                patch.object(app_scope, "validate_project_apps"),
                patch("mino_nexus.resources.app_automation.package_for_app", return_value=package),
                patch("mino_nexus.resources.project_env.resolve_surface_for_app", return_value=surface),
                patch.object(pool_account_store, "read_leased_account_credentials", return_value={"password": "fixture", "otp": "123456"}),
                patch("mino_nexus.resources.account_data.record_request"),
                patch("mino_nexus.casework.script_workspace.get_repo", return_value={}),
                patch("mino_nexus.resources.case_resource_claim.ensure_resource_key_on_case"),
                patch("mino_nexus.resources.case_resource_claim.preflight_device_app_gap", return_value=[]),
                patch("mino_nexus.resources.resource_preflight.run_start_resource_blockers", return_value=[]),
                patch("mino_nexus.loop.script_dispatch.dispatch_script_case", side_effect=fake_dispatch),
                patch.object(case_exec, "persist_run_finish"),
                patch.object(case_exec, "emit_testing_task"),
                patch.object(case_exec, "release_devices_for_run"),
                patch("mino_nexus.loop.observe.persist_run_finish.persist_run_finish"),
                patch("mino_nexus.loop.observe.agent_stream.emit_testing_task"),
            ):
                stack.enter_context(fixture)
            with session_scope() as db:
                for aid, role, phone in [("A", "buyer", "100"), ("B", "buyer", "200"),
                        ("wrong-role", "buyer", "300"), ("wrong-login", "seller", ""),
                        ("matching", "seller", "400")]:
                    db.add(PoolAccount(id=aid, project_id=project, app_ids=[app], env="test", phone=phone,
                                       email=f"{aid}@example.invalid", password="fixture"))
                    db.add(PoolAccountFacet(project_id=project, account_id=aid, facet_key="role", facet_value=role))
            assert pool_account_store.try_claim_account_lease(project, "matching",
                {"run_id": "busy-seller", "sn": "other", "env": "test"}, app_id=app)
            safe = submit("safe", "A")
            unsafe = submit("unsafe", "B")
            good_job, bad_job = launch("safe"), launch("unsafe")
            try:
                assert stalled.wait(7), (calls, run_store.get("safe"))
                with session_scope() as db:
                    assert db.get(DeviceReservation, "device:A").run_id == "safe"
                    assert db.get(PoolAccount, "A").lease["run_id"] == "safe"
                assert run_store.get("safe")["cases"][0]["report_run_id"] == safe["cases"][0]["report_run_id"]
            finally:
                allow_report.set()
            until = time.monotonic() + 7
            while time.monotonic() < until:
                doc = run_store.get("safe")
                if doc["cases"][0].get("dynamic_account_retry"):
                    break
                time.sleep(.02)
            assert doc["status"] == "queued", doc["cases"][0]
            with session_scope() as db:
                assert not db.get(PoolAccount, "A").lease
                assert db.get(DeviceReservation, "device:A") is None
                assert db.query(DeviceResourceLease).filter_by(run_id="safe").count() == 0
            assert scout_record_tasks.project(previous["safe"])  # duplicate projection cannot requeue twice
            with run_store._LOCK:
                run_store._LIVE.pop("safe", None)
            learned = run_store.get("safe")["cases"][0]["runtime_account_selectors"]
            assert set(learned) == {"first", "seller"}
            assert "runtime_account_selectors" not in run_store.to_task_json(run_store.get("safe"), include_cases=True)["cases"][0]
            for _ in range(6):  # Multiple scheduler probes must not send a second Scout dispatch.
                time.sleep(1)
                waiting = run_store.to_task_json(run_store.get("safe"))["waiting_resources"]
                assert waiting[0]["blockers"] == [{"kind": "account_slot", "slot": "seller", "reason_code": "account_occupied"}], waiting
                assert len(calls["safe"]) == 1 and len(records.for_task("safe")) == 1, calls
                with session_scope() as db:
                    assert db.get(DeviceReservation, "device:A") is None
                    assert all(not db.get(PoolAccount, aid).lease for aid in ("A", "wrong-role", "wrong-login"))
            assert pool_account_store.clear_leases_for_run(project, "busy-seller") == 1
            for job in (good_job, bad_job):
                job.join(9)
                assert not job.is_alive(), calls
            assert len(calls["safe"]) == 2 and calls["safe"][0][0] != calls["safe"][1][0]
            assert all(unit == safe["cases"][0]["execution_unit_id"] for _, unit in calls["safe"])
            assert run_store.get("safe")["cases"][0]["status"] == "skipped"
            print("PASS: frozen criteria wait across scheduler probes without device or dispatch; real seller release resumes the same unit exactly once")
            assert calls["unsafe"] == [(unsafe["cases"][0]["report_run_id"], unsafe["cases"][0]["execution_unit_id"])]
            current = run_store.get("unsafe")["cases"][0]
            assert current["reason_code"] == "dynamic_account_write_unconfirmed" and current["resource_isolated"] is True
            with session_scope() as db:
                assert db.get(DeviceReservation, "device:B").run_id == "unsafe"
                assert db.get(PoolAccount, "B").lease["run_id"] == "unsafe"
                assert {row.state for row in db.query(ExecutionResource).filter_by(run_id="unsafe")} == {"isolated"}
            assert not records.release_evidence_confirmed(records.get(previous["unsafe"]["session_id"]))
            print("PASS: even after worker stop, unknown write retains account/device isolation and never redispatches")


if __name__ == "__main__":
    main()
