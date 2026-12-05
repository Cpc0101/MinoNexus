#!/usr/bin/env python3
"""Production queue and lease transactions with a synthetic execution boundary."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix="mino-account-admission-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        from mino_nexus.casework import execution_resources, run_store
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.loop import case_exec
        from mino_nexus.models.device_reservation import DeviceReservation
        from mino_nexus.models.pool_account import PoolAccount
        from mino_nexus.platform.identity import execution_user, user_thread
        from mino_nexus.resources.pool_account_store import clear_leases_for_run, try_claim_account_lease
        from mino_nexus.resources import scout_record_store as records

        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        owner, project, app = "queue-owner", "fixture-project", "fixture-app"
        target = dict(sn="A", node_id="node", platform="android", target_package="com.fixture.app")
        with session_scope() as db:
            db.add(PoolAccount(id="fixed", project_id=project, env="test", app_ids=[app]))
            db.add(PoolAccount(id="other", project_id=project, env="test", app_ids=[app]))
        node = SimpleNamespace(node_id="node", owner_user_id=owner, devices={"A": object()})
        registry = SimpleNamespace(resolve=lambda sn: (node, ""), get_node=lambda _: node)

        def doc(rid, aid, slots=None):
            inputs = {"account_id": aid}
            if slots is not None:
                inputs["account_slots"] = slots
            case = run_store.seed_case(rid, dict(case_id="C", script_path="tests/C.py", inputs=inputs), 0, sn="A")
            return dict(run_id=rid, client_request_id=f"request-{rid}", request_digest=rid, owner_user_id=owner,
                        status="running", project_id=project, app_id=app, env_profile="test", sn="A", sns=["A"],
                        platform="android", cases=[case], resource_queue={}, device_targets={"A": target})

        seen = []
        worker_errors = []

        def synthetic_work(*, cases, run_id, doc, **kwargs):
            try:
                case = cases[0]
                scope = dict(package=target["target_package"], platform="android", env_surface="")
                with execution_resources.admission(doc, case, project_id=project,
                                                   package=scope["package"], platform=scope["platform"]) as req:
                    assert case_exec._await_declared_account(doc, case, req, scope) == (True, "")
                    with session_scope() as db:
                        lease = db.get(PoolAccount, case["admission_account_id"]).lease
                        assert lease["run_id"] == run_id and lease["admission_unit_id"] == case["execution_unit_id"]
                        assert lease["admission_attempt_id"] == req["attempt_id"]
                        assert db.get(DeviceReservation, "device:A").run_id == run_id
                    seen.append((run_id, case["execution_unit_id"]))
                run_store.patch_case(run_id, "C", target_sn="A", execution_unit_id=case["execution_unit_id"],
                                     status="fail", execution_started="no", reason_code="synthetic_only")
                assert execution_resources.release(run_id, "A", attempt_id=req["attempt_id"])
            except Exception as exc:
                worker_errors.append(exc)
                raise

        def start(rid):
            thread = user_thread(target=case_exec._run_in_background,
                                 kwargs=dict(run_id=rid, package="", playbook={}, provider_id=""), daemon=True)
            thread.start()
            return thread

        def join(thread):
            thread.join(8)
            assert not thread.is_alive(), "queued worker did not continue"
            assert not worker_errors, worker_errors

        with (
            execution_user(owner),
            patch("mino_nexus.resources.node_registry.get_registry", return_value=registry),
            patch.object(case_exec, "_run_case_list", side_effect=synthetic_work),
            patch.object(case_exec, "persist_run_finish"),
            patch.object(case_exec, "emit_testing_task"),
            patch.object(case_exec, "release_devices_for_run"),
            patch("mino_nexus.resources.accounts.lease.release_run_lease"),
        ):
            assert try_claim_account_lease(project, "fixed", dict(run_id="original-holder", sn="B", env="test"), app_id=app)
            waiting = run_store.put(doc("waiting", "fixed"))
            unit = waiting["cases"][0]["execution_unit_id"]
            assert waiting["status"] == "queued"
            assert run_store.to_task_json(waiting)["waiting_resources"][0]["reason_code"] == "account_occupied"
            assert run_store.request_receipt("request-waiting")["run_id"] == "waiting"
            try:
                run_store.put(doc("invalid", "does-not-exist"))
            except ValueError as exc:
                assert str(exc) == "declared_account_unavailable"
            else:
                raise AssertionError("invalid exact identity was silently admitted")
            assert run_store.request_receipt("request-invalid") is None
            with session_scope() as db:
                assert db.get(DeviceReservation, "device:A") is None
            queued = start("waiting")
            independent = run_store.put(doc("independent", "other"))
            assert independent["status"] == "queued"   # The device is not held until the bundle commits.
            join(start("independent"))
            assert [event[0] for event in seen] == ["independent"]
            assert clear_leases_for_run(project, "original-holder") == 1
            join(queued)
            assert [event[0] for event in seen] == ["independent", "waiting"]
            assert seen[-1] == ("waiting", unit)
            assert run_store.request_receipt("request-waiting")["run_id"] == "waiting"
            with session_scope() as db:
                assert not db.get(PoolAccount, "fixed").lease
                assert db.get(DeviceReservation, "device:A") is None
            completion = run_store.put(doc("proof", "fixed", {"seller": "other"}))
            case = completion["cases"][0]
            scope = dict(package=target["target_package"], platform="android", env_surface="")
            with execution_resources.admission(completion, case, project_id=project,
                                               package=scope["package"], platform=scope["platform"]) as req:
                assert case_exec._await_declared_account(completion, case, req, scope) == (True, "")
                payload = {"task_id": "proof", "run_id": "proof", "owner_user_id": owner, "session_id": case["report_run_id"],
                           "attempt_id": case["report_run_id"], "case_id": case["case_id"], "sn": "A", "platform": "android"}
                record = records.register(node_id="node", payload=payload, context={"resource_request": dict(req)})
                active = records.receive("node", {**payload, "node_id": "node", "status": "running",
                                                 "summary_version": 1, "execution_started": "yes"})
                assert not records.settle_resources(active)
                assert not execution_resources.release("proof", "A", attempt_id=req["attempt_id"])
                with session_scope() as db:
                    for aid, slot in (("fixed", "default"), ("other", "seller")):
                        lease = db.get(PoolAccount, aid).lease
                        assert (lease["run_id"], lease["slot"], lease["admission_attempt_id"]) == ("proof", slot, req["attempt_id"])
                    assert db.get(DeviceReservation, "device:A").run_id == "proof"
                ended = records.receive("node", {**payload, "node_id": "node", "status": "fail", "sealed": True,
                    "summary_version": 2, "execution_started": "yes", "execution_stopped": True})
                assert ended["attempt_id"] == record["attempt_id"]
                assert records.settle_resources(ended)
                with session_scope() as db:
                    assert not db.get(PoolAccount, "fixed").lease and not db.get(PoolAccount, "other").lease
                from mino_nexus.casework.bundle_resources import release_turn
                run_store.patch_case("proof", "C", target_sn="A", execution_unit_id=case["execution_unit_id"],
                                     status="fail", execution_started="yes")
                release_turn("proof", "device:A", case["execution_unit_id"])
                with session_scope() as db:
                    assert db.get(DeviceReservation, "device:A") is None
            run_store.finish("proof", status="failed")
    print("PASS: exact pinned account waits without holding device; different account runs; lease release wakes original task and unit exactly once")
    print("PASS: both dispatched accounts and device stay held until the original Scout stop receipt")


if __name__ == "__main__":
    main()
