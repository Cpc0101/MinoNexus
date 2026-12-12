#!/usr/bin/env python3
"""Exercise durable device admission and the real Nexus workers with synthetic devices."""
from contextlib import ExitStack
import os
from pathlib import Path
import sys
import tempfile
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix="mino-device-queue-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        from mino_nexus.casework import run_store
        from mino_nexus.casework.task_snapshot import snapshot
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.core.protocol import DeviceManifest
        from mino_nexus.loop import case_runner
        from mino_nexus.models.device_reservation import DeviceReservation
        from mino_nexus.models.execution_resource import ExecutionResource
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.resources.device_admission import busy_for
        from mino_nexus.resources.project_env import default_project_env
        from mino_nexus.resources.run_reconciliation import get as reconciliation

        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        owner = "queue-fixture-owner"
        app = {"id": "queue-fixture-app", "project_id": "queue-fixture-project", "name": "Device queue fixture"}
        roster = [{"sn": sn, "platform": "android", "status": "online", "node_id": "fixture-scout",
                   "owner_user_id": owner, "node_alive": True} for sn in ("A", "B")]
        node = SimpleNamespace(node_id="fixture-scout", owner_user_id=owner, devices={
            row["sn"]: DeviceManifest(sn=row["sn"], platform=row["platform"], channels={"adb": "connected"})
            for row in roster})
        registry = SimpleNamespace(resolve=lambda sn: (node, "") if sn in node.devices else (None, "offline"))
        marks = []
        ran_b, ran_a = Event(), Event()

        def synthetic_worker(*, cases, run_id, **kwargs):
            for case in cases:
                sn = case["sn"]
                with session_scope() as db:
                    reservation = db.get(DeviceReservation, "device:" + sn)
                    assert reservation is not None and reservation.run_id == run_id
                marks.append((run_id, sn, case["execution_unit_id"]))
                run_store.patch_case(run_id, case["case_id"], target_sn=sn,
                                     execution_unit_id=case["execution_unit_id"], status="fail",
                                     execution_started="yes", reason_code="synthetic_result")
                (ran_a if sn == "A" else ran_b).set()

        def holder(rid):
            return run_store.put({"run_id": rid, "owner_user_id": owner, "status": "running",
                                  "sn": "A", "sns": ["A"], "platform": "android",
                                  "device_targets": {"A": roster[0]}, "cases": []})

        def submit(rid, sns, **kwargs):
            return case_runner.run_cases(app, sns=sns, coverage="per_device",
                                         case_ids=["C1"], client_request_id=rid,
                                         async_exec=kwargs.pop("async_exec", True), **kwargs)

        def finish_wait(rid):
            until = time.monotonic() + 8
            while run_store.task_is_live(run_store.get(rid)) and time.monotonic() < until:
                time.sleep(.025)
            assert not run_store.task_is_live(run_store.get(rid)), "durable queue did not resume"

        with ExitStack() as stack, execution_user(owner):
            def mock(name, **kw):
                return stack.enter_context(patch(name, **kw))

            mock("mino_nexus.resources.ui_devices.ui_devices", return_value=roster)
            mock("mino_nexus.resources.node_registry.get_registry", return_value=registry)
            mock("mino_nexus.resources.access_scope.require_owned_device")
            mock("mino_nexus.resources.project_store.project_env", return_value=default_project_env())
            mock("mino_nexus.resources.app_automation.get_automation_config", return_value={"env_profile": "test"})
            mock("mino_nexus.resources.app_automation.get_playbook", return_value={})
            mock("mino_nexus.resources.app_automation.list_app_cases", return_value=[{"case_id": "C1", "name": "C1"}])
            mock("mino_nexus.casework.case_preflight.prepare_cases_for_execution", return_value=([{"case_id": "C1", "name": "C1"}], {"blocked": []}))
            mock("mino_nexus.resources.app_automation.package_for_app", return_value="com.example.fixture")
            mock("mino_nexus.casework.script_workspace.get_repo", return_value={})
            mock("mino_nexus.platform.llm.client.resolve_regression_provider", return_value=({}, {}))
            mock("mino_nexus.loop.case_runner.emit_testing_task")
            mock("mino_nexus.loop.case_exec.emit_testing_task")
            mock("mino_nexus.loop.case_exec.persist_run_finish")
            mock("mino_nexus.loop.case_exec._run_case_list", side_effect=synthetic_worker)
            mock("mino_nexus.loop.case_exec.release_devices_for_run")
            from mino_nexus.loop.run_reconciler import RunReconciler
            scheduler = RunReconciler().start()
            stack.callback(scheduler.close)

            holder("holder")
            receipt = submit("request-ab", ["A", "B"])
            task = receipt["task_id"]
            assert receipt["execution_pending"] and receipt["waiting_resources"][0]["sns"] == ["A"]
            assert run_store.request_receipt("request-ab")["run_id"] == task
            assert ran_b.wait(5), marks
            assert not ran_a.is_set()
            assert marks[0][:2] == (task, "B")
            assert busy_for(roster[0]) == "holder"
            until = time.monotonic() + 5
            while busy_for(roster[1]) and time.monotonic() < until:
                time.sleep(.01)
            assert not busy_for(roster[1]), "finished B was not returned while A waits"
            waiting = snapshot(run_store.get(task), view="summary")
            assert waiting["status"] == "queued" and waiting["waiting_resources"][0]["sns"] == ["A"]
            assert submit("request-ab", ["A", "B"])["task_id"] == task
            assert reconciliation(task)["task_id"] == task

            second = submit("request-a2", ["A"])["task_id"]
            cancelled = submit("request-cancel", ["A"])["task_id"]
            assert run_store.cancel_run(cancelled)["ok"]
            finish_wait(cancelled)
            assert not any(mark[0] == cancelled for mark in marks)
            run_store.finish("holder", status="cancelled")
            finish_wait(task)
            finish_wait(second)
            assert [(rid, sn) for rid, sn, _ in marks] == [(task, "B"), (task, "A"), (second, "A")], marks
            assert not busy_for(roster[0]) and not busy_for(roster[1])
            assert len({unit for _, _, unit in marks}) == 3
            print("PASS: A busy, B starts and releases; A runs automatically in FIFO order; one original task; queued cancellation")

            holder("restart-holder")
            scheduler.close()
            restart_receipt = submit("request-restart", ["A"])
            restarted = restart_receipt["task_id"]
            assert restart_receipt["status"] == "queued"
            assert reconciliation(restarted)["state"] == "pending" and not reconciliation(restarted)["claim_token"]
            with run_store._LOCK:
                run_store._LIVE.clear()
            assert restarted in run_store.reconcile_stale_running_runs()
            assert snapshot(run_store.get(restarted), view="summary")["waiting_resources"][0]["sns"] == ["A"]
            scheduler = RunReconciler().start()
            stack.callback(scheduler.close)
            run_store.finish("restart-holder", status="cancelled")
            finish_wait(restarted)
            assert sum(rid == restarted and sn == "A" for rid, sn, _ in marks) == 1
            assert run_store.request_receipt("request-restart")["run_id"] == restarted
            print("PASS: reload persisted queue, recover original run, dispatch once without resubmission")

            holder("isolated-holder")
            with session_scope() as db:
                db.add(ExecutionResource(resource_key="device:A", project_id=app["project_id"], owner_user_id=owner,
                    run_id="isolated-holder", execution_unit_id="isolated-unit", attempt_id="isolated-attempt",
                    sn="A", epoch=1, state="isolated", expires_at=0))
            run_store.finish("isolated-holder", status="cancelled", release=False)
            isolated = submit("request-isolated", ["A"])
            assert isolated["waiting_resources"][0]["reason_code"] == "resource_isolated"
            assert not any(rid == isolated["task_id"] for rid, _, _ in marks)
            # Emulate the committed result of the separate stop-evidence transaction.
            with session_scope() as db:
                fence = db.get(ExecutionResource, "device:A")
                fence.state, fence.epoch = "released", 2
            run_store.notify_resource_change()
            finish_wait(isolated["task_id"])
            assert sum(rid == isolated["task_id"] and sn == "A" for rid, sn, _ in marks) == 1
            print("PASS: terminal status did not bypass an isolated device; confirmed release woke the original task")
            holder("ordinary-timeout-holder")
            timed = submit("request-ordinary-timeout", ["A"], queue_timeout_sec=1)
            wait = timed["waiting_resources"][0]
            assert wait["blockers"] == [{"kind": "device", "sn": "A", "reason_code": "resource_busy"}], wait
            assert wait["queue_deadline_at"] - wait["queued_at"] == 1
            assert submit("request-ordinary-timeout", ["A"], queue_timeout_sec=1)["task_id"] == timed["task_id"]
            finish_wait(timed["task_id"])
            timed_case = run_store.get(timed["task_id"])["cases"][0]
            assert timed_case["reason_code"] == "resource_queue_timeout" and timed_case["execution_started"] == "no"
            assert busy_for(roster[0]) == "ordinary-timeout-holder"
            assert not any(rid == timed["task_id"] for rid, _, _ in marks)
            run_store.finish("ordinary-timeout-holder", status="cancelled")
            print("PASS: device blocker SN and deadline projected, queue timeout did not touch the current holder")

            complete = submit("request-sync-completes", ["B"], async_exec=False)
            assert not complete["execution_pending"] and not run_store.task_is_live(complete), complete
            assert sum(rid == complete["task_id"] for rid, _, _ in marks) == 1
            scheduler.close()
            with patch.object(case_runner, "_SYNC_WAIT_BUDGET_SEC", .04):
                start = time.monotonic()
                pending = submit("request-sync-deadline", ["B"], async_exec=False)
                assert time.monotonic() - start < 2 and pending["execution_pending"]
            assert reconciliation(pending["task_id"])["state"] == "pending"
            scheduler = RunReconciler().start()
            stack.callback(scheduler.close)
            finish_wait(pending["task_id"])
            assert sum(rid == pending["task_id"] for rid, _, _ in marks) == 1
            print("PASS: synchronous budget waits for the same durable worker, or returns its pending receipt at the deadline")
            print("Synthetic executor only; no real device, Scout connection, or business database.")


if __name__ == "__main__":
    main()
