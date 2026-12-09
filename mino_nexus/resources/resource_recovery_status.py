"""Owner-scoped recovery diagnostics; no credentials or mutable lease payloads."""
from __future__ import annotations

import time
from mino_nexus.models.execution_resource import ExecutionResource
from mino_nexus.models.pool_account import PoolAccount
from mino_nexus.models.resource_ops import DeviceResourceLease
from mino_nexus.models.scout_record import ScoutRecord
from mino_nexus.records.write_state import unresolved
from mino_nexus.resources import scout_record_store as records
from mino_nexus.resources.resource_settlement import owns_epoch


def inspect(db, run, *, sn: str = "") -> dict:
    doc = run.payload or {}
    indexed = db.query(ScoutRecord).filter_by(task_id=run.run_id, owner_user_id=run.owner_user_id).all()
    if sn:
        indexed = [record for record in indexed if record.sn == sn]
    resources = db.query(ExecutionResource).filter_by(run_id=run.run_id, owner_user_id=run.owner_user_id).all()
    if sn:
        resources = [resource for resource in resources if resource.sn == sn]
    write_actions = unresolved(doc, sn)
    terminal = bool(run.finished_at) and run.status not in {"running", "queued"}
    aliases = {run.run_id, *(record.session_id for record in indexed), *(record.attempt_id for record in indexed)}
    projects = {str(doc.get("project_id") or ""), *(row.project_id for row in resources),
                *(str((record.context or {}).get("project_id") or "") for record in indexed)} - {""}
    accounts = {f"account:{account.project_id}:{account.id}": account for account in db.query(PoolAccount).filter(
        PoolAccount.lease["run_id"].as_string().in_(aliases)).all()
        if account.project_id in projects and (not sn or (account.lease or {}).get("sn") in {None, "", sn})}
    holdings = []
    for resource in resources:
        request_records = [record for record in indexed if
            (record.context or {}).get("resource_request", {}).get("attempt_id") == resource.attempt_id]
        holder = {"task_id": run.run_id, "owner_user_id": run.owner_user_id, "sn": resource.sn,
                  "resource_attempt_id": resource.attempt_id, "execution_unit_id": resource.execution_unit_id,
                  "epoch": resource.epoch}
        bound = [{"session_id": record.session_id, "attempt_id": record.attempt_id, "node_id": record.node_id,
                  "summary_version": record.summary_version, "epoch_matches": owns_epoch(resource, record),
                  "stop_confirmed": records.stop_evidence_confirmed(records.view(record)),
                  "release_evidence_confirmed": records.release_evidence_confirmed(records.view(record))}
                 for record in request_records]
        account = accounts.pop(resource.resource_key, None)
        held = resource.state != "released" or account is not None
        blockers = []
        if held:
            if account is not None:
                lease = account.lease or {}
                if (lease.get("admission_attempt_id") and
                        (lease.get("admission_attempt_id"), lease.get("admission_unit_id")) !=
                        (resource.attempt_id, resource.execution_unit_id)):
                    blockers.append("account_lease_binding_mismatch")
            if request_records and not any(item["epoch_matches"] for item in bound):
                blockers.append("resource_generation_mismatch")
            if not request_records:
                blockers.append("original_attempt_evidence_required")
            if any((record.context or {}).get("receipt_verification", {}).get("state") in {"verifying", "timed_out"}
                   for record in request_records):
                blockers.append("original_receipt_verification_required")
            if request_records and not all(item["release_evidence_confirmed"] for item in bound):
                blockers.append("original_stop_evidence_required")
            if unresolved(doc, resource.sn):
                blockers.append("write_resolution_required")
            if not blockers:
                blockers.append("settlement_pending" if terminal else "original_attempt_running")
        holdings.append({"resource_key": resource.resource_key,
            "resource_kind": resource.resource_key.split(":", 1)[0], "state": resource.state,
            "held": held, "holder": holder, "original_attempts": bound,
            "expires_at": resource.expires_at, "expired": held and resource.expires_at <= time.time(),
            "account_lease_held": account is not None, "blocking_reasons": blockers})
    for key, account in accounts.items():
        lease = account.lease or {}
        bound = [record for record in indexed if lease.get("session_id") == record.session_id
                 or lease.get("run_id") in {record.session_id, record.attempt_id}]
        holdings.append({"resource_key": key, "resource_kind": "account", "state": "leased", "held": True,
            "holder": {"task_id": run.run_id, "owner_user_id": run.owner_user_id, "sn": lease.get("sn", ""),
                       "session_id": lease.get("session_id", ""), "lease_run_id": lease.get("run_id", ""),
                       "resource_attempt_id": lease.get("admission_attempt_id", ""),
                       "execution_unit_id": lease.get("admission_unit_id", "")},
            "original_attempts": [{"session_id": record.session_id, "attempt_id": record.attempt_id,
                "node_id": record.node_id, "summary_version": record.summary_version,
                "stop_confirmed": records.stop_evidence_confirmed(records.view(record))} for record in bound],
            "blocking_reasons": ["settlement_pending" if terminal and indexed and all(
                records.release_evidence_confirmed(records.view(record)) for record in indexed)
                else "original_stop_evidence_required"]})
    for lease in db.query(DeviceResourceLease).filter(DeviceResourceLease.run_id.in_(aliases)).all():
        if sn and lease.sn != sn:
            continue
        holdings.append({"resource_key": f"device-lease:{lease.id}", "resource_kind": "device_lease",
            "state": "leased", "held": True,
            "holder": {"task_id": run.run_id, "owner_user_id": run.owner_user_id, "sn": lease.sn,
                       "lease_run_id": lease.run_id},
            "blocking_reasons": ["settlement_pending" if terminal and indexed and all(
                records.release_evidence_confirmed(records.view(record)) for record in indexed)
                else "original_stop_evidence_required"]})
    blockers = sorted({reason for item in holdings for reason in item["blocking_reasons"]})
    actions = []
    if any(item["held"] for item in holdings):
        actions.append({"action": "reconcile_original_attempt", "automatic": not terminal or bool(indexed) and all(
                        records.release_evidence_confirmed(records.view(record)) for record in indexed),
                        "task_id": run.run_id, "new_attempt_allowed": False})
        if terminal and indexed and all((record.payload or {}).get("platform") == "web" for record in indexed):
            actions.append({"action": "verify_web_stop", "tool_id": "task.resource_reconcile",
                            "params": {"task_id": run.run_id}, "requires": ["original_scout_stop_proof", "matching_resource_epochs"]})
        if write_actions:
            actions.append({"action": "review_write_stop", "tool_id": "task.write_safety_recheck",
                            "params": {"task_id": run.run_id}, "requires": ["original_action_stop_proof"]})
            if terminal:
                actions.append({"action": "verify_resource_baseline", "tool_id": "task.resource_recovery_preview",
                    "params": {"project_id": doc.get("project_id"), "run_id": run.run_id},
                    "requires": ["reviewed_stop_proof", "fresh_observations", "unchanged_snapshot"]})
        for record in indexed:
            if (record.context or {}).get("receipt_verification", {}).get("state") == "timed_out":
                actions.append({"action": "independent_receipt_review", "session_id": record.session_id,
                    "attempt_id": record.attempt_id, "requires": ["original_worker_stopped", "all_writes_resolved",
                        "different_admin_approval", "unchanged_resource_epochs"]})
    isolated = bool(write_actions) or any(item["held"] and (
        item["state"] == "isolated" or item.get("expired") or
        "original_receipt_verification_required" in item["blocking_reasons"]) for item in holdings)
    return {"resource_isolated": isolated, "state": "held" if any(item["held"] for item in holdings) else "released",
            "holdings": holdings, "blocking_reasons": blockers, "recovery_actions": actions,
            "timeout_release_allowed": False, "business_result_unchanged": True}
