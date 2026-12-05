#!/usr/bin/env python3
"""Isolated scheduler checks: cross-device FIFO and all-or-nothing account slots."""
import os
from pathlib import Path
import sys
import tempfile
import threading
import traceback
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix="mino-atomic-bundle-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        from mino_nexus.casework import bundle_resources, execution_resources, run_store
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.loop import case_exec
        from mino_nexus.models.device_reservation import DeviceReservation
        from mino_nexus.models.execution_resource import ExecutionResource
        from mino_nexus.models.pool_account import PoolAccount, PoolAccountFacet
        from mino_nexus.platform.identity import execution_user, user_thread
        from mino_nexus.resources import pool_account_store

        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        project, app, owner = "fixture-project", "fixture-app", "fixture-owner"
        package = "com.fixture.app"
        targets = {sn: dict(sn=sn, node_id="node-" + sn, platform="android", target_package=package)
                   for sn in ("A", "B", "C")}
        nodes = {sn: SimpleNamespace(node_id=target["node_id"], owner_user_id=owner, devices={sn: object()})
                 for sn, target in targets.items()}
        registry = SimpleNamespace(resolve=lambda sn: (nodes.get(sn), ""))
        target = dict(package=package, platform="android", env_surface="")
        released_old = threading.Event()
        started_old = threading.Event()
        seen, errors = [], []

        with session_scope() as db:
            for aid in ("buyer", "seller"):
                db.add(PoolAccount(id=aid, project_id=project, env="test", app_ids=[app]))

        def make_doc(rid, sn, slots, *, timeout=900):
            case = run_store.seed_case(rid, {"case_id": "C", "script_path": "tests/C.py", "platform": "android",
                                            "inputs": {"account_slots": slots}}, 0, sn=sn)
            return dict(run_id=rid, client_request_id=rid, request_digest=rid, owner_user_id=owner,
                        project_id=project, app_id=app, env_profile="test", status="running",
                        sn=sn, sns=[sn], platform="android", cases=[case],
                        device_targets={sn: targets[sn]}, resource_queue={},
                        execution_policy={"queue_timeout_sec": timeout, "batch_budget_seconds": 60,
                                          "batch_deadline_at": time.time() + 60})

        def worker(doc):
            rid, sn = doc["run_id"], doc["sn"]
            case = doc["cases"][0]
            group = "device:" + sn
            try:
                with execution_resources.admission(doc, case, project_id=project,
                                                   package=package, platform="android") as request:
                    assert bundle_resources.wait_turn(doc, group, case, request, target) == (True, "")
                    with session_scope() as db:
                        reservation = db.get(DeviceReservation, group)
                        assert reservation.run_id == rid
                        for slot, aid in case["admission_account_slots"].items():
                            lease = db.get(PoolAccount, aid).lease
                            assert (lease["run_id"], lease["slot"], lease["admission_attempt_id"]) == (
                                rid, slot, request["attempt_id"])
                    seen.append((rid, case["execution_unit_id"]))
                    if rid == "old":
                        # Losing the Nexus worker after commit must resume the exact allocation.
                        with run_store._LOCK:
                            run_store._LIVE.pop(rid, None)
                        with execution_resources.admission(doc, case, project_id=project,
                                                           package=package, platform="android") as resumed:
                            assert resumed["attempt_id"] != request["attempt_id"]
                            assert bundle_resources.wait_turn(doc, group, case, resumed, target) == (True, "")
                            assert resumed == request
                        started_old.set()
                        assert released_old.wait(8)
                run_store.patch_case(rid, "C", target_sn=sn, execution_unit_id=case["execution_unit_id"],
                                     status="blocked", execution_started="no", reason_code="synthetic_only")
                assert execution_resources.release(rid, sn, attempt_id=request["attempt_id"])
                bundle_resources.release_turn(rid, group, case["execution_unit_id"])
                run_store.finish(rid, status="failed")
            except BaseException as exc:
                errors.append(exc)
                started_old.set()

        def wait_for_reason(rid, reason):
            end = time.monotonic() + 5
            while time.monotonic() < end:
                waits = run_store.to_task_json(run_store.get(rid))["waiting_resources"]
                if any(wait["reason_code"] == reason for wait in waits):
                    return next(wait for wait in waits if wait["reason_code"] == reason)
                time.sleep(.02)
            raise AssertionError((rid, reason, waits, errors))

        with execution_user(owner), patch("mino_nexus.resources.node_registry.get_registry", return_value=registry):
            assert pool_account_store.try_claim_account_lease(project, "seller", {"run_id": "holder", "sn": "C", "env": "test"}, app_id=app)
            old = run_store.put(make_doc("old", "A", {"buyer": "buyer", "seller": "seller"}))
            newer = run_store.put(make_doc("new", "B", {"buyer": "buyer"}))
            newest = run_store.put(make_doc("newest", "C", {"buyer": "buyer"}))
            # Rebuild the scheduler view from durable rows, not admission's in-memory docs.
            with run_store._LOCK:
                for item in (old, newer, newest):
                    run_store._LIVE.pop(item["run_id"], None)
            old, newer, newest = (run_store.get(item["run_id"]) for item in (old, newer, newest))
            assert old["bundle_queue_rank"] < newer["bundle_queue_rank"] < newest["bundle_queue_rank"]
            assert not pool_account_store.try_claim_account_lease(project, "buyer",
                {"run_id": "late-dynamic", "sn": "B", "env": "test"}, app_id=app)
            threads = [user_thread(target=worker, args=(item,), daemon=True) for item in (newest, newer, old)]
            try:
                threads[0].start()
                threads[1].start()
                wait_for_reason("new", "account_queue_ahead")
                wait_for_reason("newest", "account_queue_ahead")
                threads[2].start()
                wait_for_reason("old", "account_occupied")
                with session_scope() as db:
                    assert not db.get(PoolAccount, "buyer").lease
                    assert db.query(DeviceReservation).count() == 0
                    assert db.query(ExecutionResource).count() == 0
                assert pool_account_store.clear_leases_for_run(project, "holder") == 1
                assert started_old.wait(7) and not errors, errors
                assert [rid for rid, _ in seen] == ["old"]
                with session_scope() as db:
                    assert db.get(PoolAccount, "buyer").lease["run_id"] == "old"
                    assert db.get(PoolAccount, "seller").lease["run_id"] == "old"
                    assert db.get(DeviceReservation, "device:A").run_id == "old"
                    assert db.get(DeviceReservation, "device:B") is None
            finally:
                released_old.set()
                for thread in threads:
                    if thread.ident:
                        thread.join(8)
            assert not errors and not any(thread.is_alive() for thread in threads), errors
            assert [rid for rid, _ in seen] == ["old", "new", "newest"], seen
            assert len({unit for _, unit in seen}) == 3
            print("PASS: older two-slot task wins across A/B/C even when both newer workers poll first; no partial holds")

            failing = run_store.put(make_doc("rollback", "A", {"buyer": "buyer", "seller": "seller"}))
            case = failing["cases"][0]
            original = pool_account_store.try_claim_account_lease
            injected = []

            def fail_second(pid, aid, lease, **kwargs):
                if aid == "seller":
                    db = kwargs["allocation_db"]
                    assert db.get(PoolAccount, "buyer").lease["run_id"] == "rollback"
                    assert db.get(DeviceReservation, "device:A").run_id == "rollback"
                    injected.append(aid)
                    return False
                return original(pid, aid, lease, **kwargs)

            with patch.object(pool_account_store, "try_claim_account_lease", side_effect=fail_second):
                with execution_resources.admission(failing, case, project_id=project, package=package, platform="android") as req:
                    assert bundle_resources.wait_turn(failing, "device:A", case, req, target) == (False, "declared_account_unavailable")
                    assert not req.get("claimed")
            assert injected == ["seller"]
            with session_scope() as db:
                assert not db.get(PoolAccount, "buyer").lease and not db.get(PoolAccount, "seller").lease
                assert db.get(DeviceReservation, "device:A") is None
                assert db.query(ExecutionResource).filter_by(run_id="rollback").count() == 0
            print("PASS: failure after buyer and device were staged rolls back the entire bundle")

            run_store.finish("rollback", status="failed")
            assert pool_account_store.try_claim_account_lease(project, "seller",
                {"run_id": "seller-stays-busy", "sn": "C", "env": "test"}, app_id=app)
            old = run_store.put(make_doc("timeout-head", "A", {"buyer": "buyer", "seller": "seller"}, timeout=2))
            following = run_store.put(make_doc("follows-timeout", "B", {"buyer": "buyer"}))
            queue_wait = old["resource_queue"]["device:A"]
            assert queue_wait["queue_deadline_at"] - queue_wait["queued_at"] == 2
            with run_store._LOCK:
                run_store._LIVE.pop("timeout-head", None)
            assert run_store.get("timeout-head")["resource_queue"]["device:A"] == queue_wait
            queued_dispatches = []

            def dispatch(**kwargs):
                assert kwargs["run_id"] == "follows-timeout"
                queued_dispatches.append((kwargs["run_id"], kwargs["case"]["execution_unit_id"], time.time()))
                with session_scope() as db:
                    assert db.get(DeviceReservation, "device:B").run_id == "follows-timeout"
                    assert db.get(DeviceReservation, "device:A") is None
                    assert db.get(PoolAccount, "seller").lease["run_id"] == "seller-stays-busy"
                    assert db.get(PoolAccount, "buyer").lease["run_id"] == "follows-timeout"
                return {"status": "pass", "execution_started": "yes"}

            original_run_case_list = case_exec._run_case_list

            def traced_case_list(**kwargs):
                try:
                    return original_run_case_list(**kwargs)
                except Exception:
                    traceback.print_exc()
                    raise

            def launch(rid):
                thread = user_thread(target=case_exec._run_in_background,
                                     kwargs=dict(run_id=rid, package=package, playbook={}, provider_id=""), daemon=True)
                thread.start()
                return thread

            with (
                patch("mino_nexus.resources.project_store.require_app", return_value={"project_id": project}),
                patch("mino_nexus.resources.project_store.project_env", return_value={}),
                patch("mino_nexus.casework.script_workspace.get_repo", return_value={}),
                patch("mino_nexus.resources.case_resource_claim.ensure_resource_key_on_case"),
                patch("mino_nexus.resources.case_resource_claim.preflight_device_app_gap", return_value=[]),
                patch("mino_nexus.resources.resource_preflight.run_start_resource_blockers", return_value=[]),
                patch("mino_nexus.loop.script_dispatch.dispatch_script_case", side_effect=dispatch) as dispatched,
                patch.object(case_exec, "_run_case_list", side_effect=traced_case_list),
                patch.object(case_exec, "persist_run_finish"),
                patch.object(case_exec, "emit_testing_task"),
                patch.object(case_exec, "_record_case_preflight_fail") as preflight_log,
                patch.object(case_exec, "release_devices_for_run"),
            ):
                younger_worker = launch("follows-timeout")
                ahead = wait_for_reason("follows-timeout", "account_queue_ahead")
                assert ahead["blockers"] == [{"kind": "account_slot", "slot": "buyer", "reason_code": "account_queue_ahead"}]
                head_worker = launch("timeout-head")
                wait = wait_for_reason("timeout-head", "account_occupied")
                assert wait["blockers"] == [{"kind": "account_slot", "slot": "seller", "reason_code": "account_occupied"}]
                assert wait["queued_at"] < time.time() < wait["queue_deadline_at"]
                with session_scope() as db:
                    assert db.get(DeviceReservation, "device:A") is None
                    assert not db.get(PoolAccount, "buyer").lease
                for thread in (head_worker, younger_worker):
                    thread.join(7)
                    assert not thread.is_alive(), errors
                assert dispatched.call_count == 1
                assert preflight_log.call_count == 1 and preflight_log.call_args.kwargs["reason_code"] == "resource_queue_timeout"
            latest = run_store.get("timeout-head")
            assert latest["resource_queue"]["device:A"]["state"] == "expired"
            assert latest["cases"][0]["reason_code"] == "resource_queue_timeout", latest["cases"][0]
            assert latest["cases"][0]["execution_started"] == "no"
            rid, unit, at = queued_dispatches[0]
            assert (rid, unit) == ("follows-timeout", following["cases"][0]["execution_unit_id"])
            assert at >= queue_wait["queue_deadline_at"]
            assert run_store.get(rid)["cases"][0]["status"] == "pass"
            print("PASS: seller remained held, head took no resources and expired undispatched; younger original unit ran once")

            with session_scope() as db:
                for aid in ("buyer", "seller"):
                    db.add(PoolAccountFacet(project_id=project, account_id=aid, facet_key="role", facet_value=aid))
            criteria = {"buyer": {"all": [{"facet": "role", "op": "in", "value": "seller,buyer"}],
                                  "prefer": [{"facet": "role", "value": "seller"}]},
                        "seller": {"all": [{"facet": "role", "value": "seller"}]}}
            conditional = run_store.put(make_doc("conditional", "A", criteria))
            case = conditional["cases"][0]
            assert not case.get("admission_account_slots")
            for slot, selector in criteria.items():
                assert case["admission_account_filters"][slot] == {"prefer": [], **selector}
            allocated = threading.Event()
            let_go = threading.Event()
            failures = []

            def claim_conditional():
                try:
                    with execution_resources.admission(conditional, case, project_id=project,
                                                       package=package, platform="android") as req:
                        assert bundle_resources.wait_turn(conditional, "device:A", case, req, target) == (True, "")
                        assert req["account_slots"] == {"buyer": "buyer", "seller": "seller"}
                        with session_scope() as db:
                            assert db.get(DeviceReservation, "device:A").run_id == "conditional"
                            for slot, aid in req["account_slots"].items():
                                lease = db.get(PoolAccount, aid).lease
                                assert lease["slot"] == slot and lease["admission_attempt_id"] == req["attempt_id"]
                            assert db.query(ExecutionResource).filter_by(attempt_id=req["attempt_id"], state="held").count() == 3
                        with execution_resources.admission(conditional, case, project_id=project,
                                                           package=package, platform="android") as resumed:
                            assert bundle_resources.wait_turn(conditional, "device:A", case, resumed, target) == (True, "")
                            assert resumed == req
                        allocated.set()
                        assert let_go.wait(6)
                    run_store.patch_case("conditional", "C", target_sn="A", execution_unit_id=case["execution_unit_id"],
                                         status="blocked", execution_started="no")
                    assert execution_resources.release("conditional", "A", attempt_id=req["attempt_id"])
                    bundle_resources.release_turn("conditional", "device:A", case["execution_unit_id"])
                    run_store.finish("conditional", status="failed")
                except BaseException as exc:
                    failures.append(exc)
                    allocated.set()

            waiter = user_thread(target=claim_conditional, daemon=True)
            waiter.start()
            try:
                waiting = wait_for_reason("conditional", "account_occupied")
                assert waiting["blockers"] == [{"kind": "account_slot", "slot": "seller", "reason_code": "account_occupied"}]
                with session_scope() as db:
                    assert db.get(DeviceReservation, "device:A") is None and not db.get(PoolAccount, "buyer").lease
                # One free identity satisfies both filters, but cannot fill both slots.
                with session_scope() as db:
                    db.get(PoolAccount, "buyer").locked = 1
                assert pool_account_store.clear_leases_for_run(project, "seller-stays-busy") == 1
                wait_for_reason("conditional", "account_slots_distinct_unavailable")
                with session_scope() as db:
                    assert db.get(DeviceReservation, "device:A") is None and not db.get(PoolAccount, "seller").lease
                    db.get(PoolAccount, "buyer").locked = 0
                assert allocated.wait(6) and not failures, failures
            finally:
                let_go.set()
                waiter.join(8)
            assert not failures and not waiter.is_alive(), failures
            print("PASS: facet-only buyer/seller wait without partial holds, never share one identity, and recover one complete matching")




if __name__ == "__main__":
    main()
