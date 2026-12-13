"""Owner-scoped dispatch receipts and last acknowledged Scout summaries."""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any
from math import isfinite

from sqlalchemy import and_, or_, text, update

from mino_nexus.core.database import session_scope
from mino_nexus.models.scout_record import ScoutRecord
from mino_nexus.platform.identity import require_user_id

TERMINAL = frozenset({"pass", "fail", "blocked", "declined", "skipped", "cancelled"})
_WEB_STOP_MODES = frozenset({"same_process", "retired_generation", "terminated_attempt"})
_TERMINAL_SCAN_CURSORS: dict[str, tuple[str, str]] = {}
_ACTIVE_HOLDINGS_SQL = """
  (EXISTS (SELECT 1 FROM execution_resources e
            WHERE e.run_id=scout_record_index.task_id AND e.state!='released')
   OR EXISTS (SELECT 1 FROM pool_accounts a
              WHERE json_extract(a.lease,'$.run_id') IN
                    (scout_record_index.task_id,scout_record_index.session_id))
   OR EXISTS (SELECT 1 FROM device_resource_leases l
              WHERE l.run_id IN (scout_record_index.task_id,scout_record_index.session_id))
   OR EXISTS (SELECT 1 FROM device_reservations v
              WHERE v.run_id=scout_record_index.task_id))
"""
_SUMMARY_FIELDS = frozenset({
    "native_result", "execution_kind", "debug_state", "workspace_hash", "debug_origin_matched",
    "session_state", "session_age_ms", "command", "active_command", "otp_wait",
    "task_id", "run_id", "session_id", "attempt_id", "case_id", "owner_user_id", "node_id", "sn", "platform",
    "revision", "script_path", "state", "status", "summary", "reason_code", "failure_stage", "elapsed_ms",
    "execution_started", "started_at", "finished_at", "summary_version", "last_event_seq", "sealed",
    "detail_availability", "assertions", "source_coverage", "source_hash", "contract_hash", "source_text_hash", "case_body_started", "execution_evidence", "resource_isolated", "test_report", "phases",
    "execution_stopped", "browser_closed", "scout_process_generation", "dynamic_account_proof", "record_store_id", "data_outputs", "data_missing", "run_purpose",
})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _view(row: ScoutRecord) -> dict[str, Any]:
    out = {key: getattr(row, key) for key in (
        "session_id", "attempt_id", "task_id", "owner_user_id", "node_id", "case_id", "sn", "status",
        "summary_version", "cancel_requested", "updated_at",
    )}
    out.update(payload=deepcopy(row.payload), context=deepcopy(row.context), summary=deepcopy(row.summary))
    return out


def view(record: ScoutRecord | dict[str, Any]) -> dict[str, Any]:
    """Return an immutable snapshot for ORM rows or already projected records."""
    return _view(record) if isinstance(record, ScoutRecord) else deepcopy(record)


def admission_without_execution(record: dict[str, Any]) -> bool:
    """A sealed admission rejection has no worker or browser lifetime to stop."""
    summary = record.get("summary") or {}
    return (record.get("status") in TERMINAL and summary.get("sealed") is True
            and summary.get("execution_started") == "no"
            and summary.get("failure_stage") == "admission"
            and "started_at" in summary and summary["started_at"] is None
            and summary.get("resource_isolated") is False)


