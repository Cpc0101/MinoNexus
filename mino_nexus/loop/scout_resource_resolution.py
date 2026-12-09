"""Explicit Web lane retirement; original Scout verdicts remain immutable."""
from __future__ import annotations

from copy import deepcopy
import time
from datetime import datetime, timezone

from mino_nexus.core.log import SLog
from mino_nexus.platform.identity import require_user_id
from mino_nexus.resources import scout_record_store as records
from mino_nexus.casework import run_store


_RECOVERY_RETRY_AFTER_SEC = 30.0
_RECOVERY_RETRY_AT: dict[str, float] = {}


def _recovery_due(row: dict, now: float) -> bool:
    key = f"{row['session_id']}:{row.get('summary_version') or 0}"
    previous = _RECOVERY_RETRY_AT.get(key, 0.0)
    if previous and now < previous:
        return False
    _RECOVERY_RETRY_AT[key] = now + _RECOVERY_RETRY_AFTER_SEC
    if len(_RECOVERY_RETRY_AT) > 512:
        cutoff = now - 300.0
        for stale in [item for item, retry_at in _RECOVERY_RETRY_AT.items()
                      if retry_at - _RECOVERY_RETRY_AFTER_SEC < cutoff]:
            _RECOVERY_RETRY_AT.pop(stale, None)
    return True


def reconcile_task_resources(task_id: str, *, review_unknown: bool = False) -> dict:
    actor = require_user_id()
    doc = run_store.get(task_id)
    if not doc or doc.get("owner_user_id") != actor:
        raise ValueError("task_not_found")
    if run_store.task_is_live(doc) or not doc.get("finished_at"):
        raise ValueError("task_still_running")
    if doc.get("resource_resolution"):
        return run_store.to_task_json(doc)
    rows = records.for_task(task_id)
    if not rows:
        raise ValueError("record_not_found")
    if any(row["payload"].get("platform") != "web" for row in rows):
        raise ValueError("resource_baseline_required")
    from mino_nexus.loop.scout_stop_evidence import fetch_stop_evidence
    proofs = []
    refreshed = []
    for row in rows:
        if records.admission_without_execution(row):
            refreshed.append(row)
            continue
        row, proof = fetch_stop_evidence(row, review_unknown=review_unknown)
        refreshed.append(row)
        if row["status"] not in records.TERMINAL or row["summary"].get("sealed") is not True:
            raise ValueError("stop_evidence_required")
        stop = proof.get("resource_stop") or {}
        if not records.web_stop_proof_valid(row, proof):
            raise ValueError("stop_evidence_required")
        refreshed[-1] = records.save_resource_stop(row["session_id"], proof)
        proofs.append({"attempt_id": row["attempt_id"], "summary_version": row["summary_version"], "resource_stop": stop,
                       "retirement_write_audit": proof.get("retirement_write_audit")})
    if not proofs:
        raise ValueError("stop_evidence_required")
    return _commit(task_id, actor, refreshed, proofs, review_unknown=review_unknown)


