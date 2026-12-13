"""N0 write safety in the existing run record; not the N2 binding contract."""
from __future__ import annotations
from typing import Any

from mino_nexus.casework.run_merge import merge_write_safety as merge  # noqa: F401


class WriteAdmissionError(RuntimeError):
    def __init__(self, reason_code: str, *, blocking_actions=()):
        self.reason_code = reason_code
        self.blocking_actions = [dict(item) for item in blocking_actions]
        messages = {
            "task_not_running": "任务已不在执行中，未派发新的写动作",
            "run_write_stopped": "当前设备存在未结算或已隔离的写动作，未派发新的写动作；保留原动作与资源状态",
            "resource_lease_lost": "当前执行的资源租约已失效，未派发新的写动作",
            "resource_lease_expired": "当前设备的资源租约已过期或隔离，未派发新的写动作",
        }
        super().__init__(messages.get(reason_code, "当前任务不可派发新的写动作；保留原动作与资源状态"))


# `unresolved` / `protected` 已下沉到 records/write_state.py（只读、不发放资源）。
# 这里 re-export，既有 `from ...run_write_safety import protected` 的调用点不变。
from mino_nexus.records.write_state import protected, unresolved  # noqa: E402,F401


def begin(task_id: str, request, *, node_id: str, scout_process_generation: str = "") -> str:
    from mino_nexus.casework import run_store
    from mino_nexus.records.eventlog.writer import SessionPersistenceError
    key = f"{request.run_id}:{request.step_idx}"
    with run_store.locked():
        try:
            doc = run_store.get(task_id)
        except Exception as exc:
            raise SessionPersistenceError("write_intent_read") from exc
        if not doc or not run_store.task_is_live(doc):
            raise WriteAdmissionError("task_not_running")
        from mino_nexus.casework.execution_policy import remaining
        if remaining(doc) == 0:
            raise WriteAdmissionError("batch_deadline_exceeded")
        from mino_nexus.core.database import session_scope
        from mino_nexus.casework.execution_resources import assert_current
        with session_scope() as db:
            try:
                assert_current(task_id, request.sn, db=db)
            except ValueError as exc:
                raise WriteAdmissionError(str(exc)) from exc
        from mino_nexus.records.write_state import blocking_actions, case_attempt_scopes
        from mino_nexus.contract.execution.device import is_web_slot
        from mino_nexus.platform.llm import dispatch_log
        ctx = dispatch_log.ctx()
        case_id = str(ctx.get("case_id") or "")
        attempt_id = ""
        execution_unit_id = ""
        for case in doc.get("cases") or []:
            if case_id and str(case.get("case_id") or "") == case_id:
                attempt_id = str(case.get("attempt_id") or "")
                execution_unit_id = str(case.get("execution_unit_id") or "")
                break
        web = is_web_slot(request.sn, str(getattr(request, "platform", "") or ""))
        blockers = blocking_actions(doc, sn=request.sn, case_id=case_id,
                                    execution_unit_id=execution_unit_id, web=web,
                                    attempt_scopes=case_attempt_scopes(doc))
        if blockers:
            raise WriteAdmissionError("run_write_stopped", blocking_actions=[
                {"action_ref": item.get("action_ref"), "capability_id": item.get("capability_id"), "state": item.get("state")}
                for item in blockers[:16]])
        values = dict(doc.get("write_safety") or {})
        if key in values:
            raise SessionPersistenceError("write_identity_reused")
        values[key] = {"state": "pending", "sn": request.sn, "node_id": node_id,
                       "action_ref": {"run_id": request.run_id, "step_idx": request.step_idx},
                       "capability_id": request.capability_id, "stop_confirmed": False,
                       "scout_process_generation": scout_process_generation,
                       "case_id": case_id, "execution_unit_id": execution_unit_id,
                       "attempt_id": attempt_id}
        doc["write_safety"] = values
        try:
            run_store.put(doc)
        except Exception as exc:
            raise SessionPersistenceError("write_intent") from exc
    return key


def finish(task_id: str, key: str, raw: dict[str, Any], *, passed: bool) -> bool:
    from mino_nexus.casework import run_store
    from mino_nexus.records.eventlog.writer import SessionPersistenceError
    receipt = raw.get("execution")
    value = receipt.get("execution_started") if isinstance(receipt, dict) else raw.get("execution_started")
    boundary = "yes" if value is True or type(value) is str and value == "yes" else "no" if value is False or type(value) is str and value == "no" else "unknown"
    control = raw.get("execution_control") if isinstance(raw.get("execution_control"), dict) else {}
    isolated = bool(control.get("resource_isolated")) or bool(control.get("stop_run")) or boundary == "unknown" or (not passed and boundary != "no")
    with run_store.locked():
        try:
            doc = run_store.get(task_id)
        except Exception as exc:
            raise SessionPersistenceError("write_receipt_read") from exc
        values = dict((doc or {}).get("write_safety") or {})
        if not doc or key not in values:
            raise SessionPersistenceError("write_receipt_missing")
        values[key] = {**values[key], "state": "isolated" if isolated else "settled",
                       "execution_started": boundary, "stop_confirmed": not isolated,
                       "reason_code": str(control.get("reason_code") or ("write_outcome_unknown" if isolated else ""))}
        doc["write_safety"] = values
        try:
            run_store.put(doc)
        except Exception as exc:
            raise SessionPersistenceError("write_receipt") from exc
    return isolated


_CLOCK_SKEW_SEC = 120


def _finished_epoch(doc: dict) -> float:
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(doc.get("finished_at") or "")).timestamp()
    except ValueError:
        return 0.0


def stop_proof_matches(proof: dict, action: dict, *, current_generation: str, doc: dict) -> bool:
    """Check a stop receipt against the original write, not the status of its task."""
    if not action.get("action_ref") or not action.get("sn") or not current_generation:
        return False
    generation = str(action.get("scout_process_generation") or "")
    return (proof.get("contract") == "write_stop.v1" and proof.get("stop_confirmed") is True
            and proof.get("action_ref") == action["action_ref"] and proof.get("sn") == action["sn"]
            and proof.get("scout_process_generation") == current_generation
            and _proof_mode_valid(proof, generation, current_generation, doc))


def _proof_mode_valid(proof: dict, generation: str, current_generation: str, doc: dict) -> bool:
    if proof.get("mode") == "same_process":
        if doc.get("execution_mode") == "v5" and proof.get("lane_terminated") is not True:
            return False
        # A legacy intent without generation counts only if this process still holds the exact action record.
        return generation == current_generation or (not generation and proof.get("action_present") is True)
    if proof.get("mode") != "retired_generation" or generation == current_generation:
        return False
    if not (proof.get("action_present") is False and proof.get("single_instance_lock") is True
            and proof.get("foreign_processes") == 0):
        return False
    if generation:
        return True
    # Without a recorded generation, the current process must have started after the task ended.
    started, finished = proof.get("process_started_at"), _finished_epoch(doc)
    return bool(finished) and type(started) in (int, float) and started > finished + _CLOCK_SKEW_SEC


def _require_fresh_baseline(sn: str, package: str) -> dict:
    """Baseline identity only. The session row is updated by the isolation exit.

    Writing ``device_app_sessions`` here cleared ``lease_run_id`` while pool
    account leases stayed held, so the device looked free and the next claim
    returned ``resource_busy``.
    """
    from mino_nexus.casework.isolation_exit import baseline_mark
    return baseline_mark(sn, package)
