"""SQLite claims and fenced progress for owner-bound Allure publication."""
from __future__ import annotations

from time import time
from uuid import uuid4

from sqlalchemy import exists, or_, text

from mino_nexus.core.database import session_scope
from mino_nexus.models.allure_report_work import AllureReportWork as Work
from mino_nexus.models.run import AppRegressionRun as Run
from mino_nexus.models.scout_record import ScoutRecord
from mino_nexus.platform.identity import require_user_id

CLAIM_SEC = 430.0
LIVE = ("running", "queued")


class ReportClaimRetired(RuntimeError):
    pass


def _snapshot(row):
    return {column.name: getattr(row, column.name) for column in Work.__table__.columns}


def ensure_in_transaction(db, doc):
    if doc.get("status") in LIVE or doc.get("execution_kind") == "debug" or not doc.get("owner_user_id"):
        return None
    row = db.get(Work, doc["run_id"])
    if row is None:
        row = Work(task_id=doc["run_id"], owner_user_id=doc["owner_user_id"], due_at=time())
        db.add(row)
    elif row.owner_user_id != doc["owner_user_id"]:
        raise PermissionError("report_owner_mismatch")
    return row


def enqueue(task_id, *, refresh=False):
    owner = require_user_id()
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        run = db.get(Run, task_id)
        if run is None or run.owner_user_id != owner:
            raise KeyError(task_id)
        if run.status in LIVE or run.payload.get("execution_kind") == "debug":
            raise ValueError("report_task_not_finished")
        index = run.payload.get("allure_report") or {}
        if index.get("sealed") and not index.get("missing_units") and not index.get("unavailable_attempts"):
            return index
        # Validate the existence of the original owned source before creating explicit work.
        if not db.query(ScoutRecord.session_id).filter_by(task_id=task_id, owner_user_id=owner).first():
            raise ValueError("report_scout_record_required")
        row = ensure_in_transaction(db, {**run.payload, "run_id": run.run_id, "status": run.status, "owner_user_id": owner})
        if refresh and row.state in {"retry", "partial", "failed"}:
            row.state = "pending"
            row.due_at = min(time(), row.due_at)
        return index if index.get("sealed") and not refresh else None


def backfill(limit=8):
    """Find old terminal tasks with a sealed source but no durable work row."""
    with session_scope() as db:
        existing = (db.query(Run.run_id).outerjoin(Work, Run.run_id == Work.task_id)
            .filter(or_(Work.task_id.is_(None), (Work.state == "failed") & (Work.reason_code == "report_scout_record_required")),
                    Run.status.notin_(LIVE),
                    or_(Run.payload["execution_kind"].as_string().is_(None),
                        Run.payload["execution_kind"].as_string() != "debug"),
                    exists().where(ScoutRecord.task_id == Run.run_id, ScoutRecord.owner_user_id == Run.owner_user_id,
                                   ScoutRecord.summary["sealed"].as_boolean().is_(True)),
                    or_(Run.payload["allure_report"]["sealed"].as_boolean().is_not(True),
                        text("coalesce(json_array_length(app_regression_runs.payload,'$.allure_report.missing_units'),0)>0"),
                        text("coalesce(json_array_length(app_regression_runs.payload,'$.allure_report.unavailable_attempts'),0)>0")))
            .order_by(Run.started_at, Run.run_id).limit(limit).all())
    if not existing:
        return 0
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        for rid, in existing:
            run = db.get(Run, rid)
            if run is not None and run.status not in LIVE:
                row = ensure_in_transaction(db, {**run.payload, "run_id": run.run_id, "status": run.status,
                                                 "owner_user_id": run.owner_user_id})
                if row is not None and row.state == "failed" and row.reason_code == "report_scout_record_required":
                    row.state, row.due_at, row.reason_code = "pending", time(), ""
    return len(existing)


def claim():
    now = time()
    with session_scope() as db:
        # Avoid a write transaction while the queue is idle.
        if not db.query(Work.task_id).filter(Work.state.in_(("pending", "retry", "partial", "running")),
                                             Work.due_at <= now, Work.lease_until <= now).first():
            return None
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = (db.query(Work).filter(Work.state.in_(("pending", "retry", "partial", "running")),
                                     Work.due_at <= now, Work.lease_until <= now)
               .order_by(Work.due_at, Work.task_id).first())
        if row is None:
            return None
        run = db.get(Run, row.task_id)
        if run is None or run.owner_user_id != row.owner_user_id or run.status in LIVE:
            row.state, row.reason_code = "failed", "report_task_not_finished"
            return None
        if not row.plan or run.payload.get("allure_generation") != row.generation:
            row.generation = int(run.payload.get("allure_generation", 0)) + 1
            run.payload = {**run.payload, "allure_generation": row.generation}
            row.plan = {}
        row.state, row.lease_token, row.lease_until = "running", uuid4().hex, now + CLAIM_SEC
        row.attempts += 1
        return _snapshot(row)


def retire_claims():
    """Caller owns the process-exclusive Nexus data-directory lock."""
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        return db.query(Work).filter(Work.state == "running").update({Work.state: "retry", Work.due_at: time(),
                Work.lease_token: "", Work.lease_until: 0}, synchronize_session=False)


def _current(db, work):
    row, run = db.get(Work, work["task_id"]), db.get(Run, work["task_id"])
    if (row is None or run is None or run.status in LIVE or row.owner_user_id != work["owner_user_id"]
            or run.owner_user_id != row.owner_user_id or row.state != "running" or row.lease_until <= time()
            or row.lease_token != work["lease_token"] or row.generation != work["generation"]
            or run.payload.get("allure_generation") != row.generation):
        raise ReportClaimRetired("report_generation_superseded")
    return row


def require_current(work):
    require_user_id(work["owner_user_id"])
    with session_scope() as db:
        _current(db, work)


def save_plan(work, plan):
    require_user_id(work["owner_user_id"])
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = _current(db, work)
        if row.plan:
            raise ReportClaimRetired("report_generation_superseded")
        row.plan = plan
    work["plan"] = plan


def verified_source(work, source_id):
    require_user_id(work["owner_user_id"])
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = _current(db, work)
        done = list(dict.fromkeys([*row.plan.get("verified", []), source_id]))
        row.plan = {**row.plan, "verified": done}
    work["plan"] = {**work["plan"], "verified": done}


def settle_in_transaction(db, work, index):
    row = _current(db, work)
    incomplete = index.get("missing_units") or index.get("unavailable_attempts")
    row.state = "partial" if incomplete else "done"
    row.due_at = time() + 12 if incomplete else 0
    row.lease_until, row.lease_token, row.reason_code = 0, "", ""
    row.plan = {}


def fail(work, reason, *, permanent=False):
    require_user_id(work["owner_user_id"])
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        try:
            row = _current(db, work)
        except ReportClaimRetired:
            return
        row.state, row.reason_code = "failed" if permanent else "retry", str(reason)[:120]
        row.due_at = 0 if permanent else time() + min(120, 2 ** min(row.attempts, 7))
        row.lease_until, row.lease_token = 0, ""
        if permanent:
            row.plan = {}


def status(task_id, owner):
    require_user_id(owner)
    with session_scope() as db:
        run, row = db.get(Run, task_id), db.get(Work, task_id)
        if run is None or run.owner_user_id != owner:
            raise KeyError(task_id)
        return (run.payload.get("allure_report") or {},
                (row.state, row.reason_code) if row is not None and row.owner_user_id == owner else ("pending", ""))