def _commit(task_id: str, actor: str, rows: list[dict], proofs: list[dict], *, review_unknown: bool = False) -> dict:
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.models.execution_resource import ExecutionResource
    from mino_nexus.records.write_state import unresolved

    with run_store._LOCK:
        with session_scope() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            run = db.get(AppRegressionRun, task_id)
            if run is None or run.owner_user_id != actor:
                raise ValueError("task_not_found")
            doc = deepcopy(run.payload or {})
            if doc.get("resource_resolution"):
                return run_store.to_task_json(doc)
            if run_store.task_is_live(doc) or not run.finished_at:
                raise ValueError("task_still_running")
            indexed = db.query(ScoutRecord).filter_by(task_id=task_id, owner_user_id=actor).all()
            # Legacy Scout records can carry an empty attempt_id (SQLite permits
            # multiple NULLs in a unique column). session_id is the primary key and
            # is the stable identity for comparing the refreshed snapshots.
            snapshots = {row["session_id"]: row for row in rows}
            if len(indexed) != len(snapshots):
                raise ValueError("resource_resolution_conflict")
            for record in indexed:
                old = snapshots.get(record.session_id)
                if (old is None or record.summary_version != old["summary_version"]
                        or record.status not in records.TERMINAL or record.summary.get("sealed") is not True
                        or record.node_id != old["node_id"] or record.context != old["context"]):
                    raise ValueError("resource_resolution_conflict")
            for record in indexed:
                snapshot = records.view(record)
                if not records.admission_without_execution(snapshot) and not records.web_stop_proof_valid(snapshot, snapshot["context"].get("resource_stop")):
                    raise ValueError("stop_evidence_required")
            by_attempt = {row["attempt_id"]: row for row in rows if row.get("attempt_id")}
            sns = {row["sn"] for row in rows if row.get("sn")}
            if any(not _action_matches(action, by_attempt, sns) for action in unresolved(doc)):
                raise ValueError("resource_baseline_required")
            holdings = db.query(ExecutionResource).filter_by(run_id=task_id, owner_user_id=actor).all()
            never_dispatched = []
            for resource in holdings:
                if resource.state == "released":
                    continue
                if not _owns_epoch(resource, indexed):
                    if not _never_dispatched(resource, indexed, doc):
                        raise ValueError("resource_resolution_conflict")
                    never_dispatched.append(_never_dispatched_proof(resource))
            resolution = {"state": "released", "verification_kind": "retired_web_lane_review" if review_unknown else "web_lane_stop", "actor": actor,
                          "historical_outcome_preserved": True, "automatic_replay_allowed": False,
                          "resolved_at": datetime.now(timezone.utc).isoformat(),
                          "business_result_unchanged": True, "proofs": deepcopy(proofs),
                          "never_dispatched_resources": never_dispatched}
            for record in indexed:
                record.context = {**record.context, "resource_resolution": resolution}
            for resource in holdings:
                if resource.state != "released":
                    resource.epoch += 1
                    resource.state, resource.expires_at = "released", 0
            accounts = _release_auxiliary(db, task_id, doc, indexed)
            resolution.update(device_resources_released=[r.resource_key for r in holdings], account_leases_released=accounts)
            doc["isolation_exit"] = {"committed": True, "verification_kind": resolution["verification_kind"],
                                     "business_result_unchanged": True, "resource_reset_verified": False,
                                     "device_resources_released": resolution["device_resources_released"],
                                     "account_leases_released": accounts}
            for action in (doc.get("write_safety") or {}).values():
                if isinstance(action, dict) and _action_matches(action, by_attempt, sns):
                    action.update(state="recovered", stop_confirmed=True, recovery={**(action.get("recovery") or {}), **resolution})
            for case in doc.get("cases") or []:
                if isinstance(case, dict):
                    case.update(resource_isolated=False, resource_resolution=resolution)
            doc.update(resource_isolated=False, resource_resolution=resolution)
            run.payload = doc
            db.flush()
        run_store._LIVE.pop(task_id, None)
        run_store.notify_resource_change()
    return run_store.to_task_json(doc)


def _action_matches(action: dict, by_attempt: dict[str, dict], sns: set[str]) -> bool:
    """Bind stop evidence to an action without inventing an attempt for legacy rows."""
    attempt_id = str(action.get("attempt_id") or "")
    if attempt_id:
        row = by_attempt.get(attempt_id)
        return row is not None and action.get("sn") == row["sn"]
    return bool(action.get("sn")) and action.get("sn") in sns


def _owns_epoch(resource, indexed) -> bool:
    return any(resource.attempt_id == (record.context.get("resource_request") or {}).get("attempt_id")
               and resource.epoch == ((record.context.get("resource_request") or {}).get("resource_epochs") or {}).get(resource.resource_key)
               and resource.sn == record.sn and resource.owner_user_id == record.owner_user_id
               and resource.project_id == record.context.get("project_id")
               for record in indexed)


