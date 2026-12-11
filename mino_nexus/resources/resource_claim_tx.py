"""资源认领事务上下文：由用例侧 `admission()` 设置，资源侧读取。"""
from __future__ import annotations

from contextvars import ContextVar

_claim = ContextVar("execution_resource_claim", default=None)
_failure = ContextVar("resource_claim_failure", default=None)
_scout_account_claim = ContextVar("scout_account_claim", default=None)


def reset_claim_failure() -> None:
    _failure.set(None)
    request = _claim.get()
    if isinstance(request, dict):
        request.update(reason="", reason_code="", reason_detail={})


def claim_failure_detail() -> dict:
    from copy import deepcopy
    return deepcopy(_failure.get() or {})


def _without_code(info: dict) -> dict:
    return {key: value for key, value in info.items() if key != "reason_code"}


def deny_claim(reason: str, reason_code: str = "", **detail) -> bool:
    """Keep the coarse ``reason`` and add the ledger code callers can schedule on."""
    _failure.set({"reason_code": str(reason_code or reason), **detail})
    request = _claim.get()
    if isinstance(request, dict):
        request["reason"] = reason
        request["reason_code"] = str(reason_code or reason)
        request["reason_detail"] = {key: value for key, value in detail.items()
                                    if value not in (None, "", {}, [])}
    return False


def claim_failure_code(default: str = "") -> str:
    request = _claim.get()
    if not isinstance(request, dict):
        return str((_failure.get() or {}).get("reason_code") or default)
    return str(request.get("reason_code") or request.get("reason") or (_failure.get() or {}).get("reason_code") or default)


def holder_reason(db, run_id: str, sn: str = "") -> dict:
    """Finer ledger reason for the run that still holds a device or account."""
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.records.write_state import unresolved
    row = db.get(AppRegressionRun, run_id) if run_id else None
    if row is None and run_id:
        from mino_nexus.models.scout_record import ScoutRecord
        receipt = db.get(ScoutRecord, run_id)
        parent = db.get(AppRegressionRun, receipt.task_id) if receipt else None
        if parent is not None and parent.owner_user_id == receipt.owner_user_id:
            row = parent
    if row is None and run_id:
        from mino_nexus.models.session_event import SessionMeta
        attempt = db.get(SessionMeta, run_id)
        if attempt is not None:
            parent = db.get(AppRegressionRun, attempt.run_id)
            if parent is not None and attempt.owner_user_id and attempt.owner_user_id == parent.owner_user_id:
                row = parent
    actions = unresolved(row.payload if row is not None else None, sn)
    action = actions[0] if actions else {}
    code = str(action.get("reason_code") or "")
    if not code and action.get("state") == "pending":
        code = "write_outcome_unknown"
    if not code and action.get("state") == "isolated":
        code = "write_safety_isolated"
    recovery = {}
    from mino_nexus.platform.identity import current_user_id
    if row is not None and current_user_id() == row.owner_user_id:
        from mino_nexus.resources.resource_recovery_status import inspect
        recovery = inspect(db, row, sn=sn)
        if not code and recovery.get("state") == "held" and recovery.get("blocking_reasons"):
            code = recovery["blocking_reasons"][0]
    return {"resource_recovery": recovery, "reason_code": code, "holder_run_id": str((row.run_id if row is not None else run_id) or ""),
            "ledger_state": str(action.get("state") or ""),
            "action_ref": action.get("action_ref") if isinstance(action.get("action_ref"), dict) else {},
            "open_actions": len(actions)}


