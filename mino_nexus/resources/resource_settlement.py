"""Fenced, atomic device/account settlement after a caller's evidence review.

Callers keep their stop/baseline/reviewer gates. This module rechecks original
receipt identity, complete epoch sets and auxiliary lease snapshots, then records
one durable decision in the same transaction as all releases. It never commits.
"""
from __future__ import annotations

from copy import deepcopy
import time

from mino_nexus.core.stable_digest import digest, now
from mino_nexus.models.execution_resource import ExecutionResource, ResourceRecovery
from mino_nexus.models.pool_account import PoolAccount
from mino_nexus.models.resource_ops import DeviceResourceLease, ResourceAllocationLog
from mino_nexus.models.device_reservation import DeviceReservation
from mino_nexus.models.run import AppRegressionRun
from mino_nexus.models.scout_record import ScoutRecord

RESOURCE_FIELDS = ("resource_key", "project_id", "owner_user_id", "run_id", "execution_unit_id",
                   "attempt_id", "sn", "epoch", "state", "expires_at", "detail")


def snapshot(resource) -> dict:
    return {key: deepcopy(getattr(resource, key)) for key in RESOURCE_FIELDS}


def owns_epoch(resource, record) -> bool:
    request = (record.context or {}).get("resource_request") or {}
    return bool(request.get("attempt_id") and
        (resource.run_id, resource.owner_user_id, resource.sn, resource.project_id, resource.attempt_id, resource.epoch) ==
        (record.task_id, record.owner_user_id, record.sn, (record.context or {}).get("project_id") or request.get("project_id"),
         request.get("attempt_id"), (request.get("resource_epochs") or {}).get(resource.resource_key))
        and all(not request.get(key) or getattr(resource, field) == request[key] for field, key in (
            ("run_id", "run_id"), ("owner_user_id", "owner"), ("sn", "sn"),
            ("project_id", "project_id"), ("execution_unit_id", "execution_unit_id")))
        and (not (record.payload or {}).get("execution_unit_id") or
             resource.execution_unit_id == record.payload["execution_unit_id"]))


def _receipt_snapshot(record) -> dict:
    return {**{key: getattr(record, key) for key in ("session_id", "task_id", "owner_user_id", "attempt_id",
        "node_id", "sn", "case_id", "status", "summary_version")},
        "payload_digest": digest(record.payload or {}), "summary_digest": digest(record.summary or {}),
        "context_digest": digest(record.context or {})}


def record_scope(db, record) -> list:
    """A stale or partially replaced epoch set cannot release even its surviving rows."""
    request = (record.context or {}).get("resource_request") or {}
    epochs = request.get("resource_epochs") or {}
    if not request.get("attempt_id") or not epochs:
        raise ValueError("resource_resolution_conflict")
    rows = [db.get(ExecutionResource, key) for key in epochs]
    if any(row is None or not owns_epoch(row, record) for row in rows):
        raise ValueError("resource_resolution_conflict")
    current = db.query(ExecutionResource).filter_by(run_id=record.task_id,
        attempt_id=request["attempt_id"], owner_user_id=record.owner_user_id).all()
    if {row.resource_key for row in current} != set(epochs):
        raise ValueError("resource_resolution_conflict")
    return rows


def validate_reviewed_attempts(resources, indexed, actions) -> None:
    """A baseline for an older write cannot authorize another attempt on the same SN."""
    for resource in resources:
        if resource.state == "released":
            continue
        related = [record for record in indexed if
            (record.context or {}).get("resource_request", {}).get("attempt_id") == resource.attempt_id]
        for record in related:
            if not any(action.get("sn") == resource.sn and (
                    action.get("attempt_id") == record.attempt_id or
                    (not action.get("attempt_id") and
                     (action.get("action_ref") or {}).get("run_id") == record.session_id)) for action in actions):
                raise ValueError("resource_resolution_conflict")