def web_stop_proof_valid(record: dict[str, Any], proof: dict[str, Any] | None) -> bool:
    """Validate a fresh Web stop receipt against this exact durable attempt."""
    if not isinstance(proof, dict) or record.get("status") not in TERMINAL:
        return False
    context = record.get("context") or {}
    if context.get("scoped_store") and (not context.get("record_store_id")
                                       or proof.get("record_store_id") != context["record_store_id"]):
        return False
    summary = record.get("summary") or {}
    payload = record.get("payload") or {}
    stop = proof.get("resource_stop")
    if (record.get("status") != proof.get("status")
            or payload.get("platform") != "web" or proof.get("platform") != "web"
            or summary.get("platform") != "web"
            or summary.get("status") != record.get("status")
            or summary.get("sealed") is not True
            or proof.get("sealed") is not True
            or not isinstance(stop, dict)):
        return False
    for key in ("task_id", "session_id", "attempt_id", "owner_user_id", "node_id", "sn", "case_id"):
        expected = str(record.get(key) or "")
        if not expected or str(proof.get(key) or "") != expected:
            return False
    version = proof.get("summary_version")
    if (type(version) is not int or version < 1
            or version != int(record.get("summary_version") or 0)
            or type(summary.get("summary_version")) is not int
            or summary.get("summary_version") != version):
        return False
    summary_generation = summary.get("scout_process_generation")
    if (not isinstance(summary_generation, str) or not summary_generation.strip()
            or proof.get("scout_process_generation") != summary_generation):
        return False
    generation = stop.get("scout_process_generation")
    started = stop.get("process_started_at")
    mode = stop.get("mode")
    if (stop.get("contract") != "script_resource_stop.v1"
            or stop.get("stop_confirmed") is not True
            or stop.get("worker_active") is not False
            or stop.get("browser_closed") is not True
            or stop.get("reason_code") != "web_lane_stopped"
            or not isinstance(mode, str) or mode not in _WEB_STOP_MODES
            or not isinstance(generation, str) or not generation.strip()
            or not _finite_positive(started)):
        return False
    if mode == "terminated_attempt" and not _process_tree_stop_valid(stop.get("process_tree_stop")):
        return False
    uncertain = (execution_outcome_unknown(record) or resource_isolated(record)
                 or summary.get("execution_stopped") is not True or summary.get("browser_closed") is not True)
    audit = proof.get("retirement_write_audit") or {}
    if not isinstance(audit, dict) or (audit.get("contract") is not None and not isinstance(audit["contract"], str)):
        return False
    reviewed = audit.get("contract") == "retired_write_review.v1"
    if reviewed and (mode not in {"retired_generation", "terminated_attempt"} or audit.get("reviewed_by") != record.get("owner_user_id")
                     or audit.get("historical_outcome_preserved") is not True
                     or type(audit.get("unknown_write_actions")) is not int
                     or audit["unknown_write_actions"] < 0):
        return False
    if uncertain or reviewed:
        lifetime_unknown = (execution_outcome_unknown(record) or summary.get("execution_stopped") is not True
                            or summary.get("browser_closed") is not True)
        if ((lifetime_unknown and mode not in {"retired_generation", "terminated_attempt"})
                or audit.get("contract") not in {"sealed_write_audit.v1", "retired_write_review.v1"}
                or type(audit.get("summary_version")) is not int or audit["summary_version"] != version
                or type(audit.get("last_event_seq")) is not int or audit["last_event_seq"] < 0
                or type(summary.get("last_event_seq")) is not int
                or audit["last_event_seq"] != summary["last_event_seq"]
                or type(audit.get("open_write_actions")) is not int or audit["open_write_actions"] < 0):
            return False
        if reviewed:
            if audit["unknown_write_actions"] < audit["open_write_actions"]:
                return False
        elif audit["open_write_actions"] != 0:
            return False
    if mode == "same_process" and (proof.get("execution_stopped") is not True or proof.get("browser_closed") is not True):
        return False
    if mode in {"same_process", "terminated_attempt"}:
        return generation == summary_generation
    return generation != summary_generation


def _finite_positive(value: Any) -> bool:
    if type(value) not in (int, float) or value <= 0:
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


def _process_tree_stop_valid(tree: Any) -> bool:
    """Validate PID/create-time identities, never infer exit from a PID alone."""
    if (not isinstance(tree, dict) or tree.get("contract") != "worker_process_tree.v1"
            or tree.get("inspection_complete") is not True
            or tree.get("process_tree_stopped") is not True
            or type(tree.get("worker_pid")) is not int or tree["worker_pid"] <= 0
            or "process_group" not in tree):
        return False
    if "windows_job_stopped" in tree and tree["windows_job_stopped"] is not True:
        return False
    group = tree["process_group"]
    if group is not None and (type(group) is not int or group != tree["worker_pid"]):
        return False
    observed = tree.get("observed_at")
    if not _finite_positive(observed):
        return False
    processes = tree.get("processes")
    if not isinstance(processes, list) or not processes:
        return False
    seen = set()
    for process in processes:
        if not isinstance(process, dict):
            return False
        pid, created = process.get("pid"), process.get("created_at")
        if (type(pid) is not int or pid <= 0 or pid in seen
                or not _finite_positive(created)):
            return False
        seen.add(pid)
    return tree["worker_pid"] in seen


def resource_isolated(record: dict[str, Any]) -> bool:
    """Isolation flags a possibly-committed business write, not a live worker."""
    summary = record.get("summary") or {}
    return summary.get("resource_isolated") is True


def execution_outcome_unknown(record: dict[str, Any]) -> bool:
    """Only unknown/interrupted execution blocks stop proof; isolation alone does not."""
    summary = record.get("summary") or {}
    return (summary.get("execution_started") == "unknown"
            or summary.get("state") == "interrupted"
            or summary.get("reason_code") == "write_outcome_unknown")


def stop_evidence_confirmed(record: dict[str, Any]) -> bool:
    """Whether execution and Web browser lifetime are known to have stopped."""
    summary = record.get("summary") or {}
    if record.get("status") not in TERMINAL or summary.get("sealed") is not True:
        return False
    if (record.get("payload") or {}).get("platform") == "web":
        proof = (record.get("context") or {}).get("resource_stop")
        if web_stop_proof_valid(record, proof):
            return True
    if execution_outcome_unknown(record):
        return False
    if summary.get("execution_started") == "no":
        return True
    if summary.get("execution_stopped") is not True:
        return False
    if (record.get("payload") or {}).get("platform") == "web":
        return False
    return True


def manually_closed(record: dict[str, Any]) -> bool:
    return (((record.get("context") or {}).get("manual_receipt_closure") or {}).get("state") == "closed")


