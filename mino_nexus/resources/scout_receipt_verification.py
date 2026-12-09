"""Durable, attempt-scoped verification holds for Scout receipts."""
from __future__ import annotations

import time

from sqlalchemy import text

from mino_nexus.core.database import session_scope
from mino_nexus.models.execution_resource import ExecutionResource
from mino_nexus.models.scout_record import ScoutRecord
from mino_nexus.platform.identity import require_user_id

VERIFY_SECONDS = 60
TIMEOUT = "record_verification_timeout"


def active(context):
    state = (context or {}).get("receipt_verification") or {}
    return state if state.get("state") in {"verifying", "timed_out"} else {}


def fences(db, receipt):
    req = (receipt.context or {}).get("resource_request") or {}
    epochs = req.get("resource_epochs") or {}
    if not req.get("attempt_id") or not epochs:
        return
    for row in db.query(ExecutionResource).filter_by(run_id=receipt.task_id, owner_user_id=receipt.owner_user_id,
                                                     sn=receipt.sn, attempt_id=req["attempt_id"]):
        if row.execution_unit_id == req.get("execution_unit_id") and epochs.get(row.resource_key) == row.epoch:
            yield row


def note(snapshot, *, reason=""):
    """Start on an observed history gap, then escalate by its original deadline."""
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutRecord, snapshot["session_id"])
        if (row is None or row.owner_user_id != require_user_id() or row.node_id != snapshot["node_id"]
                or row.attempt_id != snapshot["attempt_id"] or row.status not in {"queued", "running"}):
            return False
        context = row.context or {}
        fence = context.get("submission_fence") or {}
        if context.get("scoped_store") and (not context.get("record_store_id")
                or not (row.summary_version > 0 or fence.get("outstanding") is True)):
            return False
        # Legacy admissions have no durable never-submitted fence. A missing
        # record cannot authorize replay or imply that cancellation succeeded.
        now = time.time()
        previous = active(context)
        if reason and (row.summary_version != snapshot["summary_version"] or row.updated_at != snapshot["updated_at"]):
            return False  # A later receipt beat the negative lookup to durable storage.
        if not previous and not reason:
            return False
        state = dict(previous or {"state": "verifying", "started_at": now, "deadline_at": now + VERIFY_SECONDS})
        if reason:
            state["reason"] = reason
        if state["state"] == "verifying" and now >= state["deadline_at"]:
            state.update(state="timed_out", timed_out_at=now)
            for resource in fences(db, row):
                if resource.state == "held":
                    resource.state = "isolated"
                    resource.detail = {**(resource.detail or {}), "scout_receipt_hold": row.session_id}
        if state == previous:
            return False
        row.context = {**context, "receipt_verification": state}
        return True


def confirm(db, receipt, summary, *, terminal):
    """Clear only this verification hold; actual unknown writes stay isolated."""
    context = receipt.context or {}
    verification = active(context)
    if not verification:
        return
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.records.write_state import unresolved

    run = db.get(AppRegressionRun, receipt.task_id)
    unsafe = (run is None or bool(unresolved(run.payload, receipt.sn))
              or summary.get("resource_isolated") is True or summary.get("execution_started") == "unknown"
              or summary.get("state") == "interrupted")
    if terminal and summary.get("execution_started") != "no":
        unsafe = (unsafe or summary.get("execution_stopped") is not True
                  or ((receipt.payload or {}).get("platform") == "web" and summary.get("browser_closed") is not True))
    for resource in fences(db, receipt):
        detail = dict(resource.detail or {})
        if detail.get("scout_receipt_hold") != receipt.session_id:
            continue
        detail.pop("scout_receipt_hold")
        resource.detail = detail
        if resource.state == "isolated" and not unsafe:
            resource.state = "held"
    receipt.context = {**context, "receipt_verification": {**verification, "state": "confirmed",
                                  "confirmed_at": time.time(), "quarantine_retained": bool(unsafe and
                                      verification["state"] == "timed_out")}}
