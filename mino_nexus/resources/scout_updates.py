"""Fixed-build Scout updates; hold only new admissions, never existing steps."""
from __future__ import annotations

import asyncio
import inspect
import time
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import text

from mino_nexus.core.bounded_workers import BoundedWorkers
from mino_nexus.core.database import session_scope
from mino_nexus.core import protocol as P
from mino_nexus.models.scout_update import ScoutUpdate


TERMINAL = {"succeeded", "failed", "rolled_back", "cancelled", "expired"}


def _can_fence(row, live):
    baseline = ((row.result or {}).get("last_submit_observation") or {}).get("baseline_process_generation")
    return bool(row.state == "needs_operator" and row.slot == row.node_id and baseline
        and (row.result or {}).get("reason_code") == "update_receipt_not_found"
        and live and live.alive and live.owner_user_id == row.owner_user_id
        and getattr(live, "scout_process_generation", "") == baseline
        and any(c.get("id") == "node.update" and c.get("contract_version") == 1
                and P.SCOUT_UPDATE_FENCE_FEATURE in (c.get("features") or [])
                for c in live.runtime_capabilities or []))


def public(row, live=None):
    can_fence = _can_fence(row, live)
    recovery = ({"required_action": "scout_update_reconcile_unstarted" if can_fence else "repair_original_operation_then_query_status",
                 "operation_id": row.operation_id, "build_id": row.params.get("build_id"),
                 "can_reconcile_unstarted": can_fence,
                 "reason": ("使用同一节点和原 operation_id 核验未开始围栏，不重新安装" if can_fence else
                            "使用原操作的独立 helper 恢复并核验运行版本，再携原 operation_id 查询；不重发更新")}
                if row.state == "needs_operator" else {})
    return {**recovery, "operation_id": row.operation_id, "node_id": row.node_id,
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


def _select_update_row(db, node_id, opid, owner_user_id):
    if owner_user_id is not None:
        owned_query = db.query(ScoutUpdate).filter_by(node_id=node_id)
        if opid:
            selected = owned_query.filter_by(operation_id=opid).first()
        else:
            selected = next((r for r in owned_query.order_by(ScoutUpdate.created_at.desc(), ScoutUpdate.operation_id).yield_per(100)
                if r.owner_user_id == owner_user_id), None)
        if selected is None or selected.owner_user_id != owner_user_id:
            if opid:
                raise HTTPException(404, "没有这个账号和节点的更新操作")
            return None
        opid = selected.operation_id
    query = db.query(ScoutUpdate).filter_by(node_id=node_id)
    row = query.filter_by(operation_id=opid).first() if opid else query.order_by(ScoutUpdate.created_at.desc()).first()
    if opid and not row:
        raise HTTPException(404, "没有这个节点的更新操作")
    return row


def get(node_id, opid="", *, owner_user_id=None, owner=None):
    if owner_user_id is not None and owner is not None and owner_user_id != owner:
        raise HTTPException(404, "没有这个账号的更新操作")
    owner_user_id = owner_user_id if owner_user_id is not None else owner
    from mino_nexus.resources.node_registry import get_registry
    live = get_registry().get_node(node_id)
    needs_expiry = False
    with session_scope() as db:
        active_hold = db.query(ScoutUpdate).filter_by(slot=node_id).first()
        if active_hold and active_hold.state == "waiting_idle" and active_hold.deadline <= time.time():
            needs_expiry = True
        else:
            row = _select_update_row(db, node_id, opid, owner_user_id)
            if not row:
                return None
            result = public(row, live)
            snapshot = SimpleNamespace(node_id=row.node_id, owner_user_id=row.owner_user_id, state=row.state)
    if needs_expiry:
        with session_scope() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            hold(db, node_id)
            row = _select_update_row(db, node_id, opid, owner_user_id)
            if not row:
                return None
            result = public(row, live)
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


def is_timed_out_cancelled_receipt_only(db, run, node_id: str) -> bool:
    """Return True when a cancelled running task only has timed-out Scout receipts on node_id.

    Resource isolation and reservations stay intact until closed via manual receipt
    closure or late receipt recovery, but such stranded receipts must not deadlock
    Scout maintenance upgrades; Scout still enforces local busy checks on submit.
    """
    payload = run.payload if isinstance(run.payload, dict) else {}
    if run.status != "running" or not payload.get("cancel_requested"):
        return False
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.resources.device_admission import _recorded_target
    from mino_nexus.resources.scout_receipt_verification import active as active_verification
    from mino_nexus.resources.scout_record_store import TERMINAL as RECORD_TERMINAL

    rows = db.query(ScoutRecord).filter_by(
        task_id=run.run_id, owner_user_id=run.owner_user_id, node_id=node_id
    ).all()
    open_rows = [row for row in rows if row.status not in RECORD_TERMINAL]
    if not open_rows:
        return False
    if not all(active_verification(row.context).get("state") == "timed_out" for row in open_rows):
        return False
    timed_out_sessions = {row.session_id for row in open_rows}
    for case in payload.get("cases") or []:
        if not isinstance(case, dict):
            continue
        sn = str(case.get("sn") or payload.get("sn") or run.sn or "")
        if _recorded_target(db, payload, sn).get("node_id") != node_id:
            continue
        status = str(case.get("status") or "pending")
        sid = str(case.get("report_run_id") or case.get("session_id") or "")
        if status in {"pending", "queued", "accepted", "running"} and sid not in timed_out_sessions:
            return False
    return True


def occupancy(db, node_id, owner="", *, first_only=False):
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.device_reservation import DeviceReservation
    from mino_nexus.resources.device_admission import _recorded_target, target_is_reserved
    from mino_nexus.models.node_tool_task import NodeToolTask
    reserved = db.query(DeviceReservation.run_id)
    rows = db.query(AppRegressionRun).filter(
        (AppRegressionRun.status == "running") | AppRegressionRun.run_id.in_(reserved))
    items, ignored_timed_out, blocked, hidden = [], [], False, False
    for run in rows.yield_per(100):
        payload = run.payload or {}
        if any((target_is_reserved(payload, sn) or run.status not in {"running", "queued"})
               and _recorded_target(db, payload, sn).get("node_id") == node_id
               for sn in payload.get("sns") or [payload.get("sn") or run.sn]):
            if is_timed_out_cancelled_receipt_only(db, run, node_id):
                if owner and run.owner_user_id == owner and len(ignored_timed_out) < 8:
                    ignored_timed_out.append({
                        "kind": "timed_out_cancelled_receipt",
                        "task_id": run.run_id,
                        "task_status": run.status,
                        "remediation": "manual_receipt_closure",
                    })
                continue
            blocked = True
            if owner and run.owner_user_id == owner:
                if len(items) < 8:
                    items.append({"kind": "task_reservation", "task_id": run.run_id,
                                  "task_status": run.status,
                                  "terminal_retained": run.status not in {"running", "queued"}})
            else:
                hidden = True
            if first_only:
                out = {"blocked": True, "owner_visible_items": items,
                       "other_owner_occupancy": hidden, "item_limit": 1, "complete": False}
                if ignored_timed_out:
                    out["ignored_timed_out_receipts"] = ignored_timed_out
                return out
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
    out = {"blocked": blocked, "owner_visible_items": items,
           "other_owner_occupancy": hidden, "item_limit": 1 if first_only else 8,
           "complete": not (first_only and blocked)}
    if ignored_timed_out:
        out["ignored_timed_out_receipts"] = ignored_timed_out
    return out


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


async def _exchange(live, action, opid, params=None, *, timeout=25):
    payload = P.Execute(run_id="", step_idx=-1, sn="", capability_id="node.update",
        params={"action": action, "operation_id": opid, **(params or {})},
        timeout_sec=min(20, timeout), executor_order=["core"], low_level={},
        selected_impl={"executor": "core", "runs_on": "scout",
                       "params_contract": {"version": 1}, "result_contract": {"version": 1}})
    result = live.send(P.MsgType.EXECUTE, payload, timeout=timeout)
    if inspect.isawaitable(result):
        result = await result
    extra = getattr(result, "extra", {}) or {}
    receipt = extra.get("update")
    if not isinstance(receipt, dict) or receipt.get("operation_id") != opid:
        return None
    # The build comes from the transport RESULT, never the operation's saved JSON.
    identity = extra.get("execution_identity") or {}
    build = identity.get("build") or {}
    observed = ""
    if (getattr(live, "scout_process_generation", "") and getattr(live, "node_connection_generation", "")
            and identity.get("node_id") == live.node_id
            and identity.get("scout_process_generation") == live.scout_process_generation
            and identity.get("node_connection_generation") == live.node_connection_generation
            and build.get("dirty") is False and isinstance(build.get("build_id"), str)):
        observed = build["build_id"]
    return {**receipt, "_loaded_build_id": observed, "_authenticated_node": live.node_id,
            "_authenticated_owner": live.owner_user_id,
            "_authenticated_process_generation": getattr(live, "scout_process_generation", "")}


def _pin_baseline(opid, live, build_id):
    with session_scope(immediate=True) as db:
        row = db.get(ScoutUpdate, opid)
        if (row is None or row.state != "installing" or row.slot != live.node_id
                or row.owner_user_id != live.owner_user_id):
            return
        observation = dict((row.result or {}).get("last_submit_observation") or {})
        observation["baseline_build_id"] = build_id
        row.result = {**(row.result or {}), "last_submit_observation": observation}


# One scan, eight polling phases, plus explicit original-operation recovery.
UPDATE_DB_WORKERS = BoundedWorkers("scout-update-db", 12)


async def _db_phase(fn, *args):
    # Deadline/cancellation stops the coroutine before its next network send.
    # A still-running transaction retains capacity and is tracked by lifespan.
    return await UPDATE_DB_WORKERS.run(fn, *args, timeout=45.0, label="update-phase")


async def _send(live, action, opid, params=None):
    from mino_nexus.resources.node_registry import get_registry
    registry = get_registry()
    if action == "submit":
        # Pin the loaded build in SQLite BEFORE the first update/swap, even if
        # its ACK is lost. A missing baseline cannot later be inferred from a
        # rolled_back response. Older Scouts may still prove forward success.
        try:
            before = await _exchange(live, "status", opid, timeout=3)
        except Exception:
            before = None
        if (before and before.get("state") == "not_found" and before["_loaded_build_id"]
                and registry.get_node(live.node_id) is live):
            await _db_phase(_with_live_reply, live, _pin_baseline, opid, live, before["_loaded_build_id"])
    if registry.get_node(live.node_id) is not live:
        return None
    receipt = await _exchange(live, action, opid, params)
    return receipt if registry.get_node(live.node_id) is live else None


def _prepare_tick(opid):
    from mino_nexus.resources.node_registry import get_registry
    with session_scope() as db:
        snapshot = db.get(ScoutUpdate, opid)
        if not snapshot or snapshot.state in TERMINAL:
            return
        node_id = snapshot.node_id
        live = get_registry().get_node(node_id) if node_id else None
        if snapshot.state != "waiting_idle" and (not _supports(live) or live.owner_user_id != snapshot.owner_user_id):
            return
        if snapshot.state == "waiting_idle" and snapshot.deadline > time.time():
            probe_obs = idle_observation(db, snapshot, live, source="maintenance_worker", first_only=True)
            prev_obs = (snapshot.result or {}).get("last_idle_observation") or {}
            if (probe_obs["reason_codes"]
                    and prev_obs.get("reason_codes") == probe_obs["reason_codes"]
                    and time.time() - float(prev_obs.get("observed_at") or 0) < 15.0):
                return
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
            live_pg = getattr(live, "scout_process_generation", "") or ""
            obs = {"submitted_at": row.dispatched_at, "outcome": "unknown"}
            if live_pg:
                obs["baseline_process_generation"] = live_pg
            row.result = {**(row.result or {}), "last_submit_observation": obs}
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
        loaded = receipt.get("_loaded_build_id")
        origin = (receipt.get("_authenticated_node"), receipt.get("_authenticated_owner"))
        live_pg = receipt.get("_authenticated_process_generation") or ""
        receipt = {k: v for k, v in receipt.items()
                   if k not in {"_loaded_build_id", "_authenticated_node", "_authenticated_owner", "_authenticated_process_generation"}}
        if receipt.get("build_id") and receipt["build_id"] != row.params["build_id"]:
            row.state, row.result = "needs_operator", {**diagnostic_fields(row), "reason": "原操作目标 build 不匹配"}
            return
        if state == "not_found":
            row.state = "needs_operator"
            row.result = {**diagnostic_fields(row), "reason_code": "update_receipt_not_found", "reason": "执行端没有此操作回执；派发结果未知，不自动重发"}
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
            if state in TERMINAL:
                # The helper certifies the swap; the *current* authenticated
                # Scout must independently report the same clean loaded build.
                target = row.params.get("build_id")
                submit_obs = (row.result or {}).get("last_submit_observation") or {}
                baseline = submit_obs.get("baseline_build_id")
                baseline_pg = submit_obs.get("baseline_process_generation") or ""
                if state == "failed":
                    phase = receipt.get("phase")
                    fenced_launch = (loaded and receipt.get("execution_started") == "no"
                                     and phase == "helper_launch_fenced")
                    fenced_unstarted = (loaded and receipt.get("execution_started") == "no"
                                        and phase == "unstarted_fenced"
                                        and bool(baseline_pg) and live_pg == baseline_pg
                                        and loaded == receipt.get("previous_build_id")
                                        and (not baseline or loaded == baseline))
                    proven = fenced_launch or fenced_unstarted
                else:
                    expected = baseline if state == "rolled_back" else target
                    proven = (expected and loaded == expected == receipt.get("running_build_id")
                              and receipt.get("running_version_verified") is True
                              and (state != "rolled_back" or receipt.get("previous_build_id") == baseline))
                if not (origin == (row.node_id, row.owner_user_id) and target
                        and receipt.get("build_id") == target and proven):
                    row.state, row.result = "needs_operator", {**diagnostic_fields(row),
                        "reason": "目标、派发前基线、当前运行 build 或助手终态证明不足", "receipt": receipt}
                    return
            row.state, row.result = state, {**receipt, **diagnostic_fields(row)}
            if state in TERMINAL:
                row.slot = None


def _with_live_reply(live, persist, *args):
    from mino_nexus.core.callback_scope import bind_callback_scope
    from mino_nexus.resources.node_registry import get_registry

    registry = get_registry()
    deadline = time.monotonic() + 5
    def scope():
        return registry.callback_scope(node_id=live.node_id, send=live.send,
            owner_user_id=live.owner_user_id, connection_generation=live.node_connection_generation,
            process_generation=live.scout_process_generation, revoked=lambda: False, deadline=deadline)
    try:
        # Recheck and hold the socket generation across the database commit.
        with bind_callback_scope(scope):
            persist(*args)
    except PermissionError:
        pass  # Displaced connection or expired fence; a fresh status must reconcile.


def _persist_reply(live, opid, action, receipt):
    _with_live_reply(live, _persist_tick, opid, action, receipt)


async def tick(opid):
    prepared = await _db_phase(_prepare_tick, opid)
    if prepared is None:
        return
    live, action, op_params = prepared
    try:
        receipt = await _send(live, action, opid, op_params if action == "submit" else None)
    except Exception:
        return  # last confirmed state survives disconnect; hold remains
    if isinstance(receipt, dict) and receipt.get("operation_id") == opid:
        await _db_phase(_persist_reply, live, opid, action, receipt)


async def reconcile_operator_receipt(node_id, opid, owner):
    # Status is never submit/cancel. Never release a hold merely because the
    # Scout rebooted, looks idle, or has lost the original operation directory.
    from mino_nexus.resources.node_registry import get_registry
    live = get_registry().get_node(node_id)
    if not _supports(live) or live.owner_user_id != owner:
        return
    try:
        receipt = await _send(live, "status", opid)
    except Exception:
        return
    if isinstance(receipt, dict) and receipt.get("operation_id") == opid:
        await _db_phase(_persist_reply, live, opid, "status", receipt)


async def reconcile_unstarted(node_id, opid, owner):
    """Audited recovery for an interrupted pre-send handoff (not_found).

    Requires the exact same authenticated Scout process generation pinned before
    submit, then asks Scout to write a terminal unstarted_fenced tombstone under
    install.lock so any delayed submit can never execute.
    """
    from mino_nexus.resources.node_registry import get_registry
    registry = get_registry()
    live = registry.get_node(node_id)
    result, params = await _db_phase(_fence_parameters, live, node_id, opid, owner)
    if result is not None:
        return result
    receipt = await _send(live, "fence_unstarted", opid, params)
    if not isinstance(receipt, dict) or receipt.get("operation_id") != opid:
        raise HTTPException(502, "节点未返回有效的未开始围栏回执，门禁保持生效")
    await _db_phase(_persist_reply, live, opid, "fence_unstarted", receipt)
    return await _db_phase(lambda: get(node_id, opid, owner_user_id=owner))


def _fence_parameters(live, node_id, opid, owner):
    with session_scope() as db:
        row = db.get(ScoutUpdate, opid)
        if not row or row.node_id != node_id or row.owner_user_id != owner:
            raise HTTPException(404, "没有这个账号和节点的更新操作")
        if row.state in TERMINAL:
            return public(row), None
        if not _can_fence(row, live):
            raise HTTPException(409, "须由原进程明确报告无回执且支持未开始围栏；不能凭离线、超时或版本变化解锁")
        identity = {k: row.params[k] for k in ("build_id", "release_tag", "action", "rollback_of")}
        return None, {"original_params": identity, "build_id": identity["build_id"],
                  "baseline_process_generation": live.scout_process_generation}


def _eligible_ids(db):
    return db.query(ScoutUpdate.operation_id).filter(
        ScoutUpdate.slot.is_not(None), ScoutUpdate.state != "needs_operator")


def _sweep_end():
    with session_scope() as db:
        row = _eligible_ids(db).order_by(ScoutUpdate.operation_id.desc()).first()
        return row.operation_id if row else None


def _active_operations(after=None, through=None, limit=None):
    with session_scope() as db:
        query = _eligible_ids(db)
        if after is not None:
            query = query.filter(ScoutUpdate.operation_id > after)
        if through is not None:
            query = query.filter(ScoutUpdate.operation_id <= through)
        query = query.order_by(ScoutUpdate.operation_id)
        if limit is not None:
            query = query.limit(limit)
        return [r.operation_id for r in query]


_UPDATE_CONCURRENCY = 8
_UPDATE_POLL_SECONDS = 2


async def worker():
    inflight = {}

    async def run_one(opid):
        try:
            await tick(opid)
        except Exception as exc:
            from mino_nexus.core.log import SLog
            SLog.w("ScoutUpdate", f"tick failed: {type(exc).__name__}")

    try:
        while True:
            try:
                end = await _db_phase(_sweep_end)
                after = None
                while end is not None and after != end:
                    if len(inflight) == _UPDATE_CONCURRENCY:
                        await asyncio.wait(inflight.values(), return_when=asyncio.FIRST_COMPLETED)
                    inflight = {key: job for key, job in inflight.items() if not job.done()}
                    # Keyset order advances even past inflight nodes. An idle
                    # prefix never monopolizes slots; only this page is loaded.
                    ids = await _db_phase(_active_operations, after, end, _UPDATE_CONCURRENCY - len(inflight))
                    if not ids:
                        break
                    for opid in ids:
                        if opid not in inflight:
                            inflight[opid] = asyncio.create_task(run_one(opid))
                    after = ids[-1]
            except Exception as exc:
                from mino_nexus.core.log import SLog
                SLog.w("ScoutUpdate", type(exc).__name__)
            await asyncio.sleep(_UPDATE_POLL_SECONDS)
    finally:
        for job in inflight.values():
            job.cancel()
        await asyncio.gather(*inflight.values(), return_exceptions=True)