def release_evidence_confirmed(record: dict[str, Any]) -> bool:
    """Conservative gate shared by projection, recovery, and run finalization."""
    if manually_closed(record):
        return True  # A separately audited human decision, not a sealed Scout verdict.
    if record.get("status") not in TERMINAL:
        return False
    summary = record.get("summary") or {}
    if summary.get("sealed") is not True:
        return False
    context = record.get("context") or {}
    from mino_nexus.resources.scout_receipt_verification import active
    if active(context):
        return False
    resolution = context.get("resource_resolution") or {}
    if resolution.get("state") == "released":
        return True
    if (context.get("receipt_verification") or {}).get("quarantine_retained") and not stop_evidence_confirmed(record):
        return False
    decision = (context.get("dynamic_account_resolution") or {}).get("state")
    if decision == "isolated" or (dynamic_account_terminal(record) and not decision):
        return False
    # A validated Web stop receipt proves the worker and browser are gone. The
    # business write outcome is a separate, preserved verdict: it may remain
    # unknown/isolated while the account and device are safely released.
    if (record.get("payload") or {}).get("platform") == "web":
        proof = (record.get("context") or {}).get("resource_stop")
        if web_stop_proof_valid(record, proof):
            return True
    if execution_outcome_unknown(record) or resource_isolated(record):
        return False
    if summary.get("execution_started") == "no":
        return True
    if summary.get("execution_stopped") is not True:
        return False
    if summary.get("browser_closed") is False:
        return False
    if ((record.get("payload") or {}).get("platform") == "web"
            and record.get("cancel_requested") is True):
        return stop_evidence_confirmed(record)
    return True


def dynamic_account_terminal(record):
    context = record.get("context") or {}
    return bool(context.get("dynamic_account_requeue") and context.get("dynamic_account_wait")
                and record.get("status") in TERMINAL
                and ((record.get("summary") or {}).get("reason_code") == "nexus_rejected"
                     or execution_outcome_unknown(record) or resource_isolated(record)))


def mark_dynamic_account_wait(session_id, node_id, attempt_id, slot, code, selector=None):
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutRecord, session_id)
        context = (row.context or {}) if row else {}
        if (row is None or row.node_id != node_id or row.owner_user_id != require_user_id()
                or row.status not in {"queued", "running"} or row.cancel_requested
                or not context.get("dynamic_account_requeue")
                or (context.get("resource_request") or {}).get("attempt_id") != attempt_id):
            return False
        row.context = {**context, "dynamic_account_wait": {"slot": slot, "code": code, "selector": deepcopy(selector or {})}}
        return True


def web_stop_recovery_candidate(record: dict[str, Any]) -> bool:
    """Whether a terminal Web record still needs a stop receipt fetched from Scout."""
    summary = record.get("summary") or {}
    if (manually_closed(record) or record.get("status") not in TERMINAL
            or (record.get("payload") or {}).get("platform") != "web"):
        return False
    from mino_nexus.resources.scout_receipt_verification import active
    if active(record.get("context")):
        return False
    if dynamic_account_terminal(record) and (record.get("context", {}).get("dynamic_account_resolution") or {}).get("state") in {None, "isolated"}:
        return False
    unresolved_retirement = ((execution_outcome_unknown(record) or resource_isolated(record))
                             and ((record.get("context") or {}).get("resource_resolution") or {}).get("state") != "released")
    return not stop_evidence_confirmed(record) or unresolved_retirement


def save_resource_stop(session_id: str, proof: dict[str, Any]) -> dict[str, Any]:
    """Persist only a validated, version-matched Web stop receipt."""
    owner = require_user_id()
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutRecord, str(session_id))
        if row is None or row.owner_user_id != owner:
            raise PermissionError("record_not_found")
        current = _view(row)
        if not web_stop_proof_valid(current, proof):
            raise ValueError("stop_evidence_invalid")
        previous = (row.context or {}).get("resource_stop") or {}
        if int(previous.get("summary_version") or 0) > int(proof["summary_version"]):
            raise ValueError("stop_evidence_stale")
        stop = proof.get("resource_stop") or {}
        snapshot = {
            key: deepcopy(proof.get(key)) for key in (
                "task_id", "session_id", "attempt_id", "owner_user_id", "node_id", "sn",
                "case_id", "platform", "status", "summary_version", "sealed",
                "execution_stopped", "browser_closed", "scout_process_generation",
                "resource_isolated", "record_store_id",
            )
        }
        snapshot.update(resource_stop=deepcopy(stop), retirement_write_audit=deepcopy(proof.get("retirement_write_audit")), recorded_at=_now())
        row.context = {**(row.context or {}), "resource_stop": snapshot}
        row.updated_at = _now()
        db.flush()
        return _view(row)


def _schedule_reconciliation(db, task_id, *, wake=False):
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.resources.run_reconciliation import ensure_in_transaction
    task = db.get(AppRegressionRun, task_id)
    if task is not None:
        ensure_in_transaction(db, {**task.payload, "run_id": task_id,
            "owner_user_id": task.owner_user_id, "status": task.status}, wake=wake)