def _never_dispatched(resource, indexed, doc) -> bool:
    """Release only an admission allocation that never reached a Scout worker.

    A crash between the resource transaction and dispatch leaves a durable row
    without any ScoutRecord. The case must also still be untouched, and no
    unresolved write may be attributable to the device.
    """
    from mino_nexus.records.write_state import unresolved

    unit_id = str(getattr(resource, "execution_unit_id", "") or "")
    attempt_id = str(getattr(resource, "attempt_id", "") or "")
    if not unit_id or not attempt_id:
        return False
    for record in indexed:
        request = (record.context or {}).get("resource_request") or {}
        if (str(record.attempt_id or "") == attempt_id
                or str(request.get("attempt_id") or "") == attempt_id
                or str(request.get("execution_unit_id") or "") == unit_id):
            return False
    case = next((item for item in doc.get("cases") or []
                 if isinstance(item, dict)
                 and str(item.get("execution_unit_id") or "") == unit_id), None)
    if case is None:
        return False
    if str(case.get("status") or "") not in {"blocked", "fail", "cancelled"}:
        return False
    if any(case.get(key) not in (None, "", False) for key in (
            "attempt_id", "session_id", "report_run_id", "started_at", "finished_at", "sealed")):
        return False
    if str(case.get("execution_started") or "") not in {"", "no"}:
        return False
    if str(case.get("failure_stage") or "") not in {"", "admission"}:
        return False
    return not any(str(action.get("sn") or "") in {"", str(resource.sn or "")}
                   for action in unresolved(doc))


def _never_dispatched_proof(resource) -> dict:
    return {"resource_key": resource.resource_key, "execution_unit_id": resource.execution_unit_id,
            "attempt_id": resource.attempt_id, "sn": resource.sn,
            "verification_kind": "never_dispatched", "reason": "no_scout_record_and_case_untouched"}


def _release_auxiliary(db, task_id, doc, indexed, *, actor: str | None = None,
                       reason: str = "verified_terminal_stop", message: str = "停止证明核验后释放账号") -> list[str]:
    from mino_nexus.models.pool_account import PoolAccount
    from mino_nexus.models.resource_ops import DeviceResourceLease, ResourceAllocationLog
    from mino_nexus.models.device_reservation import DeviceReservation
    aliases = {task_id, *(record.session_id for record in indexed)}
    projects = {str(record.context.get("project_id") or "") for record in indexed} - {""}
    if doc.get("project_id"):
        projects.add(str(doc["project_id"]))
    accounts = []
    for account in db.query(PoolAccount).filter(PoolAccount.project_id.in_(projects)).all():
        if str((account.lease or {}).get("run_id") or "") in aliases:
            lease = dict(account.lease or {})
            lease_run_id = str(lease.get("run_id") or "")
            existing = (db.query(ResourceAllocationLog)
                        .filter_by(action="lease_release", account_id=account.id, run_id=task_id)
                        .order_by(ResourceAllocationLog.id.desc()).all())
            if not any(str((row.detail_json or {}).get("lease_run_id") or "") == lease_run_id
                       for row in existing):
                db.add(ResourceAllocationLog(project_id=account.project_id, account_id=account.id,
                    run_id=task_id, case_id=str(lease.get("case_id") or "")[:80], sn=str(lease.get("sn") or "")[:64],
                    env=str(lease.get("env") or account.env or "")[:32], action="lease_release",
                    created_at=datetime.now(timezone.utc).isoformat(),
                    message=message[:500], detail_json={"reason": reason,
                        "actor": actor or require_user_id(), "lease_run_id": lease_run_id,
                        "historical_outcome_preserved": True, "automatic_replay_allowed": False}))
            account.lease, account.updated_at = {}, int(time.time())
            accounts.append(account.id)
    db.query(DeviceResourceLease).filter(DeviceResourceLease.run_id.in_(aliases),
        DeviceResourceLease.sn.in_({record.sn for record in indexed})).delete(synchronize_session=False)
    db.query(DeviceReservation).filter_by(run_id=task_id).delete(synchronize_session=False)
    return accounts


