#!/usr/bin/env python3
"""Disposable queue/coordinator regression; no devices or production database."""
from contextlib import ExitStack
from contextvars import Context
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
    with tempfile.TemporaryDirectory(prefix="mino-durable-pulses-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        from mino_nexus.api import rCaseRunner
        from mino_nexus.casework import run_store
        from mino_nexus.core import execution_pulse, protocol as P
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.loop import run_reconciler, run_recovery, scout_record_tasks as tasks
        from mino_nexus.models.execution_resource import ExecutionResource
        from mino_nexus.models.run_reconciliation import RunReconciliation
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.resources import run_reconciliation as queue, scout_record_store as records
        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        owner, node_id, store_id = "fixture-owner", "fixture-node", "a" * 32
        clock = [time.time()]
        online = [False]
        calls = []
        node = SimpleNamespace(node_id=node_id, owner_user_id=owner, alive=True, send=True,
            runtime_capabilities=[{"id": "case.execution", "contract_version": 1,
                                   "features": [P.SCRIPT_STORE_FEATURE]}])
        registry = SimpleNamespace(get_node=lambda _: node if online[0] else None)

        def fixture(rid, count=1):
            cases = []
            for index in range(count):
                sn = f"{rid}-device-{index}"
                case = run_store.seed_case(rid, {"case_id": f"C{index}"}, index, sn=sn)
                case.update(status="running", report_run_id=f"{rid}-session-{index}")
                cases.append(case)
            doc = run_store.put({"run_id": rid, "owner_user_id": owner, "status": "running",
                "sn": cases[0]["sn"], "sns": [case["sn"] for case in cases], "platform": "android",
                "durable_reconciliation": True, "cases": cases})
            result = []
            for case in doc["cases"]:
                payload = {"run_id": rid, "task_id": rid, "session_id": case["report_run_id"],
                    "attempt_id": case["report_run_id"], "owner_user_id": owner,
                    "case_id": case["case_id"], "sn": case["sn"], "platform": "android",
                    "script_path": "tests/synthetic.py", "execution_timeout_sec": 600,
                    "execution_unit_id": case["execution_unit_id"]}
                row = records.register(node_id=node_id, payload=payload, context={"scoped_store": True})
                row = records.bind_admission_store(row["session_id"], store_id)
                assert records.begin_scoped_submission(row["session_id"], store_id) == 1
                result.append(row)
            return result

        def pulse(rid):
            queue.schedule(rid, wake=True)
            run_reconciler.reconcile_now(rid)
            assert queue.get(rid)["claim_token"] == "", "Coordinator retained its claim while parked"
            assert not [thread for thread in threading.enumerate() if thread.name.startswith("case-run-" + rid)]

        def summary(row, *, status="running", version=1):
            return {**row["payload"], "node_id": node_id, "record_store_id": store_id,
                "status": status, "summary_version": version, "sealed": status != "running",
                "execution_started": "unknown", "execution_stopped": status != "running",
                "resource_isolated": True, "reason_code": "fixture_unknown_write",
                "scout_process_generation": "fixture-generation"}

        def reply(row, capability, params, status="running"):
            calls.append((row["task_id"], row["attempt_id"], capability))
            assert capability != P.SCRIPT_SUBMIT_CAPABILITY, "Lost ACK replayed execution"
            assert params["task_id"] == row["task_id"] and params["attempt_id"] == row["attempt_id"]
            return P.Result(run_id=row["task_id"], status=P.EventStatus.PASS, data=summary(row, status=status))

        with ExitStack() as stack, execution_user(owner):
            stack.enter_context(patch.object(queue, "time", side_effect=lambda: clock[0]))
            stack.enter_context(patch("mino_nexus.resources.node_registry.get_registry", return_value=registry))
            stack.enter_context(patch("mino_nexus.resources.access_scope.node_owner_id", return_value=owner))
            stack.enter_context(patch("mino_nexus.loop.observe.persist_run_finish.persist_run_finish"))
            stack.enter_context(patch("mino_nexus.loop.observe.agent_stream.emit_testing_task"))

            lost = fixture("lost")[0]
            with session_scope() as db:
                db.add(ExecutionResource(resource_key="device:lost", project_id="fixture-project", owner_user_id=owner,
                    run_id="lost", execution_unit_id=lost["payload"]["execution_unit_id"],
                    attempt_id=lost["attempt_id"], sn=lost["sn"], epoch=9, state="isolated", expires_at=0))
            before = len(threading.enumerate())
            pulse("lost")
            assert len(threading.enumerate()) <= before
            assert run_store.task_is_live(run_store.get("lost")) and not calls
            assert records.get(lost["session_id"])["context"]["submission_fence"]["outstanding"]
            print("PASS: offline/lost-ACK attempt parks with original identity and no retained case/parent thread")

            job = queue.get("lost")
            with run_store._LOCK:
                run_store._LIVE.clear()
            scheduled = run_recovery.start_recovered_runs()
            assert "lost" in scheduled and not isinstance(scheduled["lost"], threading.Thread)
            assert queue.get("lost")["task_id"] == job["task_id"]
            assert records.get(lost["session_id"])["attempt_id"] == lost["attempt_id"]
            cancelled = rCaseRunner.cancel_task("lost", {"user_id": owner})
            assert cancelled["data"]["pending"]
            assert queue.get("lost")["due_at"] <= clock[0]
            pulse("lost")
            assert run_store.get("lost")["cancel_requested"] and records.get(lost["session_id"])["cancel_requested"]
            assert run_store.task_is_live(run_store.get("lost")), "Cancel intent fabricated a stopped verdict"
            online[0] = True
            with patch.object(tasks, "_request", side_effect=lambda row, node, cap, params: reply(row, cap, params)):
                pulse("lost")
            assert calls[-1][2] == "record.status", "Outstanding acceptance must be verified before cancel"
            with patch.object(tasks, "_request", side_effect=lambda row, node, cap, params: reply(row, cap, params, "cancelled")):
                pulse("lost")
            assert calls[-1][2] == "record.cancel"
            assert not run_store.task_is_live(run_store.get("lost")) and queue.get("lost")["state"] == "finished"
            with session_scope() as db:
                fence = db.get(ExecutionResource, "device:lost")
                assert (fence.state, fence.epoch) == ("isolated", 9)
            print("PASS: restart/cache loss retains scope; offline cancel persists and wakes; reconnect verifies original ACK then cancels without releasing unknown writes")

            pair = fixture("pair", count=2)
            with patch.object(tasks, "_request", side_effect=lambda row, node, cap, params:
                    reply(row, cap, params, "blocked" if row["case_id"] == "C1" else "running")):
                pulse("pair")
            doc = run_store.get("pair")
            assert [case["status"] for case in doc["cases"]] == ["running", "blocked"]
            assert run_store.task_is_live(doc) and queue.get("pair")["state"] == "pending"
            assert len(records.for_task("pair")) == 2
            online[0] = False
            print("PASS: healthy sibling reaches its sealed result while the parent and lost sibling park")

            claim_row = fixture("claims")[0]
            first = queue.claim(task_id="claims")
            assert first and queue.claim(task_id="claims") is None
            clock[0] += queue.CLAIM_SECONDS + 1
            second = queue.claim(task_id="claims")
            assert second and first["claim_token"] != second["claim_token"]
            assert not queue.finish(first)
            try:
                with execution_pulse.bind(lambda: queue.current(first)):
                    tasks._request(claim_row, node, "record.status", {})
            except execution_pulse.ExecutionYield:
                pass
            else:
                raise AssertionError("Retired coordinator reached the transport")
            queue.schedule("claims", wake=True)
            assert queue.finish(second, progress_hash="stable")
            assert queue.get("claims")["due_at"] <= clock[0], "In-flight wake was lost on completion"
            def other_owner():
                with execution_user("other-owner"):
                    try:
                        queue.schedule("claims")
                    except PermissionError:
                        return
                    raise AssertionError("Queue wake bypassed task ownership")
            Context().run(other_owner)
            print("PASS: durable claims exclude duplicates, fence stale workers/completions and retain in-flight wake revisions")

            wide = fixture("wide", count=12)
            with patch.object(tasks, "wait_attempt", wraps=tasks.wait_attempt) as observe:
                pulse("wide")
                first_batch = {call.args[0]["session_id"] for call in observe.call_args_list}
                observe.reset_mock()
                pulse("wide")
                next_batch = {call.args[0]["session_id"] for call in observe.call_args_list}
            assert len(first_batch) == len(next_batch) == execution_pulse.GROUPS_PER_PULSE
            assert not first_batch & next_batch
            assert [case["report_run_id"] for case in run_store.get("wide")["cases"]] == [row["session_id"] for row in wide]
            print("PASS: wide batches bound per-pulse fan-out and rotate a persistent cursor without changing unit order")

            progress = fixture("progress")[0]
            records.receive(node_id, summary(progress))
            pulse("progress")
            state = queue.get("progress")
            records.receive(node_id, summary(progress))
            assert queue.get("progress")["revision"] == state["revision"]
            assert queue.get("progress")["due_at"] == state["due_at"]
            print("PASS: duplicate summaries do not wake or reset durable backoff")

            projected = fixture("projection")[0]
            records.receive(node_id, summary(projected, status="blocked"))
            probes = len(calls)
            with patch.object(tasks, "project", side_effect=RuntimeError("injected projection failure")):
                pulse("projection")
            assert run_store.task_is_live(run_store.get("projection"))
            assert queue.get("projection")["state"] == "pending"
            pulse("projection")
            assert not run_store.task_is_live(run_store.get("projection")) and len(calls) == probes
            assert records.get(projected["session_id"])["summary_version"] == 1
            print("PASS: failed terminal projection parks and repairs from the same committed receipt without replay")

            fixture("a-ordinary")
            fixture("z-cancelled")
            assert run_store.cancel_run("z-cancelled")["pending"]
            stopping = queue.claim()
            assert stopping["task_id"] == "z-cancelled", "Ordinary backlog starved durable cancellation"
            assert queue.finish(stopping)
            print("PASS: persisted cancel intent receives priority over ordinary due work without stealing an active claim")

            for index in range(32):
                fixture(f"offline-{index}")
            scheduler = run_reconciler.RunReconciler(workers=2)
            try:
                deadline = time.monotonic() + 8
                peak = 0
                while time.monotonic() < deadline:
                    scheduler.tick()
                    peak = max(peak, scheduler.active_count)
                    with session_scope() as db:
                        due = db.query(RunReconciliation).filter(RunReconciliation.state != "finished",
                            RunReconciliation.due_at <= clock[0]).count()
                    if due == 0 and scheduler.active_count == 0:
                        break
                    time.sleep(.01)
                else:
                    raise AssertionError("Offline jobs did not park in bounded pulses")
                assert peak <= 2
                assert not [thread for thread in threading.enumerate() if thread.name.startswith("case-run-offline-")]
                with session_scope() as db:
                    rows = db.query(RunReconciliation).filter(RunReconciliation.task_id.startswith("offline-")).all()
                    assert len(rows) == 32 and all(row.state == "pending" and not row.claim_token for row in rows)
            finally:
                scheduler.close()
            print("PASS: 32 offline attempts share at most two reconciliation workers; no per-attempt or parent waiters remain")
        print("Disposable synthetic scheduling evidence only; no target execution or production mutation.")


if __name__ == "__main__":
    main()