def register(*, node_id: str, payload: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    owner = require_user_id()
    sid = str(payload.get("session_id") or "")
    attempt = str(payload.get("attempt_id") or sid)
    task = str(payload.get("task_id") or payload.get("run_id") or "")
    if not all((sid, attempt, task, node_id)) or payload.get("owner_user_id") != owner:
        raise ValueError("record_identity_invalid")
    frozen = deepcopy(payload)
    frozen.update(attempt_id=attempt, task_id=task)
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        previous = db.get(ScoutRecord, sid)
        if previous:
            if previous.owner_user_id != owner or previous.node_id != node_id or previous.payload != frozen:
                raise ValueError("record_submission_conflict")
            return _view(previous)
        saved = {**deepcopy(context), "registered_at": _now()}
        # Scout execution IDs and Nexus resource-claim IDs have different
        # lifecycles. Seal their association at the original registration.
        saved.pop("revalidation_resource_binding", None)
        resource_request = saved.get("resource_request") or {}
        if resource_request.get("attempt_id"):
            saved["revalidation_resource_binding"] = {
                "task_id": task, "session_id": sid, "attempt_id": attempt,
                "resource_attempt_id": resource_request["attempt_id"],
            }
        if saved.get("scoped_store"):
            saved["submission_fence"] = {"generation": 0, "outstanding": False}
        else:
            saved["legacy_never_submitted"] = True
        row = ScoutRecord(session_id=sid, attempt_id=attempt, task_id=task, owner_user_id=owner,
                          node_id=node_id, case_id=str(payload.get("case_id") or ""), sn=str(payload.get("sn") or ""),
                          status="queued", summary_version=0, cancel_requested=False,
                          payload=frozen, context=saved, summary={}, updated_at=_now())
        db.add(row)
        db.flush()
        _schedule_reconciliation(db, task)
        return _view(row)


def get(session_id: str, owner_user_id: str | None = None) -> dict[str, Any] | None:
    owner = require_user_id(owner_user_id)
    with session_scope() as db:
        row = db.get(ScoutRecord, str(session_id))
        return _view(row) if row and row.owner_user_id == owner else None


def bind_admission_store(session_id: str, store_id: str) -> dict[str, Any]:
    from mino_nexus.core.protocol import SCRIPT_STORE_KEY, valid_record_store_id
    if not valid_record_store_id(store_id):
        raise ValueError("record_store_identity_invalid")
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutRecord, session_id)
        if row is None or row.owner_user_id != require_user_id():
            raise PermissionError("record_not_found")
        context = row.context or {}
        if not context.get("scoped_store") or (context.get(SCRIPT_STORE_KEY) or store_id) != store_id:
            raise ValueError("record_store_changed")
        if not context.get(SCRIPT_STORE_KEY):
            if row.summary_version or row.status in TERMINAL:
                raise ValueError("record_store_binding_late")
            row.context = {**context, SCRIPT_STORE_KEY: store_id}
            db.flush()
        return _view(row)


def begin_scoped_submission(session_id: str, store_id: str) -> int | None:
    """Record the send intent in Nexus before touching a rollback-prone Scout store."""
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutRecord, session_id)
        if row is None or row.owner_user_id != require_user_id():
            raise PermissionError("record_not_found")
        context = row.context or {}
        fence = context.get("submission_fence") or {}
        if (not context.get("scoped_store") or context.get("record_store_id") != store_id
                or row.summary_version or row.status in TERMINAL or row.cancel_requested
                or fence.get("outstanding") is not False or type(fence.get("generation")) is not int):
            return None
        generation = fence["generation"] + 1
        row.context = {**context, "submission_fence": {"generation": generation, "outstanding": True},
                       "last_submission_intent": {"generation": generation, "at": _now(), "record_store_id": store_id}}
        return generation


def begin_legacy_submission(session_id: str) -> int | None:
    """Consume the new admission's local send permission before network I/O."""
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutRecord, session_id)
        if row is None or row.owner_user_id != require_user_id():
            raise PermissionError("record_not_found")
        context = row.context or {}
        if (context.get("scoped_store") or context.get("legacy_never_submitted") is not True
                or row.summary_version or row.status in TERMINAL or row.cancel_requested):
            return None
        generation = int(context.get("legacy_submission_generation") or 0) + 1
        row.context = {**context, "legacy_never_submitted": False, "legacy_submission_generation": generation,
                       "last_submission_intent": {"generation": generation, "at": _now()}}
        return generation


def acknowledge_legacy_deferral(session_id: str, generation: int) -> None:
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutRecord, session_id)
        if row is None or row.owner_user_id != require_user_id():
            raise PermissionError("record_not_found")
        context = row.context or {}
        if (not context.get("scoped_store") and not row.summary_version and row.status not in TERMINAL
                and context.get("legacy_submission_generation") == generation
                and context.get("legacy_never_submitted") is False):
            row.context = {**context, "legacy_never_submitted": True}


def acknowledge_scoped_deferral(session_id: str, generation: int) -> None:
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutRecord, session_id)
        if row is None or row.owner_user_id != require_user_id():
            raise PermissionError("record_not_found")
        context = row.context or {}
        if (not row.summary_version and row.status not in TERMINAL
                and context.get("submission_fence") == {"generation": generation, "outstanding": True}):
            row.context = {**context, "submission_fence": {"generation": generation, "outstanding": False}}


def for_node(session_id: str, node_id: str) -> dict[str, Any] | None:
    """Only for authenticated node callbacks, not an HTTP ownership bypass."""
    if not node_id:
        return None
    with session_scope() as db:
        row = db.get(ScoutRecord, str(session_id))
        return _view(row) if row and row.node_id == node_id else None