def capture(db, *, run, resources, aliases: set[str], indexed, sns: set[str] | None = None,
            auxiliary: bool = True, whole_task: bool = True, reservation_keys: set[str] | None = None) -> dict:
    """Capture only holdings covered by the caller's already-validated evidence."""
    aliases = {str(alias) for alias in aliases if alias}
    resources = list(resources)
    rows = [row for row in resources if row.state != "released"]
    records = list(indexed)
    owner, task_id = run.owner_user_id, run.run_id
    if any(row.run_id != task_id or row.owner_user_id != owner for row in rows):
        raise ValueError("resource_resolution_conflict")
    if any(record.task_id != task_id or record.owner_user_id != owner for record in records):
        raise ValueError("resource_resolution_conflict")
    for row in rows:
        related = [record for record in records if
            (record.context or {}).get("resource_request", {}).get("attempt_id") == row.attempt_id
            or ((record.payload or {}).get("execution_unit_id") and
                record.payload["execution_unit_id"] == row.execution_unit_id)]
        if related and not any(owns_epoch(row, record) for record in related):
            raise ValueError("resource_resolution_conflict")
    selected = {row.resource_key: row for row in resources}
    for record in records:
        request = (record.context or {}).get("resource_request") or {}
        if any(row.attempt_id == request.get("attempt_id") for row in rows):
            if any(row.state != "released" and row.resource_key not in selected for row in record_scope(db, record)):
                raise ValueError("resource_resolution_conflict")
    projects = {row.project_id for row in rows} | {
        str((record.context or {}).get("project_id") or "") for record in records}
    projects.add(str((run.payload or {}).get("project_id") or ""))
    projects.discard("")
    for resource in rows:
        if not resource.resource_key.startswith("account:"):
            continue
        account = db.get(PoolAccount, (resource.detail or {}).get("account_id"))
        lease = (account.lease or {}) if account else {}
        original = [record for record in records if
            (record.context or {}).get("resource_request", {}).get("attempt_id") == resource.attempt_id]
        if (account is None or account.project_id != resource.project_id or
                (lease and lease.get("run_id") not in aliases) or
                (lease.get("sn") and lease["sn"] != resource.sn) or
                (original and lease.get("session_id") and
                 not any(lease["session_id"] == record.session_id for record in original))):
            raise ValueError("resource_resolution_conflict")
    scope = {"task_id": task_id, "owner_user_id": owner, "resources": [snapshot(row) for row in rows],
             "accounts": [], "devices": [], "reservations": [],
             "receipts": [_receipt_snapshot(record) for record in records]}
    for account in db.query(PoolAccount).filter(PoolAccount.lease["run_id"].as_string().in_(aliases)).all():
        lease = account.lease or {}
        if not lease or str(lease.get("run_id") or "") not in aliases:
            continue
        if account.project_id not in projects:
            raise ValueError("resource_resolution_conflict")
        if sns is not None and lease.get("sn") and lease["sn"] not in sns:
            continue
        fence = db.get(ExecutionResource, f"account:{account.project_id}:{account.id}")
        if fence is not None and fence.state != "released" and fence.resource_key not in selected:
            # A newer attempt in the same task is not an alias of the old one.
            if whole_task:
                raise ValueError("resource_resolution_conflict")
            continue
        related = [record for record in records if
            lease.get("session_id") == record.session_id or lease.get("run_id") in {record.session_id, record.attempt_id}]
        unsubmitted_binding = (not records and fence is not None and fence.resource_key in selected
                               and lease.get("admission_attempt_id") == fence.attempt_id
                               and lease.get("admission_unit_id") == fence.execution_unit_id)
        if lease.get("session_id") and not related and not unsubmitted_binding:
            if whole_task or (fence is not None and fence.resource_key in selected):
                raise ValueError("resource_resolution_conflict")
            continue
        if lease.get("admission_attempt_id"):
            if (fence is None or fence.resource_key not in selected or
                    (lease.get("admission_attempt_id"), lease.get("admission_unit_id"), lease.get("run_id")) !=
                    (fence.attempt_id, fence.execution_unit_id, task_id)):
                raise ValueError("resource_resolution_conflict")
        elif not related and (not whole_task or (sns is not None and not lease.get("sn"))):
            if whole_task:
                raise ValueError("resource_resolution_conflict")
            continue
        if fence is not None and fence.resource_key in selected:
            if account.project_id != fence.project_id or (lease.get("sn") and lease["sn"] != fence.sn):
                raise ValueError("resource_resolution_conflict")
        scope["accounts"].append({"account_id": account.id, "project_id": account.project_id,
                                  "lease": deepcopy(lease)})
    if auxiliary:
        verified_sns = {row.sn for row in resources} | {record.sn for record in records}
        for lease in db.query(DeviceResourceLease).filter(DeviceResourceLease.run_id.in_(aliases)).all():
            if sns is not None and lease.sn not in sns:
                continue
            if lease.sn not in verified_sns or (lease.project_id and lease.project_id not in projects):
                raise ValueError("resource_resolution_conflict")
            # A run-level lease also covers siblings on this SN.
            siblings = db.query(ExecutionResource).filter_by(run_id=task_id, sn=lease.sn).filter(
                ExecutionResource.state != "released").all()
            if any(row.resource_key not in selected for row in siblings):
                continue
            scope["devices"].append({column.name: deepcopy(getattr(lease, column.name))
                                     for column in DeviceResourceLease.__table__.columns})
        for reservation in db.query(DeviceReservation).filter_by(run_id=task_id).all():
            key = reservation.resource_key
            if (key in reservation_keys if reservation_keys is not None else
                    sns is None or any(key == f"device:{sn}" or key.startswith(f"web:{sn}:lane:") for sn in sns)):
                scope["reservations"].append({"resource_key": key, "run_id": task_id})
    return scope


