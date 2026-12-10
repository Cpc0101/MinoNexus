"""Fixed-build Scout updates; hold only new admissions, never existing steps."""
from __future__ import annotations

import asyncio
import inspect
import time
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import text

from mino_nexus.core.database import session_scope
from mino_nexus.core import protocol as P
from mino_nexus.models.scout_update import ScoutUpdate


TERMINAL = {"succeeded", "failed", "rolled_back", "cancelled", "expired"}


def public(row):
    return {"operation_id": row.operation_id, "node_id": row.node_id,
            "state": row.state, "status": row.state, "params": row.params,
            "result": row.result, "created_at": row.created_at,
            "deadline": row.deadline, "dispatched_at": row.dispatched_at,
            "update_hold": row.slot is not None,
            "running_version_verified": row.state == "succeeded"}


def diagnostic_fields(row):
    return {key: value for key, value in (row.result or {}).items()
            if key in {"last_idle_observation", "last_submit_observation"}}


def hold(db, node_id):
    row = db.query(ScoutUpdate).filter_by(slot=node_id).first()
    # The caller holds BEGIN IMMEDIATE: timeout, cancellation and install compete
    # for the same durable row. Never expire an already dispatched operation.
    if (row and row.state == "waiting_idle" and row.dispatched_at is None
            and row.deadline <= time.time()):
        row.state, row.slot = "expired", None
        submit_obs = (row.result or {}).get("last_submit_observation") or {}
        outcome = submit_obs.get("outcome")
        code, reason = {
            "not_attempted": ("idle_expired_before_submit", "等待空闲超过截止时间，确认尚未尝试派发"),
            "rejected_busy": ("idle_expired_after_busy", "等待空闲超过截止时间；曾提交但 Scout 明确以 busy 拒绝"),
        }.get(outcome, ("idle_expired_history_unknown", "等待空闲超过截止时间；历史派发尝试证据不足"))
        busy_detail = (submit_obs.get("busy_reason") or {}).get("reason")
        if outcome == "rejected_busy" and isinstance(busy_detail, str) and busy_detail.strip():
            reason = f"{reason}（{busy_detail.strip()[:200]}）"
        row.result = {**diagnostic_fields(row), "reason_code": code, "reason": reason}
        db.flush()
        return None
    return row


def check_admission(db, node_ids, *, task_id=""):
    for nid in sorted(set(node_ids)):
        row = hold(db, nid)
        if row:
            raise HTTPException(409, {"reason_code": "blocked_by_update",
                "operation_id": row.operation_id, "node_id": nid,
                "task_id": task_id, "message": "节点更新门禁生效，请查询原更新操作"})


def _supports(node):
    return bool(node and node.alive and any(c.get("id") == "node.update" and
        c.get("contract_version") == 1 for c in (node.runtime_capabilities or [])))


def request(node_id, owner, opid, params, *, resume_expired_deadline=None):
    if resume_expired_deadline is not None:
        return _resume_expired(node_id, owner, opid, params, resume_expired_deadline)
    # A Nexus hold blocks new work, not lookup of an existing idempotent request.
    with session_scope() as db:
        previous = db.get(ScoutUpdate, opid)
        if previous:
            if (previous.node_id, previous.owner_user_id, previous.params) != (node_id, owner, params):
                raise HTTPException(409, "operation_id 已用于不同目标或参数")
            return public(previous)
    return _request_new(node_id, owner, opid, params)


