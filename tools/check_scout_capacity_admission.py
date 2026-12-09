#!/usr/bin/env python3
"""Pass authenticated synthetic Scout receipts through the real Nexus reconciliation loop."""
import os
import json
from pathlib import Path
import sys
import tempfile
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix="mino-scout-admission-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        from mino_nexus.casework import run_store
        from mino_nexus.core import protocol as P
        from mino_nexus.core.database import DB_PATH, ensure_db
        from mino_nexus.loop import scout_record_tasks as tasks
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.resources import scout_record_store as records

        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        owner = "owner"
        node = SimpleNamespace(node_id="node", owner_user_id=owner, alive=True, send=True,
            runtime_capabilities=[{"id": "case.execution", "contract_version": 1,
                                   "features": [P.SCRIPT_ADMISSION_KEY, P.SCRIPT_STORE_FEATURE]}])

        def fixture(rid, *, context=None, wire_scope=None, case_id="case", script_path="test_case.py"):
            case = run_store.seed_case(rid, {"case_id": case_id}, 0, sn="webnode")
            if wire_scope:
                case["report_run_id"] = wire_scope["session_id"]
            run_store.put({"run_id": rid, "owner_user_id": owner, "status": "running",
                           "cases": [case], "revision": "a" * 40})
            sid = case["report_run_id"]
            scope = wire_scope or dict(task_id=rid, session_id=sid, attempt_id=sid, owner_user_id=owner)
            payload = dict(scope, run_id=rid, case_id=case_id, sn="webnode", platform="web",
                           script_path=script_path, execution_unit_id=case["execution_unit_id"], execution_timeout_sec=90)
            return records.register(node_id=node.node_id, payload=payload,
                context={"device_hint": {P.SCRIPT_ADMISSION_KEY: True}, **(context or {})}), scope

        def reply(status=P.EventStatus.PASS, error="", data=None):
            return P.Result(run_id="ignored-by-stub", status=status, error=error, data=data)

        absent = reply(P.EventStatus.FAIL, "record_not_found")

        def wire(rpc, *steps):
            sequence = iter(steps)
            calls = []

            def send(row, node, cap, params):
                calls.append(cap)
                want, deliver = next(sequence)
                assert want == cap, (want, cap)
                return deliver(row, params) if callable(deliver) else deliver

            def fail_if_projection_retries(tag, message):
                if message.startswith("terminal projection retry") or sys.exc_info()[0] in {AssertionError, StopIteration}:
                    raise

            with (
                patch.object(tasks.SLog, "w", side_effect=fail_if_projection_retries),
                patch.object(tasks, "_request", side_effect=send),
                patch("mino_nexus.resources.node_registry.get_registry", return_value=SimpleNamespace(get_node=lambda _: node)),
                patch("mino_nexus.resources.access_scope.node_owner_id", return_value=owner),
                patch.object(tasks.time, "sleep"),
                patch("mino_nexus.loop.observe.persist_run_finish.persist_run_finish"),
                patch("mino_nexus.loop.observe.agent_stream.emit_testing_task"),
            ):
                for _ in range(len(steps) + 2):
                    result = tasks.wait_attempt(rpc)
                    if not result.get("execution_pending"):
                        break
            assert next(sequence, None) is None, calls
            return result

        with execution_user(owner):
            row, scope = fixture("resume")
            deferred = reply(data=P.script_admission_receipt("deferred", "scout_web_capacity", scope))

            def lost_ack(original, params):
                assert params == row["payload"] and original["attempt_id"] == row["attempt_id"]
                assert records.get(row["session_id"])["summary_version"] == 0
                assert run_store.to_task_json(run_store.get("resume"))["waiting_resources"][0]["reason_code"] == "scout_web_capacity"
                raise TimeoutError("synthetic lost ACK")

            def terminal(original, params):
                assert params == scope
                return reply(data={**original["payload"], "node_id": "node", "status": "fail",
                                   "sealed": True, "summary_version": 2, "execution_started": "yes"})

            result = wire(row, ("record.status", absent), ("script.submit", deferred),
                          ("record.status", absent), ("script.submit", lost_ack), ("record.status", terminal))
            assert result["status"] == "fail" and records.get(row["session_id"])["summary_version"] == 2
            assert not run_store.to_task_json(run_store.get("resume"))["waiting_resources"]

            row, scope = fixture("cancel")
            records.request_cancel("cancel")
            acknowledged = P.script_admission_receipt("cancelled_before_accept", "task_cancelled", scope)

            def valid_fence(original, params):
                assert params == {**scope, P.SCRIPT_ADMISSION_KEY: True}
                assert records.get(original["session_id"])["status"] == "queued"
                return reply(data=acknowledged)

            result = wire(row, ("record.cancel", absent),
                          ("record.cancel", reply(data={**acknowledged, "attempt_id": "wrong"})),
                          ("record.cancel", valid_fence))
            assert result["status"] == "cancelled" and result["execution_started"] == "no"
            print("PASS: same-attempt Web retry; lost ACK lookup; wrong identity and absent record cannot commit cancellation; verified fence settles")

            from mino_nexus.casework.execution_policy import start_attempt
            now = datetime.now(timezone.utc).timestamp()
            row, scope = fixture("scoped", context={"scoped_store": True, "scout_admission_deadline_at": now + 120,
                                                    "hard_batch_deadline_at": now + 22})
            case = run_store.get("scoped")["cases"][0]
            end = start_attempt("scoped", case, scoped_admission=True)
            assert end > now and "attempt_deadline_at" not in run_store.get("scoped")["cases"][0]
            identity = "b" * 32
            accepted_at = datetime.fromtimestamp(now - 35, timezone.utc).isoformat()

            def replaced(original, _params):
                assert original["context"][P.SCRIPT_STORE_KEY] == identity
                return reply(P.EventStatus.FAIL, "record_store_changed")

            def original_receipt(original, _params):
                assert run_store.to_task_json(run_store.get("scoped"))["waiting_resources"][0]["reason_code"] == "record_store_changed"
                assert not records.get(original["session_id"])["summary_version"]
                assert "attempt_deadline_at" not in run_store.get("scoped")["cases"][0]
                return reply(data={**original["payload"], "node_id": "node", "status": "fail", "sealed": True,
                                   "summary_version": 2, P.SCRIPT_STORE_KEY: identity, "created_at": accepted_at})

            result = wire(row, ("record.admission_scope", reply(data={**scope, P.SCRIPT_STORE_KEY: identity})),
                          ("record.status", absent),
                          ("record.status", reply(data=P.script_admission_receipt(
                              "not_accepted", "record_not_found", {**scope, P.SCRIPT_STORE_KEY: identity}))),
                          ("script.submit", reply(data=P.script_admission_receipt(
                              "deferred", "scout_web_capacity", {**scope, P.SCRIPT_STORE_KEY: identity}))),
                          ("record.status", replaced), ("record.status", original_receipt))
            assert result["status"] == "fail"
            assert abs(run_store.get("scoped")["cases"][0]["attempt_deadline_at"] - (now + 22)) < 0.1
            try:
                records.bind_admission_store(row["session_id"], "d" * 32)
            except ValueError as exc:
                assert str(exc) == "record_store_changed"
            else:
                raise AssertionError("replacement scope must never rebind")
            print("PASS: store binding is durable, replacement neither submits nor settles; execution budget starts on acceptance and obeys hard batch cap")
            row, scope = fixture("expired", context={"scoped_store": True, "scout_admission_deadline_at": now - 10})
            fenced = P.script_admission_receipt("cancelled_before_accept", "task_cancelled",
                                                {**scope, P.SCRIPT_STORE_KEY: identity})
            result = wire(row, ("record.admission_scope", reply(data={**scope, P.SCRIPT_STORE_KEY: identity})),
                          ("record.cancel", absent), ("record.cancel", reply(data=fenced)))
            assert result["status"] == "blocked" and result["execution_started"] == "no"
            assert result["reason_code"] == "scout_admission_deadline_exceeded"
            print("PASS: expired admission never sends script.submit and waits for the original store's cancellation fence")

            wire_data = json.loads(Path(sys.argv[1]).read_text()) if len(sys.argv) > 1 else None
            rollback_id = wire_data["scope"]["task_id"] if wire_data else "rollback"
            remote = wire_data["terminal"] if wire_data else {"case_id": "case", "script_path": "test_case.py"}
            ids = {key: wire_data["scope"][key] for key in ("task_id", "session_id", "attempt_id", "owner_user_id")} if wire_data else None
            row, scope = fixture(rollback_id, context={"scoped_store": True}, wire_scope=ids,
                                 case_id=remote["case_id"], script_path=remote["script_path"])
            bound = wire_data["scope"] if wire_data else {**scope, P.SCRIPT_STORE_KEY: identity}
            restored = wire_data["absence"] if wire_data else P.script_admission_receipt("not_accepted", "record_not_found", bound)
            completed = wire_data["terminal"] if wire_data else {**row["payload"], "node_id": "node", "status": "fail",
                "sealed": True, "summary_version": 5, P.SCRIPT_STORE_KEY: identity, "execution_started": "yes"}

            def crash_after_send(original, _params):
                persisted = records.get(original["session_id"])
                assert persisted["context"]["submission_fence"] == {"generation": 1, "outstanding": True}
                assert records.reject_unstarted(original["session_id"], "task_cancelled", status="cancelled")["status"] == "queued"
                records.request_cancel(original["task_id"])
                raise TimeoutError("synthetic accepted but ACK lost")

            def restore_original(original, _params):
                task = run_store.to_task_json(run_store.get(original["task_id"]))
                assert task["waiting_resources"][0]["reason_code"] == "record_history_unconfirmed"
                saved = records.get(original["session_id"])
                assert saved["status"] == "queued" and saved["cancel_requested"]
                return reply(data=completed)

            result = wire(row, ("record.admission_scope", reply(data=bound)),
                          ("record.status", reply(data=restored)), ("script.submit", crash_after_send),
                          ("record.status", reply(data=restored)), ("record.status", restore_original))
            assert result["status"] == "fail"
            print("PASS: same store ID after rollback cannot trigger a second submit after lost ACK")

            row, scope = fixture("known-version", context={"scoped_store": True})
            records.bind_admission_store(row["session_id"], identity)
            assert records.begin_scoped_submission(row["session_id"], identity)
            current = {**row["payload"], "node_id": "node", "status": "running",
                       "summary_version": 4, P.SCRIPT_STORE_KEY: identity}
            records.receive("node", current)
            older = reply(data={**current, "summary_version": 2})

            def recovered_version(original, _params):
                task = run_store.to_task_json(run_store.get(original["task_id"]))
                assert task["waiting_resources"][0]["reason_code"] == "record_store_rollback"
                assert records.get(original["session_id"])["summary_version"] == 4
                return reply(data={**current, "summary_version": 5, "sealed": True, "status": "fail",
                                   "execution_started": "yes"})

            assert wire(row, ("record.status", older), ("record.status", recovered_version))["status"] == "fail"
            print("PASS: authenticated direct status older than the Nexus watermark is not accepted as history")


if __name__ == "__main__":
    main()