def web_capacity(sn: str) -> dict:
    """Current lane pool for one Web SN; empty for shared physical devices."""
    if not sn:
        return {}
    from mino_nexus.core.database import session_scope
    from mino_nexus.core.slots import web_lane_snapshot
    from mino_nexus.resources.node_registry import get_registry
    from mino_nexus.models.device_reservation import DeviceReservation
    try:
        with session_scope() as db:
            from mino_nexus.models.device import Device
            stored = db.get(Device, sn)
            platform = str(getattr(stored, "platform", "") or "")
            if platform != "web" and not str(sn).startswith("web"):
                return {}
            reg = get_registry()
            node, _ = getattr(reg, "resolve_inflight", reg.resolve)(sn)
            workloads = list(getattr(node, "device_workload", []) or []) if node else []
            capacity = next((item for item in workloads
                             if item.sn == sn and getattr(item, "lanes_total", None) is not None), None)
            held = db.query(DeviceReservation).filter(
                DeviceReservation.resource_key.startswith(f"web:{sn}:lane:", autoescape=True)).count()
            pool = web_lane_snapshot(capacity, fallback_active=held)
    except Exception:
        return {}
    return {"resource_class": f"web:{sn}", "lanes_total": pool["total"],
            "lanes_free": pool["free"], "lanes_quarantined": pool["quarantined"],
            "lanes_in_use": pool["active"], "heartbeat_reported": bool(pool["reported"])}


def admission_block(run_id: str, sn: str = "") -> dict:
    """Structured admission result: decision, retry budget and the exact conflict.

    ``resource_isolated`` is not retryable by waiting: a human or agent must settle
    the unknown write (stop audit or screenshot baseline) first. Capacity contention
    is retryable after the holder finishes. Callers must surface this instead of
    spinning on repeated admission attempts.
    """
    from mino_nexus.core.database import session_scope
    with session_scope() as db:
        info = holder_reason(db, run_id, sn)
    code = str(info.get("reason_code") or "")
    coarse = "resource_isolated" if (info.get("ledger_state") in {"pending", "isolated"}
        or info.get("resource_recovery", {}).get("resource_isolated")) else "resource_busy"
    isolated = coarse == "resource_isolated"
    capacity = web_capacity(sn)
    detail = {k: v for k, v in info.items() if v not in (None, "", {}, [])}
    if capacity:
        detail["capacity"] = capacity
    if isolated:
        wait, retry_after, required = "写安全复核完成后可解除隔离", None, "task_write_safety_recheck"
    else:
        wait, retry_after, required = "持有资源的任务结束或释放后重试", 15, ""
    return {"reason": coarse, "reason_code": code or coarse, "decision": "blocked",
            "retryable": not isolated, "retry_after_sec": retry_after,
            "wait_condition": wait, "required_action": required,
            "conflict_key": str(sn or ""), "holder_run_id": str(info.get("holder_run_id") or run_id or ""),
            "capacity": capacity, "reason_detail": detail}


def _lease_holder_terminal(db, run_id: str) -> bool:
    """True only when the lease holder is a known finished task (not an orphan)."""
    from mino_nexus.models.run import AppRegressionRun
    row = db.get(AppRegressionRun, run_id) if run_id else None
    return bool(row is not None and str(row.status or "") not in {"running", "queued"})


def _same_attempt(row, request) -> bool:
    return all(getattr(row, field) == request.get(key) for field, key in (
        ("run_id", "run_id"), ("owner_user_id", "owner"), ("sn", "sn"),
        ("project_id", "project_id"), ("execution_unit_id", "execution_unit_id"),
        ("attempt_id", "attempt_id")))


def execution_resource_key(sn: str, run_id: str, execution_unit_id: str, is_web: bool) -> str:
    """Fence one execution unit. Web runs hold several lanes under one run."""
    key = "device:" + str(sn or "")
    if not is_web:
        return key
    return key + ":" + str(run_id or "") + ":" + str(execution_unit_id or "")