def settle_terminal_task(task_id: str, owner: str) -> None:
    """Atomic compensation including legacy leases left after a terminal projection."""
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.models.execution_resource import ExecutionResource
    from mino_nexus.records.write_state import unresolved
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        run = db.get(AppRegressionRun, task_id)
        if run is None or run.owner_user_id != owner or not run.finished_at:
            return
        doc = run.payload or {}
        indexed = db.query(ScoutRecord).filter_by(task_id=task_id, owner_user_id=owner).all()
        if not indexed:
            return
        for record in indexed:
            if not records.release_evidence_confirmed(records.view(record)):
                return
        holdings = db.query(ExecutionResource).filter_by(run_id=task_id, owner_user_id=owner).all()
        if any(resource.state != "released" and not _owns_epoch(resource, indexed)
               and not _never_dispatched(resource, indexed, doc) for resource in holdings):
            return
        resolved = []
        for resource in holdings:
            if resource.state != "released":
                resource.epoch += 1
                resource.state, resource.expires_at = "released", 0
            resolved.append(resource.resource_key)
        accounts = _release_auxiliary(db, task_id, doc, indexed, actor=owner)
        write_isolation = bool(unresolved(doc))
        resolution = {"state": "released", "verification_kind": "verified_terminal_stop",
                      "actor": owner, "historical_outcome_preserved": True,
                      "automatic_replay_allowed": False, "business_result_unchanged": True,
                      "write_isolation_preserved": write_isolation,
                      "resolved_at": datetime.now(timezone.utc).isoformat(),
                      "device_resources_released": resolved, "account_leases_released": accounts}
        for record in indexed:
            if not records.manually_closed(records.view(record)):
                record.context = {**record.context, "resource_resolution": resolution}
        doc.update(resource_resolution=resolution)
        if not write_isolation:
            for case in doc.get("cases") or []:
                if isinstance(case, dict):
                    case["resource_isolated"] = False
            doc["resource_isolated"] = False
        run.payload = doc
        db.flush()
    run_store.notify_resource_change()


_PENDING_RECEIPT_CURSOR = ""


def repair_orphaned_receipts() -> None:
    """Reconcile originals even when the coordinator skipped a failed case row."""
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.loop.scout_record_tasks import receive, _project_capacity_wait
    from mino_nexus.loop.scout_record_proxy import _request, RecordReadError
    from mino_nexus.resources import scout_receipt_verification as verification

    global _PENDING_RECEIPT_CURSOR
    rows = records.orphaned_receipts(after=_PENDING_RECEIPT_CURSOR)
    if not rows:
        _PENDING_RECEIPT_CURSOR = ""
        return
    for row in rows:
        _PENDING_RECEIPT_CURSOR = row["session_id"]
        with execution_user(row["owner_user_id"]):
            try:
                # This path cannot submit or cancel. Concurrent original replies
                # are serialized by the same durable watermark validation.
                result = _request(row, "record.status", timeout=2)
                receive(row["node_id"], result, verified_lookup=True)
            except Exception as exc:
                reason = (exc.reason_code if isinstance(exc, RecordReadError) else "record_verification_unreachable")
                if reason == "record_not_found":
                    reason = "record_history_unconfirmed"
                if row["context"].get("legacy_never_submitted") is not True:
                    verification.note(row, reason=reason)
                    _project_capacity_wait(records.get(row["session_id"]) or row, reason)


def repair_terminal_resources() -> None:
    """Settle persisted proofs and recover missing Web stops from the original Scout."""
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.loop.scout_record_tasks import project
    repair_orphaned_receipts()
    for row in records.terminal_records_for_projection():
        try:
            project(row)
        except Exception as exc:
            SLog.w("ScoutResources", f"projection retry session={row['session_id']} "
                   f"version={row['summary_version']}: {type(exc).__name__}")
    for row in records.terminal_records_for_settlement():
        with execution_user(row["owner_user_id"]):
            try:
                project(row)
                settle_terminal_task(row["task_id"], row["owner_user_id"])
            except Exception as exc:
                SLog.w("ScoutResources", f"settlement retry session={row['session_id']} "
                       f"reason={type(exc).__name__}")
    now = time.monotonic()
    for row in records.terminal_records_for_recovery():
        if not _recovery_due(row, now):
            continue
        with execution_user(row["owner_user_id"]):
            try:
                from mino_nexus.loop.scout_stop_evidence import fetch_stop_evidence
                row, proof = fetch_stop_evidence(row)
                if not records.web_stop_proof_valid(row, proof):
                    SLog.w("ScoutResources", f"web stop evidence remains unconfirmed session={row['session_id']}")
                    continue
                current = records.save_resource_stop(row["session_id"], proof)
                project(current)
                settle_terminal_task(row["task_id"], row["owner_user_id"])
            except Exception as exc:
                reason = str(getattr(exc, "reason_code", "") or str(exc) or type(exc).__name__)
                SLog.w("ScoutResources", f"web stop recovery pending session={row['session_id']} reason={reason}")
