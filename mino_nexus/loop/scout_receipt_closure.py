"""Human-reviewed closure of an irretrievable Scout receipt, without replay."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from uuid import uuid4

from sqlalchemy import text

from mino_nexus.casework import bundle_resources, run_store
from mino_nexus.contract.ownership import bind_user, reset_user
from mino_nexus.core.database import session_scope
from mino_nexus.core.log import SLog
from mino_nexus.models.auth import User
from mino_nexus.models.device_reservation import DeviceReservation
from mino_nexus.models.execution_resource import ExecutionResource
from mino_nexus.models.pool_account import PoolAccount
from mino_nexus.models.resource_ops import DeviceResourceLease
from mino_nexus.models.run import AppRegressionRun
from mino_nexus.models.scout_record import ScoutRecord
from mino_nexus.platform.auth_store import is_admin_role
from mino_nexus.platform.identity import require_user_id
from mino_nexus.records.write_state import unresolved
from mino_nexus.resources import scout_receipt_verification as verification

CLOSED = "record_manually_closed"
LIVE_CASE = {None, "", "pending", "queued", "accepted", "running"}
PROJECTED_OPEN_CASE = {"fail", "blocked", "cancelled"}


def _case_open_for_closure(case: dict, receipt: ScoutRecord) -> bool:
    if case.get("status") in LIVE_CASE:
        return True
    # A coordinator crash (e.g., transient SQLite lock) can project a case row to
    # fail/blocked while the ScoutRecord stayed unsealed/non-terminal at v0.
    return (case.get("status") in PROJECTED_OPEN_CASE
            and int(case.get("summary_version") or 0) == 0
            and case.get("sealed") is not True
            and receipt.summary_version == 0)


def _self_approval_allowed(db, actor: str, admin: bool) -> bool:
    if not admin:
        return False
    if os.environ.get("MINO_RECEIPT_CLOSURE_SINGLE_ADMIN", "").strip().lower() in {"1", "true", "yes"}:
        return True
    admins = [row.user_id for row in db.query(User).all() if is_admin_role(str(row.role or ""))]
    return len(admins) == 1 and admins[0] == actor


def _load(db, task_id, session_id, actor, admin):
    run, receipt = db.get(AppRegressionRun, task_id), db.get(ScoutRecord, session_id)
    if (run is None or receipt is None or receipt.task_id != task_id or receipt.owner_user_id != run.owner_user_id
            or (actor != run.owner_user_id and
                (not admin or not (receipt.context or {}).get("manual_receipt_closure")))):
        raise ValueError("record_not_found")
    return run, receipt


def _scope(db, run, receipt):
    context = receipt.context
    incident = verification.active(context)
    if receipt.status not in {"queued", "running"} or incident.get("state") != "timed_out":
        raise ValueError("receipt_closure_not_available")
    doc = deepcopy(run.payload)
    req = context.get("resource_request") or {}
    unit = str((receipt.payload or {}).get("execution_unit_id") or "")
    cases = [c for c in doc.get("cases") or []
             if (not unit or c.get("execution_unit_id") == unit)
             and c.get("case_id") == receipt.case_id and c.get("sn") == receipt.sn
             and (c.get("report_run_id") or c.get("session_id")) == receipt.session_id]
    if len(cases) != 1 or not _case_open_for_closure(cases[0], receipt):
        raise ValueError("receipt_closure_scope_changed")
    has_fence = bool(req.get("attempt_id") and req.get("resource_epochs"))
    rows = list(verification.fences(db, receipt)) if has_fence else []
    accounts = []
    devices = []
    reservation_keys: list[str] = []
    if has_fence:
        if (req.get("execution_unit_id") != unit or not rows
                or db.query(ExecutionResource).filter_by(run_id=run.run_id, attempt_id=req["attempt_id"]).filter(
                    ExecutionResource.state != "released").count() != len(rows)
                or {r.resource_key: r.epoch for r in rows} != req.get("resource_epochs")
                or any(r.state != "isolated" or r.project_id != req.get("project_id") for r in rows)):
            raise ValueError("receipt_closure_scope_changed")
        for resource in sorted(rows, key=lambda row: row.resource_key):
            if resource.resource_key.startswith("device:"):
                devices.append({"sn": resource.sn, "resource_key": resource.resource_key, "epoch": resource.epoch})
                continue
            account_id = (resource.detail or {}).get("account_id")
            account = db.get(PoolAccount, account_id) if account_id else None
            lease = account.lease or {} if account else {}
            if (not resource.resource_key.startswith("account:") or not account or account.project_id != resource.project_id
                    or lease.get("sn") != receipt.sn
                    or not ((lease.get("run_id"), lease.get("session_id")) in {
                                (run.run_id, receipt.session_id), (receipt.session_id, receipt.session_id), (receipt.session_id, None)}
                            or (lease.get("run_id"), lease.get("admission_unit_id"), lease.get("admission_attempt_id"))
                                == (run.run_id, unit, req["attempt_id"]))):
                raise ValueError("receipt_closure_scope_changed")
            accounts.append((account, lease, resource))
        if not devices:
            raise ValueError("receipt_closure_scope_changed")
    else:
        # Legacy records created before execution-resource fencing may hold only
        # DeviceReservation / DeviceResourceLease / task-level PoolAccount leases.
        unreleased = db.query(ExecutionResource).filter_by(
            run_id=run.run_id, owner_user_id=run.owner_user_id, sn=receipt.sn
        ).filter(ExecutionResource.state != "released").all()
        if any((r.detail or {}).get("scout_receipt_hold") != receipt.session_id or r.state != "isolated"
               for r in unreleased):
            raise ValueError("receipt_closure_scope_changed")
        rows = unreleased
        reservations = db.query(DeviceReservation).filter_by(run_id=run.run_id).order_by(DeviceReservation.resource_key).all()
        for res in reservations:
            key = str(res.resource_key or "")
            if key == f"device:{receipt.sn}" or key.startswith(f"web:{receipt.sn}:") or key.startswith(f"desktop:{receipt.node_id}:"):
                reservation_keys.append(key)
        if reservation_keys:
            devices = [{"sn": receipt.sn, "resource_key": key, "epoch": None} for key in reservation_keys]
        elif receipt.sn:
            devices = [{"sn": receipt.sn, "resource_key": f"device:{receipt.sn}", "epoch": None}]
        else:
            raise ValueError("receipt_closure_scope_changed")
        aliases = {run.run_id, receipt.session_id, receipt.attempt_id}
        row_keys = {r.resource_key for r in rows}
        for account in db.query(PoolAccount).filter(PoolAccount.lease["run_id"].as_string().in_(aliases)).all():
            lease = account.lease or {}
            if str(lease.get("run_id") or "") not in aliases:
                continue
            if lease.get("sn") and lease.get("sn") != receipt.sn:
                continue
            if lease.get("session_id") and lease.get("session_id") != receipt.session_id:
                continue
            fence = db.get(ExecutionResource, f"account:{account.project_id}:{account.id}")
            if fence is not None and fence.state != "released" and fence.resource_key not in row_keys:
                continue
            accounts.append((account, lease, fence if fence and fence.resource_key in row_keys else None))

    actions = {}
    unscoped = []
    guards = doc.get("write_safety") or {}
    for key, action in guards.items():
        if not isinstance(action, dict) or action.get("state") not in {"pending", "isolated"}:
            continue
        attempt = action.get("attempt_id")
        if attempt == receipt.attempt_id:
            if action.get("sn") not in (None, "", receipt.sn) or action.get("execution_unit_id") not in (None, "", unit):
                raise ValueError("receipt_closure_scope_changed")
            actions[key] = action
        elif (action.get("execution_unit_id") == unit
              or (not attempt and action.get("sn") in (None, "", receipt.sn))):
            unscoped.append(key)

    scope = {"task_id": run.run_id, "session_id": receipt.session_id, "attempt_id": receipt.attempt_id,
             "node_id": receipt.node_id, "case_id": receipt.case_id, "sn": receipt.sn,
             "execution_unit_id": unit, "summary_version": receipt.summary_version,
             "verification_started_at": incident["started_at"],
             "verification_reason": incident["reason"], "platform": receipt.payload.get("platform"),
             "devices": devices,
             "accounts": [{"account_id": a.id, "slot": lease.get("slot"), "epoch": r.epoch if r is not None else None}
                          for a, lease, r in accounts],
             "write_actions": sorted(actions), "unscoped_write_actions": sorted(unscoped),
             **({"legacy_unscoped_resources": True} if not has_fence else {})}
    # A transient lookup error changing its reason does not invalidate reviewed evidence.
    fingerprint = {k: v for k, v in scope.items() if k != "verification_reason"}
    fingerprint.update(write_actions=actions, record_store_id=context.get("record_store_id"),
                       resource_epochs=req.get("resource_epochs") or {}, resource_attempt_id=req.get("attempt_id") or "")
    if not has_fence:
        fingerprint["reservation_keys"] = sorted(reservation_keys)
    digest = hashlib.sha256(json.dumps(fingerprint, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return doc, cases[0], rows, accounts, actions, scope, digest


def _view(run, receipt, actor, admin, scope=None, digest=None, *, allow_self_approve=False):
    review = (receipt.context or {}).get("manual_receipt_closure") or {}
    status = review.get("state", "collecting")
    scope = review["scope"] if status == "closed" else scope
    blocked = bool(scope and scope["unscoped_write_actions"])
    return {"scope": scope, "state": status, "review": review or None,
            "can_submit": not blocked and actor == run.owner_user_id and status != "closed",
            "can_approve": bool(not blocked and admin and status == "pending"
                                and (review["submitted_by"] != actor or allow_self_approve)
                                and review["scope_digest"] == digest)}


def inspect(task_id, session_id, *, admin):
    actor = require_user_id()
    with session_scope() as db:
        run, receipt = _load(db, task_id, session_id, actor, admin)
        allow_self = _self_approval_allowed(db, actor, admin)
        if (receipt.context.get("manual_receipt_closure") or {}).get("state") == "closed":
            return _view(run, receipt, actor, admin, allow_self_approve=allow_self)
        *_, scope, digest = _scope(db, run, receipt)
        return _view(run, receipt, actor, admin, scope, digest, allow_self_approve=allow_self)


def submit(task_id, session_id, *, attempt_id, evidence):
    actor = require_user_id()
    if (evidence.get("write_outcome") not in {"no_write", "committed", "not_committed", "mixed_resolved"}
            or any(not isinstance(evidence.get(key), str) or len(evidence[key].strip()) < 3
                   for key in ("stop_ref", "stop_finding", "write_ref", "write_finding"))):
        raise ValueError("receipt_closure_evidence_required")
    evidence = {key: value.strip() for key, value in evidence.items()}
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        run, receipt = _load(db, task_id, session_id, actor, False)
        if receipt.attempt_id != attempt_id:
            raise ValueError("receipt_closure_scope_changed")
        prior = receipt.context.get("manual_receipt_closure") or {}
        if prior.get("state") == "closed":
            return _view(run, receipt, actor, False)
        *_, scope, digest = _scope(db, run, receipt)
        if scope["unscoped_write_actions"]:
            raise ValueError("receipt_closure_unscoped_write")
        if prior.get("scope_digest") != digest or prior.get("evidence") != evidence:
            receipt.context = {**receipt.context, "manual_receipt_closure": {
                "state": "pending", "review_id": uuid4().hex, "submitted_by": actor, "submitted_at": run_store._now(),
                "scope_digest": digest, "scope": scope, "evidence": evidence}}
        return _view(run, receipt, actor, False, scope, digest)


def approve(task_id, session_id, *, admin, review_id, stopped, writes_resolved):
    actor = require_user_id()
    if not admin:
        raise PermissionError("receipt_closure_reviewer_required")
    if stopped is not True or writes_resolved is not True:
        raise ValueError("receipt_closure_evidence_required")
    with run_store.locked():
        with session_scope() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            run, receipt = _load(db, task_id, session_id, actor, admin)
            allow_self = _self_approval_allowed(db, actor, admin)
            review = receipt.context.get("manual_receipt_closure") or {}
            if review.get("review_id") != review_id or (review.get("submitted_by") == actor and not allow_self):
                raise ValueError("receipt_closure_review_conflict")
            if review.get("state") == "closed":
                return _view(run, receipt, actor, admin, allow_self_approve=allow_self)
            doc, case, rows, accounts, actions, scope, digest = _scope(db, run, receipt)
            if scope["unscoped_write_actions"]:
                raise ValueError("receipt_closure_unscoped_write")
            if review.get("state") != "pending" or review.get("scope_digest") != digest:
                raise ValueError("receipt_closure_scope_changed")
            now = run_store._now()
            prior_case_status = case.get("status")
            prior_case_summary = str(case.get("summary") or "")
            resolution = {"state": "released", "verification_kind": "manual_receipt_review", "actor": actor,
                          "resolved_at": now, "review_id": review_id, "automatic_replay_allowed": False,
                          "business_result_unchanged": True, "account_leases_released": [a.id for a, _, _ in accounts]}
            for key, action in actions.items():
                doc["write_safety"][key] = {**action, "state": "recovered", "stop_confirmed": True,
                                           "recovery": {**resolution, "write_outcome": review["evidence"]["write_outcome"]}}
            from mino_nexus.resources import resource_settlement as settlement
            last_open_receipt = db.query(ScoutRecord).filter(
                ScoutRecord.task_id == task_id,
                ScoutRecord.status.in_({"queued", "running"}),
                ScoutRecord.session_id != receipt.session_id,
            ).first() is None
            legacy_unscoped = bool(scope.get("legacy_unscoped_resources"))
            resource_scope = settlement.capture(
                db, run=run, resources=rows, indexed=[receipt],
                aliases={task_id, receipt.session_id, receipt.attempt_id},
                sns=None if (legacy_unscoped and last_open_receipt) else {receipt.sn},
                whole_task=bool(legacy_unscoped and last_open_receipt),
                auxiliary=False,
            )
            released = settlement.commit(db, resource_scope, actor=actor, verification_kind="manual_receipt_review",
                request_id="receipt-review:" + review_id, reason=CLOSED,
                evidence={"review_id": review_id, "scope_digest": digest, "evidence": review["evidence"],
                          "submitted_by": review["submitted_by"], "approved_by": actor,
                          "self_approved_solo_admin": bool(review.get("submitted_by") == actor)})
            resolution.update(released, review_id=review_id)
            for row in rows:
                row.detail = {k: v for k, v in (row.detail or {}).items() if k != "scout_receipt_hold"}
            closed_review = {
                **review, "state": "closed", "approved_by": actor, "approved_at": now,
                "self_approved_solo_admin": bool(review.get("submitted_by") == actor),
            }
            if prior_case_status not in LIVE_CASE:
                closed_review["prior_case_status"] = prior_case_status
                if prior_case_summary:
                    closed_review["prior_case_summary"] = prior_case_summary[:500]
            receipt.context = {**receipt.context, "manual_receipt_closure": closed_review,
                "resource_resolution": resolution,
                "receipt_verification": {**receipt.context["receipt_verification"], "state": "manually_closed"}}
            # A local tombstone fences callbacks and dispatch without manufacturing a Scout summary.
            receipt.status = "blocked"
            case.update(status="blocked", summary="原接单回执缺失，已人工收口；未重发", failure_stage="receipt_verification",
                        reason_code=CLOSED, finished_at=now, execution_started="unknown", sealed=False,
                        scout_admission_wait={}, resource_isolated=False, resource_resolution=resolution,
                        session_id=receipt.session_id, attempt_id=receipt.attempt_id, record_source="scout",
                        record_node_id=receipt.node_id, summary_version=receipt.summary_version,
                        status_sync_at=receipt.updated_at, detail_availability="unavailable")
            db.flush()
            req = (receipt.context or {}).get("resource_request") or {}
            for entry in (doc.get("resource_queue") or {}).values():
                claim = entry.get("bundle_claim") or {}
                if scope["execution_unit_id"] and claim.get("execution_unit_id") == scope["execution_unit_id"]:
                    if claim.get("attempt_id") != req.get("attempt_id"):
                        raise ValueError("receipt_closure_scope_changed")
                    bundle_resources._release_in_transaction(db, doc, entry, unit=scope["execution_unit_id"])
            if not db.query(ExecutionResource).filter_by(run_id=task_id, sn=receipt.sn).filter(
                    ExecutionResource.state != "released").first():
                pkg = req.get("package") or doc.get("package")
                lease_q = db.query(DeviceResourceLease).filter_by(run_id=task_id, sn=receipt.sn)
                if pkg:
                    lease_q = lease_q.filter_by(package_id=pkg)
                lease_q.delete()
            doc["resource_isolated"] = bool(unresolved(doc) or db.query(ExecutionResource)
                .filter_by(run_id=task_id, state="isolated").first()
                or any(item.get("resource_isolated") for item in doc.get("cases") or []))
            finished = not any(c.get("status") in LIVE_CASE for c in doc["cases"]) and not db.query(ScoutRecord).filter(
                ScoutRecord.task_id == task_id, ScoutRecord.status.in_({"queued", "running"})).first()
            if finished:
                from mino_nexus.contract.execution_report import outcome
                from mino_nexus.resources.device_admission import admit_in_transaction
                doc.update(status="cancelled" if doc.get("cancel_requested") else outcome(doc["cases"], doc), finished_at=now)
                admit_in_transaction(db, doc)
            doc = run_store._recompute(doc)
            db.merge(run_store._run_row(doc))
            result = _view(run, receipt, actor, admin, allow_self_approve=allow_self)
        run_store.invalidate_cached_run(task_id)
        run_store.notify_resource_change()
    if finished:
        from mino_nexus.loop.observe.agent_stream import emit_testing_task
        from mino_nexus.loop.observe.persist_run_finish import persist_run_finish
        token = bind_user(doc["owner_user_id"])
        try:
            run_store.clear_cancel(task_id)
            persist_run_finish(doc)
            emit_testing_task({"event": "task_finished", "run_id": task_id, "task_id": task_id,
                               "status": doc["status"], "app_id": doc.get("app_id") or ""})
        except Exception as exc:
            SLog.w("ReceiptClosure", f"post-commit notification failed task={task_id}: {type(exc).__name__}")
        finally:
            reset_user(token)
    return result
