"""Terminal/expired lease reclamation with one auditable release per holder."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import time
from typing import Any

from mino_nexus.core.log import SLog

TAG = "LeaseReaper"
EXPIRED_LEASE_GRACE_SEC = 300.0
REAP_INTERVAL_SEC = 30.0
_LAST_REAP_AT = 0.0


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _expiry(lease: dict[str, Any]) -> float | None:
    raw = str((lease or {}).get("expires_at") or "").strip()
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.astimezone()
    return value.timestamp()


def _aliases(task_id: str, session_ids: set[str]) -> set[str]:
    return {str(value) for value in (task_id, *session_ids) if str(value or "")}


def _existing_release_log(db, *, account_id: str, lease_run_id: str, task_id: str):
    from mino_nexus.models.resource_ops import ResourceAllocationLog

    query = db.query(ResourceAllocationLog).filter_by(action="lease_release", account_id=account_id)
    rows = query.order_by(ResourceAllocationLog.id.desc()).all()
    for row in rows:
        detail = row.detail_json if isinstance(row.detail_json, dict) else {}
        if str(detail.get("lease_run_id") or "") == lease_run_id and str(row.run_id or "") == task_id:
            return row
    return None


def _release_in_transaction(db, *, task_id: str, aliases: set[str], projects: set[str], actor: str,
                            reason: str, request_id: str, verification_kind: str,
                            preserve_write_isolation: bool) -> dict[str, Any]:
    from mino_nexus.models.pool_account import PoolAccount
    from mino_nexus.models.resource_ops import DeviceResourceLease, ResourceAllocationLog
    from mino_nexus.models.device_reservation import DeviceReservation
    from mino_nexus.models.execution_resource import ExecutionResource
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.resources.project_env import account_ident

    released_accounts: list[str] = []
    released_devices: list[str] = []
    released_leases = 0
    released_reservations = 0
    resolution = {
        "state": "released",
        "verification_kind": verification_kind,
        "actor": actor,
        "reason": "operator_force_release" if verification_kind == "operator_force_release" else verification_kind,
        "reason_text": reason,
        "request_id": request_id,
        "historical_outcome_preserved": True,
        "automatic_replay_allowed": False,
        "business_result_unchanged": True,
        "write_isolation_preserved": preserve_write_isolation,
        "resolved_at": _iso_now(),
    }

    accounts = []
    if projects:
        accounts = db.query(PoolAccount).filter(PoolAccount.project_id.in_(projects)).all()
    for account in accounts:
        lease = dict(account.lease or {}) if isinstance(account.lease, dict) else {}
        lease_run_id = str(lease.get("run_id") or "").strip()
        if not lease_run_id or lease_run_id not in aliases:
            continue
        ident = account_ident({"id": account.id, "phone": account.phone, "email": account.email,
                               "username": account.username, "display_name": account.display_name})
        message = f"强制释放账号租约: {reason}" if verification_kind == "operator_force_release" else f"回收过期账号租约: {reason}"
        if _existing_release_log(db, account_id=account.id, lease_run_id=lease_run_id, task_id=task_id) is None:
            db.add(ResourceAllocationLog(
                project_id=account.project_id,
                account_id=account.id,
                account_ident=ident,
                run_id=task_id,
                case_id=str(lease.get("case_id") or "")[:80],
                sn=str(lease.get("sn") or "")[:64],
                env=str(lease.get("env") or account.env or "")[:32],
                action="lease_release",
                created_at=_iso_now(),
                message=message[:500],
                detail_json={
                    "reason": resolution["reason"],
                    "reason_text": reason[:500],
                    "actor": actor,
                    "request_id": request_id,
                    "lease_run_id": lease_run_id,
                    "verification_kind": verification_kind,
                    "historical_outcome_preserved": True,
                    "automatic_replay_allowed": False,
                },
            ))
        account.lease, account.updated_at = {}, int(time.time())
        released_accounts.append(account.id)
    resolution["account_leases_released"] = released_accounts

    for resource in db.query(ExecutionResource).filter(ExecutionResource.run_id == task_id).all():
        if resource.state != "released":
            resource.epoch += 1
            resource.state, resource.expires_at = "released", 0
            released_devices.append(resource.resource_key)
    resolution["device_resources_released"] = released_devices

    leases = db.query(DeviceResourceLease).filter(DeviceResourceLease.run_id.in_(aliases)).all()
    for lease in leases:
        db.delete(lease)
        released_leases += 1
    reservations = db.query(DeviceReservation).filter(DeviceReservation.run_id.in_(aliases)).all()
    for reservation in reservations:
        db.delete(reservation)
        released_reservations += 1
    resolution["device_leases_released"] = released_leases
    resolution["device_reservations_released"] = released_reservations

    for record in db.query(ScoutRecord).filter_by(task_id=task_id).all():
        context = dict(record.context or {})
        context["resource_resolution"] = deepcopy(resolution)
        record.context = context
    return resolution


def force_release_task_resources(task_id: str, *, reason: str, actor: str | None = None,
                                 request_id: str = "", verification_kind: str = "operator_force_release",
                                 expected_expiry_cutoff: float | None = None) -> dict[str, Any]:
    """Release every holding owned by a task without touching its business verdict.

    Both automatic and manual reclamation require a terminal task and durable
    stop evidence. Expiry alone is not proof that a worker has stopped.
    """
    from sqlalchemy import text
    from mino_nexus.casework import run_store
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.records.write_state import unresolved

    text_reason = str(reason or "").strip()
    if len(text_reason) < 3 or len(text_reason) > 500:
        raise ValueError("force_release_reason_invalid")
    rid = str(task_id or "").strip()
    if not rid:
        raise ValueError("task_not_found")
    doc = run_store.get(rid)
    if doc is None:
        raise ValueError("task_not_found")
    owner = str(actor or "").strip()
    if not owner or str(doc.get("owner_user_id") or "") != owner:
        raise ValueError("task_not_found")
    if run_store.task_is_live(doc) or not doc.get("finished_at"):
        raise ValueError("task_still_running")
    request = str(request_id or f"force-release:{rid}").strip()[:160]
    with run_store._LOCK:
        with session_scope() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            run = db.get(AppRegressionRun, rid)
            if run is None or run.owner_user_id != owner:
                raise ValueError("task_not_found")
            current = deepcopy(run.payload or {})
            if run_store.task_is_live(current) or not run.finished_at:
                raise ValueError("task_still_running")
            indexed = db.query(ScoutRecord).filter_by(task_id=rid).all()
            from mino_nexus.resources import scout_record_store as records
            if not indexed or any(not records.release_evidence_confirmed(records.view(row)) for row in indexed):
                raise ValueError("stop_evidence_required")
            session_ids = {str(row.session_id) for row in indexed}
            aliases = _aliases(rid, session_ids)
            projects = {str(current.get("project_id") or "")} - {""}
            projects.update(str((row.context or {}).get("project_id") or "") for row in indexed)
            projects.discard("")
            if expected_expiry_cutoff is not None:
                from mino_nexus.models.pool_account import PoolAccount
                held = db.query(PoolAccount).filter(PoolAccount.project_id.in_(projects)).all()
                expiries = [_expiry(row.lease) for row in held
                            if isinstance(row.lease, dict) and str(row.lease.get("run_id") or "") in aliases]
                if not expiries or any(value is None or value > expected_expiry_cutoff for value in expiries):
                    raise ValueError("lease_renewed")
            isolation = bool(unresolved(current))
            resolution = _release_in_transaction(
                db, task_id=rid, aliases=aliases, projects=projects, actor=owner,
                reason=text_reason, request_id=request, verification_kind=verification_kind,
                preserve_write_isolation=isolation)
            if not isolation:
                for case in current.get("cases") or []:
                    if isinstance(case, dict):
                        case["resource_isolated"] = False
                current["resource_isolated"] = False
            current["resource_resolution"] = resolution
            run.payload = current
            db.flush()
        run_store._LIVE.pop(rid, None)
    return {**run_store.to_task_json(current), "already_released": not (
        resolution["account_leases_released"] or resolution["device_resources_released"]
        or resolution["device_leases_released"] or resolution["device_reservations_released"])}


def _resolve_task_id(lease_run_id: str) -> tuple[str, set[str], set[str]]:
    """Return (task_id, aliases, project_ids) for a lease holder."""
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.scout_record import ScoutRecord

    aliases = {lease_run_id}
    projects: set[str] = set()
    with session_scope() as db:
        row = db.query(ScoutRecord).filter_by(session_id=lease_run_id).one_or_none()
        if row is not None:
            aliases.add(str(row.task_id))
            projects.add(str((row.context or {}).get("project_id") or ""))
        task_id = str(row.task_id) if row is not None else lease_run_id
    projects.discard("")
    return task_id, aliases, projects


def reap_expired_account_leases(*, now: float | None = None, grace_sec: float = EXPIRED_LEASE_GRACE_SEC,
                                limit: int = 64) -> list[dict[str, Any]]:
    """Release expired account leases in bounded batches.

    Expired candidates are rechecked under the write transaction. Live tasks,
    renewed leases and holders without stop evidence remain occupied.
    """
    from mino_nexus.casework import run_store
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.pool_account import PoolAccount

    global _LAST_REAP_AT
    automatic = now is None
    current_time = float(now if now is not None else time.time())
    if automatic and _LAST_REAP_AT and current_time - _LAST_REAP_AT < REAP_INTERVAL_SEC:
        return []
    if automatic:
        _LAST_REAP_AT = current_time
    cutoff = current_time - max(0.0, float(grace_sec))
    candidates: list[tuple[str, str]] = []
    with session_scope() as db:
        # JSON expiry values are not portable SQL predicates across SQLite
        # deployments. Scan the pool; bound successful reclamations per batch.
        for account in db.query(PoolAccount).all():
            lease = account.lease if isinstance(account.lease, dict) else {}
            lease_run_id = str(lease.get("run_id") or "").strip()
            expiry = _expiry(lease)
            if lease_run_id and expiry is not None and expiry <= cutoff:
                candidates.append((account.project_id, lease_run_id))
    results: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for project_id, lease_run_id in candidates:
        if (project_id, lease_run_id) in seen:
            continue
        seen.add((project_id, lease_run_id))
        task_id, _, _ = _resolve_task_id(lease_run_id)
        doc = run_store.get(task_id)
        actor = str((doc or {}).get("owner_user_id") or "system:lease_reaper")
        try:
            if doc is not None:
                released = force_release_task_resources(
                    task_id, reason="租约超过宽限期且任务停止证据已核验",
                    actor=actor, request_id=f"expired-lease:{lease_run_id}",
                    verification_kind="expired_lease_reaper", expected_expiry_cutoff=cutoff)
                results.append({"task_id": task_id, "released": released})
            else:
                # No indexed attempt means there is no durable stop evidence.
                continue
        except Exception as exc:
            SLog.w(TAG, f"expired lease reap failed lease={lease_run_id[:16]} "
                        f"reason={getattr(exc, 'reason_code', '') or str(exc) or type(exc).__name__}")
        if len(results) >= limit:
            break
    return results
