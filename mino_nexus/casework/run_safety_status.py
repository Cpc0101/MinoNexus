"""Current resource safety is separate from the frozen historical verdict."""
import time
from mino_nexus.platform.identity import require_user_id


def status(task_id):
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.execution_resource import ExecutionResource
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.casework.run_write_safety import unresolved
    with session_scope() as db:
        row = db.get(AppRegressionRun, task_id)
        if row is None or row.owner_user_id != require_user_id():
            raise KeyError("task_not_found")
        doc = row.payload or {}
        actions = [{"action_ref": item.get("action_ref"), "record_ref": item.get("record_ref"),
            "attempt_id": item.get("attempt_id"), "sn": item.get("sn", ""),
            "state": item.get("state"), "execution_started": item.get("execution_started", "unknown"),
            "stop_confirmed": item.get("stop_confirmed") is True,
            "resource_reset_verified": (item.get("recovery") or {}).get("resource_reset_verified") is True,
            "reason_code": item.get("reason_code", "")}
            for item in unresolved(doc)]
        resources = [{"resource_key": r.resource_key, "execution_unit_id": r.execution_unit_id,
            "sn": r.sn, "state": r.state, "epoch": r.epoch, "expires_at": r.expires_at,
            "expired": r.expires_at <= time.time()} for r in db.query(ExecutionResource).filter_by(run_id=task_id, owner_user_id=row.owner_user_id).all()]
        isolated = bool(actions) or any(r["state"] == "isolated" or r["state"] == "held" and r["expired"] for r in resources)
        from mino_nexus.models.scout_record import ScoutRecord
        indexed = db.query(ScoutRecord).filter_by(task_id=task_id, owner_user_id=row.owner_user_id).all()
        baseline_review_available = bool(indexed) and bool(row.finished_at) and row.status not in {"running", "queued"} and all(
            (record.payload or {}).get("platform") == "web" for record in indexed)
        from mino_nexus.resources.resource_recovery_status import inspect
        recovery = inspect(db, row)
        isolated = isolated or recovery["resource_isolated"]
        reasons = set(recovery["blocking_reasons"])
        missing = []
        if reasons.intersection({"original_attempt_evidence_required", "original_receipt_verification_required",
                                 "original_stop_evidence_required"}) or any(not a["stop_confirmed"] for a in actions):
            missing.append("stop_evidence_required")
        if actions:
            missing.append("resource_reset_verification_required")
        missing.extend(sorted(reasons.intersection({"resource_generation_mismatch", "account_lease_binding_mismatch"})))
        return {"resource_recovery": recovery, "baseline_review_available": baseline_review_available, "resource_resolution": doc.get("resource_resolution"),
            "task_id": task_id, "resource_isolated": isolated, "actions": actions, "resources": resources,
            "missing_evidence": missing, "business_result_unchanged": True,
            "reconciliation_count": len(doc.get("write_reconciliation") or {})}