def _resume_expired(node_id, owner, opid, params, expected_deadline):
    from mino_nexus.resources.node_registry import get_registry
    live = get_registry().get_node(node_id)
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutUpdate, opid)
        if not row or row.node_id != node_id or row.owner_user_id != owner:
            raise HTTPException(404, "没有这个账号和节点的更新操作")
        if row.params != params:
            raise HTTPException(409, "恢复必须保留原操作的全部参数")
        # The observed deadline is a compare-and-swap token. Replaying a recovery
        # must not renew the idle window again, including after a second expiry.
        if row.deadline != expected_deadline:
            return public(row)
        if row.state != "expired" or row.dispatched_at is not None or row.slot is not None:
            raise HTTPException(409, "仅可恢复已过期且确认未派发的原操作")
        if ((row.result or {}).get("last_submit_observation") or {}).get("outcome") != "not_attempted":
            raise HTTPException(409, {"reason_code": "update_dispatch_history_not_unattempted",
                "message": "恢复需要持久证据确认从未尝试派发；busy 拒绝或未知历史不可续期"})
        if not live or live.owner_user_id != owner:
            raise HTTPException(403, "节点不属于当前执行账号")
        if not _supports(live):
            raise HTTPException(409, {"reason_code": "unsupported", "message": "当前 Scout 未声明固定版本更新合同 v1"})
        check_admission(db, [node_id])
        now = time.time()
        row.result = {**diagnostic_fields(row), "reason": "原操作等待期限已显式续期，尚未重新派发",
                      "resumed_from_deadline": row.deadline, "resumed_at": now}
        row.state, row.slot = "waiting_idle", node_id
        row.deadline = now + params["wait_seconds"]
        db.flush()
        return public(row)


def _request_new(node_id, owner, opid, params):
    from mino_nexus.resources.node_registry import get_registry
    # Registry registration persists to SQLite while holding its own lock. Read
    # the node before acquiring the DB writer, never invert those lock orders.
    live = get_registry().get_node(node_id)
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        previous = db.get(ScoutUpdate, opid)
        if previous:
            if (previous.node_id, previous.owner_user_id, previous.params) != (node_id, owner, params):
                raise HTTPException(409, "operation_id 已用于不同目标或参数")
            return public(previous)
        if not live or live.owner_user_id != owner:
            raise HTTPException(403, "节点不属于当前执行账号")
        if not _supports(live):
            raise HTTPException(409, {"reason_code": "unsupported", "message": "当前 Scout 未声明固定版本更新合同 v1"})
        check_admission(db, [node_id])
        row = ScoutUpdate(operation_id=opid, node_id=node_id, owner_user_id=owner,
            slot=node_id, state="waiting_idle", params=params,
            result={"last_submit_observation": {"outcome": "not_attempted"}},
            created_at=time.time(), deadline=time.time() + params["wait_seconds"])
        db.add(row)
        db.flush()
        return public(row)


def get(node_id, opid="", *, owner_user_id=None, owner=None):
    if owner_user_id is not None and owner is not None and owner_user_id != owner:
        raise HTTPException(404, "没有这个账号的更新操作")
    owner_user_id = owner_user_id if owner_user_id is not None else owner
    from mino_nexus.resources.node_registry import get_registry
    live = get_registry().get_node(node_id)
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        hold(db, node_id)
        if owner_user_id is not None:
            owned_query = db.query(ScoutUpdate).filter_by(node_id=node_id)
            if opid:
                selected = owned_query.filter_by(operation_id=opid).first()
            else:
                selected = next((r for r in owned_query.order_by(ScoutUpdate.created_at.desc(), ScoutUpdate.operation_id).yield_per(100)
                    if r.owner_user_id == owner_user_id), None)
            if selected is None:
                if opid:
                    raise HTTPException(404, "没有这个账号和节点的更新操作")
                return None
            if selected.owner_user_id != owner_user_id:
                raise HTTPException(404, "没有这个账号和节点的更新操作")
            opid = selected.operation_id
        query = db.query(ScoutUpdate).filter_by(node_id=node_id)
        row = query.filter_by(operation_id=opid).first() if opid else query.order_by(ScoutUpdate.created_at.desc()).first()
        if opid and not row:
            raise HTTPException(404, "没有这个节点的更新操作")
        if not row:
            return None
        result = public(row)
        snapshot = SimpleNamespace(node_id=row.node_id, owner_user_id=row.owner_user_id, state=row.state)
    # Lifecycle convergence commits before potentially expensive read-only diagnostics.
    with session_scope() as db:
        result["current_idle_observation"] = idle_observation(db, snapshot, live, source="status_request")
    return result


