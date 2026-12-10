"""SQLite scheduling claims; no lease release or inferred Scout verdicts."""
from time import time
from uuid import uuid4

from sqlalchemy import func, text

from mino_nexus.core.database import session_scope
from mino_nexus.models.run import AppRegressionRun
from mino_nexus.models.run_reconciliation import RunReconciliation
from mino_nexus.platform.identity import require_user_id

CLAIM_SECONDS = 120.0
MAX_BACKOFF_SEC = 10.0


def _view(row):
    return {column.name: getattr(row, column.name) for column in RunReconciliation.__table__.columns}


def ensure_in_transaction(db, doc, *, wake=False):
    if doc.get("status") not in {"running", "queued"} or not doc.get("owner_user_id"):
        return
    row = db.get(RunReconciliation, doc["run_id"])
    if row is None:
        row = RunReconciliation(task_id=doc["run_id"], owner_user_id=doc["owner_user_id"], state="pending",
            due_at=time(), claim_token="", claim_until=0, revision=0, cursor=0, backoff_sec=1,
            progress_hash="", last_error="", updated_at=time())
        db.add(row)
    elif row.owner_user_id != doc["owner_user_id"]:
        raise PermissionError("reconciliation_owner_mismatch")
    elif wake:
        row.revision += 1
        row.due_at = min(row.due_at, time())
        if row.state != "running":
            row.state = "pending"
        row.updated_at = time()


def schedule(task_id, *, wake=False):
    owner = require_user_id()
    if not wake:
        with session_scope() as db:
            task = db.get(AppRegressionRun, task_id)
            if task is None or task.owner_user_id != owner:
                raise PermissionError("reconciliation_task_not_found")
            if task.status not in {"running", "queued"}:
                return
            existing = db.get(RunReconciliation, task_id)
            if existing is not None:
                if existing.owner_user_id != owner:
                    raise PermissionError("reconciliation_owner_mismatch")
                return
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        task = db.get(AppRegressionRun, task_id)
        if task is None or task.owner_user_id != owner:
            raise PermissionError("reconciliation_task_not_found")
        ensure_in_transaction(db, {**task.payload, "run_id": task_id, "owner_user_id": owner,
                                  "status": task.status}, wake=wake)


def retire_server_claims():
    """Run only at startup under the process-exclusive Nexus data-dir lock."""
    now = time()
    with session_scope() as db:
        # Only coordinator leases are retired; Scout attempt and resource proofs stay intact.
        return db.query(RunReconciliation).filter(
            RunReconciliation.state != "finished", RunReconciliation.claim_token != "",
        ).update({
            RunReconciliation.state: "pending", RunReconciliation.claim_token: "",
            RunReconciliation.claim_until: 0, RunReconciliation.due_at: now,
            RunReconciliation.updated_at: now, RunReconciliation.revision: RunReconciliation.revision + 1,
        }, synchronize_session=False)


def claim(*, task_id="", now=None):
    now = time() if now is None else now
    owner = require_user_id() if task_id else ""
    with session_scope() as db:
        probe = db.query(RunReconciliation.task_id).filter(
            RunReconciliation.state != "finished",
            RunReconciliation.due_at <= now,
            RunReconciliation.claim_until <= now,
        )
        if task_id:
            probe = probe.filter(RunReconciliation.task_id == task_id,
                                 RunReconciliation.owner_user_id == owner)
        if probe.first() is None:
            return None
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        query = db.query(RunReconciliation).outerjoin(AppRegressionRun,
            AppRegressionRun.run_id == RunReconciliation.task_id).filter(RunReconciliation.state != "finished",
            RunReconciliation.due_at <= now, RunReconciliation.claim_until <= now)
        if task_id:
            query = query.filter(RunReconciliation.task_id == task_id,
                                 RunReconciliation.owner_user_id == owner)
        row = query.order_by(func.coalesce(AppRegressionRun.payload["cancel_requested"].as_boolean(), False).desc(),
                             RunReconciliation.due_at, RunReconciliation.task_id).first()
        if row is None:
            return None
        row.state, row.claim_token, row.claim_until = "running", uuid4().hex, now + CLAIM_SECONDS
        from mino_nexus.core.execution_pulse import GROUPS_PER_PULSE
        cursor = row.cursor
        row.cursor += GROUPS_PER_PULSE
        row.updated_at = now
        db.flush()
        return {**_view(row), "cursor": cursor}


def current(work):
    with session_scope() as db:
        row = db.get(RunReconciliation, work["task_id"])
        return bool(row and row.owner_user_id == work["owner_user_id"]
                    and row.claim_token == work["claim_token"] and row.claim_until > time())


def renew(work):
    now = time()
    with session_scope() as db:
        changed = db.query(RunReconciliation).filter_by(task_id=work["task_id"],
            owner_user_id=work["owner_user_id"], claim_token=work["claim_token"]).filter(
                RunReconciliation.claim_until > now).update(
                    {"claim_until": now + CLAIM_SECONDS}, synchronize_session=False)
        return bool(changed)


def finish(work, *, progress_hash="", error=""):
    now = time()
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(RunReconciliation, work["task_id"])
        if (row is None or row.owner_user_id != work["owner_user_id"]
                or row.claim_token != work["claim_token"] or row.claim_until <= now):
            return False
        advanced = row.progress_hash != progress_hash or row.revision != work["revision"]
        row.backoff_sec = 1.0 if advanced else min(MAX_BACKOFF_SEC, row.backoff_sec * 1.5)
        row.progress_hash = progress_hash
        row.last_error = error[:120]
        task = db.get(AppRegressionRun, work["task_id"])
        pending = bool(task and task.owner_user_id == work["owner_user_id"]
                       and task.status in {"running", "queued"})
        row.due_at = now if row.revision != work["revision"] else now + row.backoff_sec
        row.claim_token, row.claim_until = "", 0
        row.state = "pending" if pending else "finished"
        row.updated_at = now
        return True


def get(task_id):
    with session_scope() as db:
        row = db.get(RunReconciliation, task_id)
        return _view(row) if row and row.owner_user_id == require_user_id() else None
