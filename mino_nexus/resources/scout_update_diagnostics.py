"""Owner-scoped observations only; never run maintenance lifecycle or dispatch."""
from __future__ import annotations

import time

from fastapi import HTTPException

from mino_nexus.core.database import session_scope
from mino_nexus.models.device_reservation import DeviceReservation
from mino_nexus.models.node import Node
from mino_nexus.models.node_tool_task import NodeToolTask
from mino_nexus.models.run import AppRegressionRun
from mino_nexus.models.scout_update import ScoutUpdate
from mino_nexus.resources.node_store import node_visible

DETAIL_LIMIT = 100
RESERVATION_LIMIT = 20
TARGET_GROUP_LIMIT = 20


def _detail_owner(owner, sess):
    return bool(sess.get("user_id") and owner == sess["user_id"])


def _occupancy(db, node_id, sess, *, allow_details=True):
    from mino_nexus.resources.device_admission import _recorded_target, target_is_reserved, resource_group, _reservation_in_group
    from mino_nexus.resources.scout_updates import is_timed_out_cancelled_receipt_only
    details, ignored_timed_out, own_count, hidden, found = [], [], 0, False, False
    reserved = db.query(DeviceReservation.run_id)
    runs = db.query(AppRegressionRun).filter(
        (AppRegressionRun.status == "running") | AppRegressionRun.run_id.in_(reserved))
    complete = True
    try:
        for run in runs.order_by(AppRegressionRun.run_id).yield_per(100):
            payload, hit, skipped_timed_out, groups, overflow, group_gaps = run.payload or {}, False, False, set(), False, set()
            for sn in payload.get("sns") or [payload.get("sn") or run.sn]:
                if not (target_is_reserved(payload, sn) or run.status not in {"running", "queued"}):
                    continue
                target = _recorded_target(db, payload, sn)
                if target.get("node_id") != node_id:
                    continue
                if not hit:
                    if is_timed_out_cancelled_receipt_only(db, run, node_id):
                        skipped_timed_out = True
                        if allow_details and _detail_owner(run.owner_user_id, sess) and len(ignored_timed_out) < DETAIL_LIMIT:
                            ignored_timed_out.append({
                                "kind": "timed_out_cancelled_receipt",
                                "run_id": run.run_id,
                                "run_status": run.status,
                                "remediation": "manual_receipt_closure",
                            })
                        break
                    found = True
                    if allow_details and _detail_owner(run.owner_user_id, sess):
                        own_count += 1
                    else:
                        hidden = True
                hit = True
                try:
                    group = resource_group(target)
                except Exception:
                    overflow = True
                    group_gaps.add("resource_group_resolution_failed")
                    continue
                if group not in groups:
                    if len(groups) < TARGET_GROUP_LIMIT:
                        groups.add(group)
                    else:
                        overflow = True
                        group_gaps.add("target_group_limit")
            if skipped_timed_out or not hit:
                continue
            if not allow_details or not _detail_owner(run.owner_user_id, sess):
                continue
            if len(details) >= DETAIL_LIMIT:
                continue
            item = {"kind": "run", "source": "AppRegressionRun/DeviceReservation",
                    "run_id": run.run_id, "run_status": run.status}
            if overflow:
                item["reservation_details_unknown_reasons"] = sorted(group_gaps)
            elif groups:
                count, keys = 0, []
                matches = db.query(DeviceReservation).filter_by(run_id=run.run_id).order_by(DeviceReservation.resource_key)
                for reservation in matches.yield_per(100):
                    if any(_reservation_in_group(reservation.resource_key, group) for group in groups):
                        count += 1
                        if len(keys) < RESERVATION_LIMIT:
                            keys.append(reservation.resource_key)
                item.update(reservation_count=count, reservation_ids=keys, reservations_truncated=count > len(keys))
            details.append(item)
    except Exception:
        complete = False
    try:
        tasks = db.query(NodeToolTask).filter_by(node_id=node_id).filter(NodeToolTask.active_slot.is_not(None))
        for task in tasks.order_by(NodeToolTask.task_id).yield_per(100):
            found = True
            if not allow_details or not _detail_owner(task.owner_user_id, sess):
                hidden = True
                continue
            own_count += 1
            if len(details) < DETAIL_LIMIT:
                details.append({"kind": "node_tool_active_slot", "source": "NodeToolTask.active_slot",
                                "task_id": task.task_id, "operation_id": task.operation_id, "state": task.state})
    except Exception:
        complete = False
    out = {"blocked": found, "complete": complete, "owned_count_complete": complete, "owned_blocker_count": own_count,
           "count_scope": "detail-authorized run/task records, not reservations or hidden occupancy",
           "owned_details_truncated": own_count > len(details), "details": details,
           "hidden_details_present": hidden if hidden or complete else None, "hidden_blocker_count": "not_disclosed"}
    if ignored_timed_out:
        out["ignored_timed_out_receipts"] = ignored_timed_out
    return out