def cancel(node_id, opid, *, owner=None):
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        hold(db, node_id)
        row = db.get(ScoutUpdate, opid)
        if not row or row.node_id != node_id or (owner is not None and row.owner_user_id != owner):
            raise HTTPException(404, "没有这个更新操作")
        if row.state == "cancelled":
            return public(row)
        if row.state != "waiting_idle":
            raise HTTPException(409, "仅能取消尚未派发的等待操作；安装不能强行终止")
        row.state, row.slot = "cancelled", None
        return public(row)


def occupancy(db, node_id, owner="", *, first_only=False):
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.device_reservation import DeviceReservation
    from mino_nexus.resources.device_admission import _recorded_target, target_is_reserved
    from mino_nexus.models.node_tool_task import NodeToolTask
    reserved = db.query(DeviceReservation.run_id)
    rows = db.query(AppRegressionRun).filter(
        (AppRegressionRun.status == "running") | AppRegressionRun.run_id.in_(reserved))
    items, blocked, hidden = [], False, False
    for run in rows.yield_per(100):
        payload = run.payload or {}
        if any((target_is_reserved(payload, sn) or run.status not in {"running", "queued"})
               and _recorded_target(db, payload, sn).get("node_id") == node_id
               for sn in payload.get("sns") or [payload.get("sn") or run.sn]):
            blocked = True
            if owner and run.owner_user_id == owner:
                if len(items) < 8:
                    items.append({"kind": "task_reservation", "task_id": run.run_id,
                                  "task_status": run.status,
                                  "terminal_retained": run.status not in {"running", "queued"}})
            else:
                hidden = True
            if first_only:
                return {"blocked": True, "owner_visible_items": items,
                        "other_owner_occupancy": hidden, "item_limit": 1, "complete": False}
    # Unknown IDE effects remain blocking until the existing review path resolves them.
    tools = db.query(NodeToolTask).filter_by(node_id=node_id).filter(NodeToolTask.active_slot.is_not(None))
    for task in tools.yield_per(100):
        blocked = True
        if owner and task.owner_user_id == owner:
            if len(items) < 8:
                items.append({"kind": "node_tool_active_slot", "task_id": task.task_id,
                              "task_status": task.state})
        else:
            hidden = True
        if first_only:
            break
    return {"blocked": blocked, "owner_visible_items": items,
            "other_owner_occupancy": hidden, "item_limit": 1 if first_only else 8,
            "complete": not (first_only and blocked)}


def busy(db, node_id):
    return occupancy(db, node_id, first_only=True)["blocked"]


def idle_observation(db, row, live, *, source, first_only=False):
    reasons = []
    if not live or not live.alive:
        reasons.append("node_offline")
    elif live.owner_user_id != row.owner_user_id:
        reasons.append("node_owner_mismatch")
    elif not _supports(live):
        reasons.append("node_update_v1_missing")
    if live and live.draining:
        reasons.append("node_draining")
    try:
        detail = occupancy(db, row.node_id, row.owner_user_id, first_only=first_only)
        if detail["blocked"]:
            reasons.append("persisted_occupancy")
    except Exception as exc:
        reasons.append("occupancy_observation_unavailable")
        detail = {"state": "unknown", "error_type": type(exc).__name__}
    return {"observed_at": time.time(), "source": source, "reason_codes": reasons,
            "occupancy": detail, "heartbeat_at": getattr(live, "last_seen", None),
            "reported_busy": getattr(live, "busy", None),
            "waiting_idle": row.state == "waiting_idle",
            "limits": "Current registry/DB observations, not an atomic snapshot or historical proof; status requests do not establish worker health."}


async def _send(live, action, opid, params=None):
    payload = P.Execute(run_id="", step_idx=-1, sn="", capability_id="node.update",
        params={"action": action, "operation_id": opid, **(params or {})},
        timeout_sec=20, executor_order=["core"], low_level={},
        selected_impl={"executor": "core", "runs_on": "scout",
                       "params_contract": {"version": 1}, "result_contract": {"version": 1}})
    result = live.send(P.MsgType.EXECUTE, payload, timeout=25)
    if inspect.isawaitable(result):
        result = await result
    return (getattr(result, "extra", {}) or {}).get("update")