def retire_attempt(session_id: str, *, reason_code: str, evidence: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Terminate an attempt whose worker generation is gone.

    Nothing is sealed: no Scout ever reported a final result for this attempt, so
    ``sealed`` stays false and every downstream consumer that demands sealed
    evidence keeps refusing to treat it as a completed case.
    """
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutRecord, str(session_id or ""))
        if row is None:
            return None
        if row.status in TERMINAL:
            return _view(row)
        row.status = "cancelled"
        row.summary = {**(row.summary or {}), **{k: v for k, v in (evidence or {}).items() if v is not None},
                       "status": "cancelled", "state": "cancelled", "sealed": False,
                       "execution_stopped": False, "browser_closed": False,
                       "reason_code": reason_code, "worker_generation_retired": True,
                       "detail_availability": "unavailable"}
        row.summary_version = int(row.summary_version or 0) + 1
        row.cancel_requested = True
        row.updated_at = _now()
        db.flush()
        return _view(row)


def for_task(task_id: str) -> list[dict[str, Any]]:
    owner = require_user_id()
    with session_scope() as db:
        rows = db.query(ScoutRecord).filter_by(task_id=task_id, owner_user_id=owner).all()
        return [_view(row) for row in rows]


def pending_for_node(node_id: str) -> list[dict[str, Any]]:
    """Transport recovery has an authenticated node identity but no request user."""
    with session_scope() as db:
        rows = db.query(ScoutRecord).filter(ScoutRecord.node_id == node_id,
                                          ~ScoutRecord.status.in_(TERMINAL)).limit(200).all()
        return [_view(row) for row in rows]


def receive(node_id: str, incoming: dict[str, Any], *, verified_lookup=False) -> dict[str, Any]:
    from mino_nexus.core.protocol import SCRIPT_STORE_KEY
    from mino_nexus.resources.scout_receipt_verification import active, confirm
    sid = str(incoming.get("session_id") or "")
    version = incoming.get("summary_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError("record_version_invalid")
    status = str(incoming.get("status") or "")
    if status not in TERMINAL | {"queued", "running"}:
        raise ValueError("record_status_invalid")
    if status in TERMINAL and incoming.get("sealed") is not True:
        raise ValueError("record_terminal_unsealed")
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutRecord, sid)
        if row is None or row.node_id != node_id:
            raise PermissionError("record_not_found")
        context = row.context or {}
        if context.get("scoped_store") and (not context.get(SCRIPT_STORE_KEY)
                                          or incoming.get(SCRIPT_STORE_KEY) != context[SCRIPT_STORE_KEY]):
            raise ValueError("record_store_changed")
        for key in ("task_id", "attempt_id", "case_id", "owner_user_id", "sn"):
            if str(incoming.get(key) or "") != str(getattr(row, key)):
                raise PermissionError("record_owner_mismatch")
        if str(incoming.get("run_id") or "") != str(row.payload.get("run_id") or ""):
            raise ValueError("record_run_mismatch")
        for key in ("platform", "script_path"):
            if str(incoming.get(key) or "") != str(row.payload.get(key) or ""):
                raise PermissionError("record_owner_mismatch")
        if str(incoming.get("node_id") or "") != node_id:
            raise PermissionError("record_owner_mismatch")
        manual = context.get("manual_receipt_closure") or {}
        if manual.get("state") == "closed":
            if status not in TERMINAL:
                raise ValueError("record_manually_closed")
            # Acknowledge authenticated late terminal outbox messages without replacing
            # either the last accepted Scout summary or the manual decision.
            if version > manual.get("late_terminal_version", 0):
                row.context = {**context, "manual_receipt_closure": {**manual, "late_terminal_version": version}}
            return {**_view(row), "ignored_summary_version": version}
        if version < row.summary_version or (version == row.summary_version and row.summary.get("sealed") is True):
            return _view(row)
        if row.status in TERMINAL and row.summary.get("sealed") is True and status != row.status:
            raise ValueError("record_terminal_conflict")
        if row.status in TERMINAL and row.summary.get("sealed") is True and any(key in row.summary and row.summary[key] != incoming.get(key)
                                         for key in ("state", "reason_code", "execution_started", "resource_isolated",
                                                     "execution_stopped", "browser_closed", "scout_process_generation", "dynamic_account_proof")):
            raise ValueError("record_terminal_conflict")
        summary = {key: deepcopy(value) for key, value in incoming.items() if key in _SUMMARY_FIELDS}
        from mino_nexus.core.protocol import validate_data_summary
        summary.update(validate_data_summary(summary))
        if row.status in TERMINAL and row.summary.get("sealed") is True and any(row.summary.get(key, default) != summary[key] for key, default in (("data_outputs", {}), ("data_missing", []))):
            raise ValueError("record_terminal_conflict")
        if row.payload.get("execution_kind") == "native":
            if status == "pass" or summary.get("test_report") or summary.get("revision") != row.payload["revision"]:
                raise ValueError("native_record_mismatch")
            result = summary.get("native_result")
            if result and (not isinstance(result, dict) or result.get("status") not in
                           {"passed", "failed", "skipped", "timedOut", "interrupted"}
                           or not isinstance(result.get("source"), dict)
                           or not all(isinstance(result.get(k), list) for k in ("steps", "artifacts", "errors", "runner_errors"))
                           or result["source"].get("sha256") != row.payload["inputs"]["source_sha256"]):
                raise ValueError("native_result_invalid")
        elif "native_result" in summary:
            raise ValueError("native_result_unexpected")
        if "test_report" in summary:
            from mino_nexus.contract.business_report import normalize_test_report
            summary["test_report"] = normalize_test_report(summary["test_report"])
        for key in ("summary", "reason_code", "failure_stage"):
            summary[key] = str(summary.get(key) or "")[:1000 if key == "summary" else 120]
        for key in ("started_at", "finished_at"):
            value = summary.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                try:
                    summary[key] = datetime.fromtimestamp(value / 1000 if value > 1e12 else value, timezone.utc).isoformat() if value else ""
                except (ValueError, OverflowError, OSError):
                    raise ValueError("record_timestamp_invalid") from None
        if isinstance(summary.get("assertions"), dict):
            raw_counts = summary["assertions"]
            aliases = {"total": "assertions", "pass": "passed", "fail": "failed", "unknown": "inconclusive"}
            summary["assertions"] = {key: raw_counts.get(key, raw_counts.get(alias)) for key, alias in aliases.items()}
        from mino_nexus.contract.business_report import validate_report_summary
        validate_report_summary(summary, row.payload)
        if row.status in TERMINAL and row.summary.get("sealed") is True and any(row.summary.get(key) != summary.get(key) for key in ("native_result", "execution_evidence", "contract_hash", "source_text_hash", "test_report", "assertions", "source_coverage", "source_hash", "revision", "started_at", "finished_at", "elapsed_ms", "last_event_seq", "run_purpose")):
            raise ValueError("record_terminal_conflict")
        verification = active(context)
        if verification and version == row.summary_version:
            if not verified_lookup:
                return _view(row)  # A same-watermark outbox replay does not prove the store is back.
            if row.status != status or any(row.summary.get(k) != summary.get(k) for k in
                    ("state", "sealed", "last_event_seq", "execution_started", "reason_code", "execution_stopped",
                     "browser_closed", "resource_isolated", "scout_process_generation", "dynamic_account_proof")):
                raise ValueError("record_verification_watermark_conflict")
        # No arbitrary nested logs or screenshots may be hidden in a summary.
        import json
        if len(json.dumps(summary, ensure_ascii=False).encode()) > 131072:
            raise ValueError("record_summary_too_large")
        if context.get("scoped_store") and not context.get("execution_deadline_at"):
            received_at = datetime.now(timezone.utc).timestamp()
            try:
                created_at = datetime.fromisoformat(incoming.get("created_at") or "")
                accepted_at = min(received_at, created_at.timestamp()) if created_at.tzinfo else received_at
            except (ValueError, TypeError, OverflowError, OSError):
                accepted_at = received_at
            deadline = accepted_at + float(row.payload["execution_timeout_sec"])
            hard = context.get("hard_batch_deadline_at") or 0
            row.context = {**context, "execution_deadline_at": min(deadline, hard) if hard else deadline}
            db.flush()
        if verification:
            confirm(db, row, summary, terminal=status in TERMINAL)
            db.flush()
        advanced = version > row.summary_version
        if ((row.context or {}).get("receipt_observation") or {}).get("summary_version") != version:
            row.context = {**(row.context or {}), "receipt_observation": {
                "source": "authenticated_scout", "summary_version": version, "observed_at": _now(),
                "execution_started": summary.get("execution_started"),
                "execution_stopped": summary.get("execution_stopped"), "sealed": summary.get("sealed")}}
            db.flush()
        db.execute(update(ScoutRecord).where(ScoutRecord.session_id == sid, ScoutRecord.summary_version <= version)
                   .values(status=status, summary_version=version, summary=summary, updated_at=_now()))
        db.flush()
        db.expire(row)
        _schedule_reconciliation(db, row.task_id, wake=advanced)
        saved = _view(row)
    if status in TERMINAL and saved["payload"].get("execution_kind") == "debug":
        from mino_nexus.core.wait_signals import signals
        signals.publish(("debug", saved["owner_user_id"], sid))
    return saved


def request_cancel_in_transaction(db, task_id: str, owner: str):
    rows = db.query(ScoutRecord).filter_by(task_id=task_id, owner_user_id=owner).all()
    for row in rows:
        if not row.cancel_requested and (row.status not in TERMINAL
                or ((row.payload or {}).get("execution_kind") == "debug"
                    and (row.payload or {}).get("platform") == "web" and not stop_evidence_confirmed(_view(row)))):
            row.cancel_requested = True
            row.updated_at = _now()
    return rows


def request_cancel(task_id: str) -> list[dict[str, Any]]:
    owner = require_user_id()
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        rows = request_cancel_in_transaction(db, task_id, owner)
        db.flush()
        _schedule_reconciliation(db, task_id, wake=True)
        return [_view(row) for row in rows]


def reject_unstarted(session_id: str, reason_code: str, *, status: str = "blocked",
                     admission_receipt: dict[str, Any] | None = None) -> dict[str, Any]:
    """Persist an explicit admission rejection, never a transport timeout."""
    owner = require_user_id()
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutRecord, session_id)
        if row is None or row.owner_user_id != owner:
            raise PermissionError("record_not_found")
        if row.summary_version or row.status in TERMINAL:
            return _view(row)
        if (row.context or {}).get("scoped_store") and (
                ((row.context or {}).get("submission_fence") or {}).get("outstanding") is not False):
            return _view(row)
        row.context = {**(row.context or {}), "admission_resolution": {
            "source": "scout_admission_fence" if admission_receipt else "nexus_admission",
            "reason_code": reason_code, "at": _now(),
            "receipt": {key: deepcopy(admission_receipt[key]) for key in (
                "decision", "reason_code", "task_id", "session_id", "attempt_id", "owner_user_id", "record_store_id")
                if key in admission_receipt} if admission_receipt else None}}
        row.status = status
        row.summary = {key: row.payload.get(key, "") for key in (
            "task_id", "run_id", "session_id", "attempt_id", "owner_user_id", "case_id", "sn")}
        row.summary.update(node_id=row.node_id, status=status, state="completed", sealed=True,
                           execution_started="no", started_at=None, summary=reason_code, reason_code=reason_code,
                           detail_availability="missing", failure_stage="admission", resource_isolated=False)
        row.updated_at = _now()
        db.flush()
        return _view(row)


def resumable_task_ids() -> list[str]:
    """Startup recovery only; each caller must bind the persisted task owner."""
    with session_scope() as db:
        from mino_nexus.models.run import AppRegressionRun
        rows = db.query(ScoutRecord.task_id).join(AppRegressionRun, AppRegressionRun.run_id == ScoutRecord.task_id).filter(
            AppRegressionRun.status.in_({"running", "queued"})).distinct().all()
        return [row[0] for row in rows]


def settle_resources(record: dict[str, Any]) -> bool:
    """A sealed worker result can release its exact resource epoch after server downtime."""
    if record["status"] not in TERMINAL or not record["summary"].get("sealed"):
        return False
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.records.write_state import unresolved
    from mino_nexus.resources import resource_settlement as settlement
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        latest = db.get(ScoutRecord, record["session_id"])
        if latest is None or any(getattr(latest, key) != record.get(key) for key in (
                "task_id", "owner_user_id", "attempt_id", "node_id", "sn", "summary_version")):
            return False
        current = _view(latest)
        if not release_evidence_confirmed(current):
            return False
        if (latest.context or {}).get("resource_resolution", {}).get("state") == "released":
            return False
        run = db.get(AppRegressionRun, latest.task_id)
        if run is None or run.owner_user_id != latest.owner_user_id:
            return False
        if not current["context"].get("resource_request"):
            return False  # Legacy task-level settlement owns unfenced auxiliary leases.
        try:
            rows = settlement.record_scope(db, latest)
        except ValueError:
            return False
        if unresolved(run.payload or {}, current["sn"]):
            for resource in rows:
                if resource.state != "released":
                    resource.state = "isolated"
            return False
        scope = settlement.capture(db, run=run, resources=rows,
            aliases={latest.task_id, latest.session_id, latest.attempt_id}, indexed=[latest],
            sns={latest.sn}, auxiliary=False, whole_task=False)
        resolution = settlement.commit(db, scope, actor=latest.owner_user_id,
            verification_kind="verified_attempt_stop", request_id="attempt:" + latest.session_id,
            evidence={"session_id": latest.session_id, "attempt_id": latest.attempt_id,
                      "node_id": latest.node_id, "summary_version": latest.summary_version})
        latest.context = {**latest.context, "resource_resolution": resolution}
        return bool(resolution["account_leases_released"])


def _terminal_scan_page(
    scan_key: str,
    limit: int,
    predicate: Callable[[dict[str, Any]], bool],
    *, projection_tasks: bool = False,
) -> list[dict[str, Any]]:
    """Scan bounded pages with a keyset cursor so old invalid rows cannot starve later work."""
    page_size = max(1, limit) * 8
    cursor = _TERMINAL_SCAN_CURSORS.get(scan_key)

    def query_page(db):
        query = db.query(ScoutRecord).filter(ScoutRecord.status.in_(TERMINAL))
        if projection_tasks:
            from mino_nexus.models.run import AppRegressionRun
            query = query.join(AppRegressionRun, AppRegressionRun.run_id == ScoutRecord.task_id).filter(
                or_(AppRegressionRun.status.in_({"running", "queued"}), text("""
                    EXISTS (SELECT 1 FROM json_each(app_regression_runs.payload, '$.cases') c
                      WHERE json_extract(c.value, '$.session_id') = scout_record_index.session_id
                        AND json_extract(c.value, '$.attempt_id') = scout_record_index.attempt_id
                        AND (COALESCE(json_extract(c.value, '$.summary_version'), 0) < scout_record_index.summary_version
                          OR COALESCE(json_extract(c.value, '$.status_sync_at'), '') != scout_record_index.updated_at))
                """)))
        else:
            query = query.filter(text(_ACTIVE_HOLDINGS_SQL))
        if cursor:
            updated_at, session_id = cursor
            query = query.filter(or_(
                ScoutRecord.updated_at > updated_at,
                and_(ScoutRecord.updated_at == updated_at, ScoutRecord.session_id > session_id),
            ))
        return (query.order_by(ScoutRecord.updated_at, ScoutRecord.session_id)
                .distinct().limit(page_size).all())

    with session_scope() as db:
        rows = query_page(db)
        if not rows and cursor:
            _TERMINAL_SCAN_CURSORS.pop(scan_key, None)
            cursor = None
            rows = query_page(db)
        page = [_view(row) for row in rows]

    if not page:
        return []
    candidates = [row for row in page if predicate(row)]
    selected = candidates[:max(1, limit)]
    marker = selected[-1] if selected else page[-1]
    _TERMINAL_SCAN_CURSORS[scan_key] = (str(marker["updated_at"]), str(marker["session_id"]))
    return selected


def terminal_records_for_projection(limit: int = 32) -> list[dict[str, Any]]:
    """Repair live or stale closed task projections independently of resource holdings."""
    return _terminal_scan_page("projection", limit, lambda row: not manually_closed(row), projection_tasks=True)


def terminal_records_for_settlement(limit: int = 32) -> list[dict[str, Any]]:
    """Bounded recovery of committed terminal results whose release was interrupted."""
    return _terminal_scan_page("settlement", limit, release_evidence_confirmed)


def terminal_records_for_recovery(limit: int = 32) -> list[dict[str, Any]]:
    """Bounded scan for canceled Web attempts that need a fresh stop receipt."""
    return _terminal_scan_page("recovery", limit, web_stop_recovery_candidate)


def persist_resource_request(row: ScoutRecord, request: dict[str, Any], slot="", selector=None) -> None:
    """Stage the epochs and any learned slot predicate in the allocator's transaction."""
    context = {**row.context, "resource_request": deepcopy(request)}
    if slot and selector and context.get("dynamic_account_requeue"):
        context["runtime_account_selectors"] = {**(context.get("runtime_account_selectors") or {}),
                                                slot: deepcopy(selector)}
    row.context = context


def sealed_task_ids_for_node(node_id: str, *, after: str = '', limit: int = 100) -> list[str]:
    """Page only the authenticated owner's sealed source indexes for one Scout."""
    owner = require_user_id()
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('report_recovery_page_invalid')
    with session_scope() as db:
        rows = (db.query(ScoutRecord.task_id).filter(ScoutRecord.node_id == node_id,
            ScoutRecord.owner_user_id == owner, ScoutRecord.status.in_(TERMINAL), ScoutRecord.task_id > after)
            .distinct().order_by(ScoutRecord.task_id).limit(limit).all())
        return [row[0] for row in rows]


def execution_trace(record: dict[str, Any]) -> dict[str, Any]:
    """Expose confirmed lifecycle facts independently of projected case status."""
    context, summary = record.get("context") or {}, record.get("summary") or {}
    fence = context.get("submission_fence") or {}
    never_sent = (fence.get("outstanding") is False if context.get("scoped_store")
                  else context.get("legacy_never_submitted") is True)
    intent, observation = context.get("last_submission_intent") or {}, context.get("receipt_observation") or {}
    resolved = bool(context.get("admission_resolution"))
    accepted = observation.get("source") == "authenticated_scout"
    terminal = record.get("status") in TERMINAL and summary.get("sealed") is True
    started = summary.get("execution_started")
    return {
        "registration": {"state": "persisted", "at": context.get("registered_at")},
        "submission": {"state": ("deferred_not_accepted" if intent else "not_submitted") if never_sent
                                else "send_intent_persisted" if intent else "unknown",
                       "generation": intent.get("generation"), "at": intent.get("at")},
        "acceptance": {"state": "record_confirmed" if accepted else "admission_rejected" if resolved else "unknown",
                       "source": observation.get("source") if accepted else
                                 context["admission_resolution"].get("source") if resolved else None},
        "execution": {"state": "started" if started == "yes" else "not_started" if started == "no" and terminal else "unknown",
                      "started_at": summary.get("started_at")},
        "stop": {"state": "confirmed" if stop_evidence_confirmed(record) or manually_closed(record) else "unconfirmed"},
        "result": {"state": "sealed_receipt" if terminal and accepted else "local_admission_resolution" if resolved else
                   "legacy_sealed_receipt" if terminal else "unconfirmed", "summary_version": record.get("summary_version")},
        "verification": deepcopy(context.get("receipt_verification") or {}),
        "resource_reusability": "requires_separate_epoch_and_lease_settlement",
    }


def orphaned_receipts(*, after: str = '', limit: int = 4) -> list[dict[str, Any]]:
    """Find open receipts hidden by cancellation or a terminal case projection."""
    from mino_nexus.models.run import AppRegressionRun
    with session_scope() as db:
        rows = (db.query(ScoutRecord).join(AppRegressionRun, AppRegressionRun.run_id == ScoutRecord.task_id)
                .filter(ScoutRecord.status.in_(['queued', 'running']),
                        AppRegressionRun.status.in_(['queued', 'running']),
                        ScoutRecord.owner_user_id == AppRegressionRun.owner_user_id,
                        ScoutRecord.session_id > after,
                        text("""(json_extract(app_regression_runs.payload, '$.cancel_requested') = 1
                          OR EXISTS (SELECT 1 FROM json_each(app_regression_runs.payload, '$.cases') c
                             WHERE (json_extract(c.value, '$.report_run_id') = scout_record_index.session_id
                                OR json_extract(c.value, '$.session_id') = scout_record_index.session_id)
                               AND json_extract(c.value, '$.status') NOT IN ('pending','queued','running')))"""))
                .order_by(ScoutRecord.session_id).limit(limit).all())
        return [_view(row) for row in rows]