def commit(db, scope: dict, *, actor: str, verification_kind: str, evidence: dict,
           request_id: str = "", reason: str = "verified_terminal_stop") -> dict:
    """Revoke a complete captured set exactly once; all callers use BEGIN IMMEDIATE."""
    public_scope = {**scope, "accounts": [{"account_id": item["account_id"], "project_id": item["project_id"],
                    "lease_digest": digest(item["lease"])} for item in scope["accounts"]]}
    binding = {"scope": public_scope, "verification_kind": verification_kind, "evidence": evidence}
    fingerprint = digest(binding)
    settlement_id = "settlement-" + digest([scope["owner_user_id"], scope["task_id"], request_id or fingerprint])
    existing = db.get(ResourceRecovery, settlement_id)
    if existing is not None:
        if existing.request_digest != fingerprint:
            raise ValueError("resource_settlement_request_conflict")
        return deepcopy(existing.detail["result"])
    run = db.get(AppRegressionRun, scope["task_id"])
    if run is None or run.owner_user_id != scope["owner_user_id"]:
        raise ValueError("resource_resolution_conflict")
    for expected in scope["receipts"]:
        record = db.get(ScoutRecord, expected["session_id"])
        if record is None or _receipt_snapshot(record) != expected:
            raise ValueError("resource_resolution_conflict")
    resources, accounts, devices, reservations = [], [], [], []
    for expected in scope["resources"]:
        resource = db.get(ExecutionResource, expected["resource_key"])
        if resource is None or snapshot(resource) != expected:
            raise ValueError("resource_resolution_conflict")
        resources.append(resource)
    for expected in scope["accounts"]:
        account = db.get(PoolAccount, expected["account_id"])
        if account is None or account.project_id != expected["project_id"] or account.lease != expected["lease"]:
            raise ValueError("resource_resolution_conflict")
        accounts.append((account, expected["lease"]))
    for expected in scope["devices"]:
        lease = db.get(DeviceResourceLease, expected["id"])
        if lease is None or any(getattr(lease, key) != value for key, value in expected.items()):
            raise ValueError("resource_resolution_conflict")
        devices.append(lease)
    for expected in scope["reservations"]:
        reservation = db.get(DeviceReservation, expected["resource_key"])
        if reservation is None or reservation.run_id != expected["run_id"]:
            raise ValueError("resource_resolution_conflict")
        reservations.append(reservation)
    at = now()
    result = {"state": "released", "settlement_id": settlement_id, "verification_kind": verification_kind,
        "actor": actor, "resolved_at": at, "historical_outcome_preserved": True,
        "business_result_unchanged": True, "automatic_replay_allowed": False,
        "device_resources_released": [row.resource_key for row in resources],
        "account_leases_released": [account.id for account, _ in accounts],
        "device_leases_released": len(devices), "device_reservations_released": len(reservations),
        "epochs": [{"resource_key": row.resource_key, "attempt_id": row.attempt_id,
                    "execution_unit_id": row.execution_unit_id, "old_epoch": row.epoch, "new_epoch": row.epoch + 1}
                   for row in resources]}
    for resource in resources:
        resource.state, resource.expires_at, resource.epoch = "released", 0, resource.epoch + 1
        resource.detail = {**(resource.detail or {}), "last_settlement_id": settlement_id}
    for account, lease in accounts:
        account.lease, account.updated_at = {}, int(time.time())
        db.add(ResourceAllocationLog(project_id=account.project_id, account_id=account.id,
            run_id=scope["task_id"], case_id=str(lease.get("case_id") or "")[:80],
            sn=str(lease.get("sn") or "")[:64], env=str(lease.get("env") or account.env or "")[:32],
            action="lease_release", created_at=at, message="停止及资源代次核验后统一结算",
            detail_json={"reason": reason, "actor": actor, "settlement_id": settlement_id,
                         "verification_kind": verification_kind, "lease_run_id": lease.get("run_id"),
                         "lease_digest": digest(lease), "automatic_replay_allowed": False}))
    for row in [*devices, *reservations]:
        db.delete(row)
    before = {item["resource_key"]: item for item in scope["resources"]}
    for record in db.query(ScoutRecord).filter_by(task_id=scope["task_id"], owner_user_id=scope["owner_user_id"]):
        request = (record.context or {}).get("resource_request") or {}
        epochs = request.get("resource_epochs") or {}
        if epochs and all(key in before and before[key]["epoch"] == epoch and
                before[key]["attempt_id"] == request.get("attempt_id") for key, epoch in epochs.items()):
            record.context = {**(record.context or {}), "resource_resolution": deepcopy(result)}
    project = next(iter(sorted({row.project_id for row in resources})), str((run.payload or {}).get("project_id") or ""))
    db.add(ResourceRecovery(recovery_id=settlement_id, project_id=project, owner_user_id=scope["owner_user_id"],
        run_id=scope["task_id"], request_digest=fingerprint,
        detail={"before": public_scope, "evidence": deepcopy(evidence), "result": deepcopy(result)}, created_at=at))
    db.flush()
    return result


def durable_release_block(db, run_id: str, sn: str = "", *, session_id: str = "") -> bool:
    """Legacy cleanup must not bypass durable receipt settlement, even after TTL."""
    records = db.query(ScoutRecord).filter((ScoutRecord.task_id == run_id) |
        (ScoutRecord.session_id == run_id) | (ScoutRecord.attempt_id == run_id)).all()
    if sn:
        records = [record for record in records if record.sn == sn]
    task_ids = {record.task_id for record in records}
    if session_id:
        selected = [record for record in records if record.session_id == session_id]
        if records and not selected:
            return True  # An unknown lease session is not covered by another attempt's release.
        records = selected
    if any((record.context or {}).get("resource_resolution", {}).get("state") != "released" for record in records):
        return True
    active = db.query(ExecutionResource).filter(ExecutionResource.run_id.in_(task_ids),
                                              ExecutionResource.state != "released")
    if sn:
        active = active.filter(ExecutionResource.sn == sn)
    return active.first() is not None