def _prepare_tick(opid):
    from mino_nexus.resources.node_registry import get_registry
    with session_scope() as db:
        snapshot = db.get(ScoutUpdate, opid)
        node_id = snapshot.node_id if snapshot else ""
    live = get_registry().get_node(node_id) if node_id else None
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutUpdate, opid)
        if not row or row.state in TERMINAL:
            return
        if row.state == "waiting_idle" and hold(db, row.node_id) is None:
            return
        if row.state == "waiting_idle":
            observation = idle_observation(db, row, live, source="maintenance_worker", first_only=True)
            row.result = {**(row.result or {}), "last_idle_observation": observation}
            if observation["reason_codes"]:
                return
        elif not _supports(live) or live.owner_user_id != row.owner_user_id:
            return
        op_params = dict(row.params)
        if row.state == "waiting_idle":
            # This persisted handoff is written BEFORE sending. After a crash only
            # query the original op, never submit an uncertain installation again.
            row.state, row.dispatched_at = "installing", time.time()
            row.result = {**(row.result or {}), "last_submit_observation": {
                "submitted_at": row.dispatched_at, "outcome": "unknown"}}
            action = "submit"
        else:
            action = "status"
    return live, action, op_params


def _persist_tick(opid, action, receipt):
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutUpdate, opid)
        if not row or row.state in TERMINAL:
            return
        state = receipt.get("state")
        if state == "not_found":
            row.state = "needs_operator"
            row.result = {**diagnostic_fields(row), "reason": "执行端没有此操作回执；派发结果未知，不自动重发"}
        elif state == "busy" and action == "submit":
            row.state, row.dispatched_at = "waiting_idle", None
            busy_reason = {key: receipt[key] for key in ("reason_code", "reason")
                           if isinstance(receipt.get(key), str) and receipt[key]}
            raw_blockers = receipt.get("blockers")
            if isinstance(raw_blockers, list) and raw_blockers:
                safe_blockers = []
                for item in raw_blockers[:5]:
                    if isinstance(item, dict):
                        entry = {k: item[k] for k in ("reason_code", "reason", "count")
                                 if item.get(k) not in (None, "")}
                        if entry:
                            safe_blockers.append(entry)
                if safe_blockers:
                    busy_reason["blockers"] = safe_blockers
            row.result = {**receipt, **diagnostic_fields(row), "last_submit_observation": {
                **((row.result or {}).get("last_submit_observation") or {}), "outcome": "rejected_busy",
                "busy_reason": busy_reason or {"reason_code": "scout_busy_reason_unavailable"}}}
        elif state in {"installing", "restarting", "verifying", "needs_operator", "failed", "rolled_back", "succeeded"}:
            # Executor validates loaded build; a file version on disk is insufficient.
            if state == "succeeded" and not (receipt.get("running_build_id") == row.params["build_id"]
                    and receipt.get("running_version_verified") is True):
                row.state, row.result = "needs_operator", {**diagnostic_fields(row), "reason": "运行 build 核验不匹配", "receipt": receipt}
                return
            row.state, row.result = state, {**receipt, **diagnostic_fields(row)}
            if state in TERMINAL:
                row.slot = None


async def tick(opid):
    prepared = await asyncio.to_thread(_prepare_tick, opid)
    if prepared is None:
        return
    live, action, op_params = prepared
    try:
        receipt = await _send(live, action, opid, op_params if action == "submit" else None)
    except Exception:
        return  # last confirmed state survives disconnect; hold remains
    if isinstance(receipt, dict) and receipt.get("operation_id") == opid:
        await asyncio.to_thread(_persist_tick, opid, action, receipt)


def _active_operations():
    with session_scope() as db:
        return [r.operation_id for r in db.query(ScoutUpdate.operation_id).filter(ScoutUpdate.slot.is_not(None))]


async def worker():
    while True:
        try:
            ids = await asyncio.to_thread(_active_operations)
            # Independent nodes must not be serialized behind an offline node.
            for offset in range(0, len(ids), 8):
                await asyncio.gather(*(tick(opid) for opid in ids[offset:offset + 8]))
        except Exception as exc:
            from mino_nexus.core.log import SLog
            SLog.w("ScoutUpdate", type(exc).__name__)
        await asyncio.sleep(2)
