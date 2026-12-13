"""队列状态转换。调用方持有任务锁；返回值仅在事务提交后用于更新缓存。"""
from __future__ import annotations

import copy
from dataclasses import dataclass
import time

from mino_nexus.contract.execution_report import LIVE_TASK_STATUSES
from mino_nexus.platform.identity import require_user_id

CASE_TERMINAL = {
    "pass", "fail", "blocked", "declined", "skipped", "skip", "cancelled",
    "untestable", "unverifiable", "unexecutable",
    "product_fail", "tool_blocked", "env_blocked", "unverified",
}


@dataclass(frozen=True)
class Claim:
    doc: dict
    entry: dict
    changed: bool
    acquired: bool
    timed_out: bool


def _lock_owned_live_row(db, run_id: str):
    from sqlalchemy import text
    from mino_nexus.models.run import AppRegressionRun

    db.execute(text("BEGIN IMMEDIATE"))
    row = db.get(AppRegressionRun, run_id)
    if row is None or row.owner_user_id != require_user_id() or row.status not in LIVE_TASK_STATUSES:
        return None
    return row


def claim_waiting(run_id: str, group: str) -> Claim | None:
    from mino_nexus.core.database import session_scope
    from mino_nexus.resources.device_admission import claim_waiting_group
    from mino_nexus.resources.queue_deadline import expired, mark_expired

    with session_scope() as db:
        row = _lock_owned_live_row(db, run_id)
        if row is None:
            return None
        current = copy.deepcopy(row.payload)
        if current.get("cancel_requested"):
            return None
        current_entry = current["resource_queue"][group]
        timed_out = current_entry["state"] == "expired" or (
            current_entry["state"] == "waiting" and expired(current, current_entry))
        if timed_out:
            mark_expired(current_entry)
        acquired = not timed_out and claim_waiting_group(db, current, group)
        timed_out = current_entry["state"] == "expired"
        if acquired:
            # An implicit batch execution budget must not be used up by time waiting for a device.
            policy = current.get("execution_policy") or {}
            if not policy.get("run_wall_budget_sec") and policy.get("batch_budget_seconds"):
                policy["batch_deadline_at"] = max(float(policy.get("batch_deadline_at") or 0),
                                                 time.time() + policy["batch_budget_seconds"])
            row.status = current["status"]
        changed = current != row.payload
        if changed:
            row.payload = current
    return Claim(current, current_entry, changed, acquired, timed_out)


def resume_account_execution_budget(run_id: str) -> dict | None:
    from mino_nexus.core.database import session_scope
    from mino_nexus.resources.run_budget import remaining

    with session_scope() as db:
        row = _lock_owned_live_row(db, run_id)
        if row is None:
            return None
        doc = copy.deepcopy(row.payload)
        policy = doc.get("execution_policy") or {}
        if policy.get("run_wall_budget_sec") or not policy.get("batch_budget_seconds") or remaining(doc) != 0:
            return None
        policy["batch_deadline_at"] = time.time() + policy["batch_budget_seconds"]
        row.payload = doc
    return doc


def release_finished_resource_group(run_id: str, group: str) -> dict | None:
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.device_reservation import DeviceReservation
    from mino_nexus.models.execution_resource import ExecutionResource
    from mino_nexus.models.resource_ops import DeviceResourceLease
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.records.write_state import unresolved
    from mino_nexus.resources.device_admission import _reservation_in_group, public_waits
    from mino_nexus.resources.scout_record_store import release_evidence_confirmed, view

    with session_scope() as db:
        row = _lock_owned_live_row(db, run_id)
        if row is None:
            return None
        doc = copy.deepcopy(row.payload)
        entry = (doc.get("resource_queue") or {}).get(group)
        if not entry or entry["state"] != "reserved":
            return None
        sns = entry["sns"]
        if any(str(case.get("status") or "pending") not in CASE_TERMINAL
               for case in doc.get("cases") or [] if case.get("sn") in sns):
            return None
        if any(not write.get("sn") or write["sn"] in sns for write in unresolved(doc)):
            return None
        if db.query(ExecutionResource).filter(ExecutionResource.run_id == run_id,
                ExecutionResource.sn.in_(sns), ExecutionResource.state != "released").first():
            return None
        if db.query(DeviceResourceLease).filter(DeviceResourceLease.run_id == run_id,
                DeviceResourceLease.sn.in_(sns)).first():
            return None
        for record in db.query(ScoutRecord).filter(ScoutRecord.task_id == run_id, ScoutRecord.sn.in_(sns)):
            if not release_evidence_confirmed(view(record)):
                return None
        for reservation in db.query(DeviceReservation).filter_by(run_id=run_id):
            if _reservation_in_group(reservation.resource_key, group):
                db.delete(reservation)
        entry["state"] = "released"
        if not any(item["state"] == "reserved" for item in doc["resource_queue"].values()) and public_waits(doc):
            row.status = doc["status"] = "queued"
        row.payload = doc
    return doc