def claim_account_in_transaction(db, account, lease):
    """Append the account fence to the latest Scout receipt under the pool allocation lock."""
    binding = _scout_account_claim.get()
    if binding is None:
        return claim_in_transaction(db, account.id)

    from copy import deepcopy
    import time
    from mino_nexus.models.execution_resource import ExecutionResource
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.platform.identity import require_user_id
    from mino_nexus.resources.scout_record_store import persist_resource_request

    sid, node_id, attempt_id = binding
    receipt = db.get(ScoutRecord, sid)
    request = deepcopy((receipt.context or {}).get("resource_request") or {}) if receipt else {}
    if (receipt is None or receipt.owner_user_id != require_user_id() or receipt.node_id != node_id
            or receipt.cancel_requested or receipt.status not in {"queued", "running"}
            or request.get("attempt_id") != attempt_id
            or (receipt.task_id, receipt.sn, receipt.case_id, sid) != (
                lease.get("run_id"), lease.get("sn"), lease.get("case_id"), lease.get("session_id"))
            or (request.get("run_id"), request.get("sn"), request.get("owner"), request.get("project_id"))
                != (receipt.task_id, receipt.sn, receipt.owner_user_id, account.project_id)):
        return deny_claim("resource_attempt_mismatch")

    # Do not adopt an incomplete or stale epoch set left by an older allocator.
    rows = db.query(ExecutionResource).filter_by(attempt_id=attempt_id).all()
    epochs = request.get("resource_epochs") or {}
    now = time.time()
    if not epochs or {row.resource_key: row.epoch for row in rows} != epochs or any(
            not _same_attempt(row, request) or row.state != "held" or row.expires_at <= now for row in rows):
        return deny_claim("resource_lease_lost")
    token = _claim.set(request)
    try:
        if not claim_in_transaction(db, account.id):
            return False
        account.lease = lease
        db.flush()
        from mino_nexus.resources.accounts.runtime_wait import selector_capture
        persist_resource_request(receipt, request, lease.get("slot") or "default", selector_capture.get())
        from mino_nexus.resources.account_claim_receipts import allocated
        allocated(receipt, account.id, lease)
    finally:
        _claim.reset(token)
    return True