def diagnose(node_id, sess, opid=""):
    from mino_nexus.resources.node_registry import get_registry
    checked_at, live, registry_error = time.time(), None, None
    try:
        live = get_registry().get_node(node_id)
    except Exception:
        registry_error = True
    try:
        with session_scope() as db:
            if registry_error or live is None:
                raise HTTPException(503, {"reason_code": "current_registry_owner_unconfirmed"})
            if not node_visible({"owner_user_id": live.owner_user_id}, sess):
                raise HTTPException(404, "没有这个账号的节点")
            stored = db.get(Node, node_id)
            if stored is None or stored.owner_user_id != sess.get("user_id"):
                raise HTTPException(503, {"reason_code": "current_persisted_owner_unconfirmed"})
            detail_authorized = bool(stored and stored.owner_user_id == sess.get("user_id")
                                     and live.owner_user_id == sess.get("user_id") and live.alive)
            query = db.query(ScoutUpdate).filter_by(node_id=node_id)
            if opid:
                row = query.filter_by(operation_id=opid).first()
            else:
                row = next((r for r in query.order_by(ScoutUpdate.created_at.desc(), ScoutUpdate.operation_id).yield_per(100)
                            if _detail_owner(r.owner_user_id, sess)), None)
            if not row or not _detail_owner(row.owner_user_id, sess):
                raise HTTPException(404, "没有这个账号和节点的更新操作")
            held = db.query(ScoutUpdate).filter_by(slot=node_id).first()
            lifecycle = ("not_waiting_idle" if row.state != "waiting_idle" else
                         "not_current_maintenance_slot" if row.slot != node_id or held is None or held.operation_id != row.operation_id else
                         "waiting_with_dispatch_record_unknown" if row.dispatched_at is not None else
                         "expired_pending_convergence" if row.deadline <= checked_at else "current_wait")
            checks = {}
            def record(name, state, source):
                checks[name] = {"state": state, "source": source}
            record("live_node", "unknown" if registry_error else "pass" if live and live.alive else "blocked", "registry_snapshot")
            record("owner", "unknown" if registry_error else "pass" if live and live.owner_user_id == row.owner_user_id else "blocked", "registry_snapshot/exact_dispatch_owner")
            try:
                supported = bool(live and live.alive and any(c.get("id") == "node.update" and
                    c.get("contract_version") == 1 for c in (live.runtime_capabilities or [])))
                record("node_update_v1", "unknown" if registry_error else "pass" if supported else "blocked", "registry_snapshot")
            except Exception:
                record("node_update_v1", "unknown", "registry_unreadable")
            occupancy = None
            if lifecycle != "current_wait":
                record("not_draining", "not_applicable", lifecycle)
                record("no_occupancy", "not_applicable", lifecycle)
            else:
                try:
                    record("not_draining", "unknown" if live is None else "blocked" if live.draining else "pass", "registry_snapshot")
                except Exception:
                    record("not_draining", "unknown", "registry_unreadable")
                try:
                    occupancy = _occupancy(db, node_id, sess, allow_details=detail_authorized)
                    record("no_occupancy", "blocked" if occupancy["blocked"] else "pass" if occupancy["complete"] else "unknown", "database_snapshot/legacy_busy_predicate")
                except Exception:
                    record("no_occupancy", "unknown", "database_diagnostic_unreadable")
            states = [c["state"] for c in checks.values()]
            return {"operation_id": row.operation_id, "node_id": node_id, "operation_state": row.state,
                "checked_at": checked_at, "checked_at_semantics": "Nexus diagnostic start wall clock, not heartbeat/tick or a joint registry/DB snapshot",
                "state": "not_applicable" if lifecycle in {"not_waiting_idle", "not_current_maintenance_slot"} else
                         "expired_pending_convergence" if lifecycle == "expired_pending_convergence" else
                         "unknown" if lifecycle == "waiting_with_dispatch_record_unknown" else
                         "blocked" if "blocked" in states else "unknown" if "unknown" in states else "no_observed_blocker",
                "lifecycle": {"state": lifecycle, "deadline": row.deadline, "dispatched_at": row.dispatched_at,
                              "has_current_maintenance_slot": bool(row.slot == node_id and held and held.operation_id == row.operation_id)},
                "checks": checks, "occupancy": occupancy,
                "scheduler": {"state": "unknown", "reason": "tick_not_observed"},
                "dispatch_requested": False, "limits": "Current observations do not establish scheduler health or guarantee dispatch."}
    except HTTPException:
        raise
    except Exception:
        # Failure to load authorization/operation cannot expose partial records.
        raise HTTPException(503, {"reason_code": "diagnostic_unavailable"}) from None