def claim_in_transaction(db, account_id=""):
    request = _claim.get()
    if request is None:
        return True
    request["reason"] = ""
    request["reason_code"] = ""
    request["reason_detail"] = {}
    import time
    from datetime import datetime, timezone

    from mino_nexus.models.execution_resource import ExecutionResource, ResourceDomain
    from mino_nexus.models.resource_ops import DeviceResourceLease
    from mino_nexus.resources.resource_pool import DEFAULT_LEASE_TTL_SEC as TTL
    from mino_nexus.records.write_state import protected
    from mino_nexus.contract.execution.device import is_web_slot
    from mino_nexus.models.run import AppRegressionRun
    run = db.get(AppRegressionRun, request["run_id"])
    from mino_nexus.resources.run_budget import remaining
    if (run is None or run.owner_user_id != request["owner"]
            or run.status not in {"running", "queued"} or (run.payload or {}).get("cancel_requested")
            or remaining(run.payload) == 0):
        request["reason"] = "task_not_running"
        return False
    from mino_nexus.resources.device_admission import target_is_reserved
    if not target_is_reserved(run.payload or {}, request["sn"]):
        return deny_claim("resource_busy", "task_waiting_for_device", retryable=True)
    # Recheck persisted limits inside the account/resource allocation transaction.
    # A callback may have waited for a lock past its caller's remaining budget.
    cases = [case for case in run.payload.get("cases") or []
             if case.get("execution_unit_id") == request["execution_unit_id"]]
    if len(cases) != 1 or cases[0].get("status") not in {"pending", "running"}:
        request["reason"] = "execution_unit_not_pending"
        return False
    case = cases[0]
    if remaining(run.payload, case) == 0:
        request["reason"] = "attempt_deadline_exceeded"
        return False
    is_web = is_web_slot(request["sn"], request["platform"])
    # Web lanes are per execution unit: one run legitimately holds several
    # lanes at once, and each case must fence only its own lane claim.
    keys = [execution_resource_key(request["sn"], request["run_id"],
                                   request["execution_unit_id"], is_web)]
    if account_id:
        keys.append("account:" + request["project_id"] + ":" + account_id)
    domains = db.query(ResourceDomain).filter_by(project_id=request["project_id"], env=request["env"], enabled=1).all()
    keys += ["domain:" + row.domain_id for row in domains if (not row.app_id or row.app_id == request["app_id"])
        and (not row.account_ids or account_id in row.account_ids)]
    from mino_nexus.records.write_state import blocking_actions, case_attempt_scopes
    ledger = blocking_actions(run.payload, sn=request["sn"],
                              case_id=str(request.get("case_id") or ""),
                              execution_unit_id=str(request.get("execution_unit_id") or ""),
                              web=is_web,
                              attempt_scopes=case_attempt_scopes(run.payload))
    if ledger:
        info = holder_reason(db, request["run_id"], request["sn"])
        return deny_claim("resource_isolated", info.get("reason_code") or "write_safety_isolated",
                          retryable=False, wait_condition="写安全复核完成后可解除隔离",
                          **_without_code(info))
    for old in db.query(DeviceResourceLease).filter_by(sn=request["sn"]).all():
        if old.run_id == request["run_id"]:
            continue
        if is_web:
            # Web lanes are independent browser units governed by the lane pool
            # (DeviceReservation). An SN-level lease or another run's isolated
            # attempt must not fence this lane; only finished holders are reaped.
            if not protected(old.run_id, db=db, sn=str(old.sn or "")) and _lease_holder_terminal(db, old.run_id):
                db.delete(old)
            continue
        isolated = protected(old.run_id, db=db, sn=str(old.sn or ""))
        if not isolated and _lease_holder_terminal(db, old.run_id):
            # A finished run's lease was never settled. It cannot clear itself and
            # would block this SN forever, so drop only provably terminal holders.
            db.delete(old)
            continue
        info = holder_reason(db, old.run_id, str(old.sn or ""))
        code = info.get("reason_code") or ("write_safety_isolated" if isolated else "resource_device_lease_held")
        return deny_claim("resource_busy", code, holder_isolated=isolated, sn=str(old.sn or ""),
                          package_id=str(old.package_id or ""), retryable=False,
                          wait_condition=("写安全复核完成后可解除隔离" if isolated else "持有任务结束或释放后重试"),
                          **_without_code(info))
    rows = {key: db.get(ExecutionResource, key) for key in keys}
    if is_web:
        # Runs started before per-case keys hold one run-wide row. Move only
        # the same attempt; another case in the run must not inherit it.
        legacy_key = "device:" + request["sn"] + ":" + request["run_id"]
        if legacy_key not in rows:
            legacy = db.get(ExecutionResource, legacy_key)
            if legacy is not None and legacy.state != "released" and _same_attempt(legacy, request):
                db.delete(legacy)
    for row in rows.values():
        if row and row.state != "released" and (not _same_attempt(row, request)
                or row.state != "held" or row.expires_at <= time.time()):
            expired = row.expires_at <= time.time()
            isolated = row.state != "held" or expired
            info = holder_reason(db, row.run_id, row.sn)
            if isolated:
                code = info.get("reason_code") or ("resource_lease_expired" if expired else "resource_state_isolated")
                coarse = "resource_isolated"
            else:
                code = info.get("reason_code") or "resource_held_by_other_attempt"
                coarse = "resource_busy"
            return deny_claim(coarse, code, resource_key=row.resource_key, state=row.state,
                              epoch=row.epoch, **_without_code(info))
    # One run can claim several accounts for different slots/platforms. Preserve
    # epochs for resources not touched by this claim instead of replacing the map.
    epochs = dict(request.get("resource_epochs") or {})
    for key in keys:
        old = rows[key]
        epoch = old.epoch if old and old.state == "held" else (old.epoch + 1 if old else 1)
        epochs[key] = epoch
        db.merge(ExecutionResource(resource_key=key, project_id=request["project_id"], owner_user_id=request["owner"],
            run_id=request["run_id"], execution_unit_id=request["execution_unit_id"], attempt_id=request["attempt_id"],
            sn=request["sn"], epoch=epoch, expires_at=time.time() + TTL, state="held",
            detail={"account_id": account_id, "package": request["package"]}))
    existing = db.query(DeviceResourceLease).filter_by(sn=request["sn"], package_id=request["package"], run_id=request["run_id"]).first()
    if existing is None:
        existing = DeviceResourceLease(sn=request["sn"], package_id=request["package"], run_id=request["run_id"],
            project_id=request["project_id"], case_id=request["case_id"], platform=request["platform"],
            leased_at=datetime.now(timezone.utc).isoformat())
        db.add(existing)
    existing.expires_at = datetime.fromtimestamp(time.time() + TTL, timezone.utc).isoformat()
    request["resource_epochs"] = epochs
    request["claimed"] = True
    request["reason"] = ""
    request["reason_code"] = ""
    request["reason_detail"] = {}
    return True
