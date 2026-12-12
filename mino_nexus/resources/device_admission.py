"""SQLite-backed resource admission; UI checks are informative, not locks."""
from __future__ import annotations

import os
import time

from mino_nexus.models.device_reservation import DeviceReservation
from mino_nexus.resources.queue_deadline import QUEUE_TIMEOUT, deadline_at, expired, mark_expired, start_wait


class ResourceBusy(ValueError):
    """Structured admission refusal.

    ``reason_code``/``capacity`` travel with the exception so the API can return
    the exact conflict instead of overwriting it with a generic ``resource_busy``.
    """
    def __init__(self, sn: str, run_id: str, *, reason_code: str = "",
                 retryable: bool = True, retry_after_sec: int | None = 15,
                 wait_condition: str = "持有资源的任务结束或释放后重试",
                 conflict_key: str = "", capacity: dict | None = None):
        super().__init__("设备或共享桌面繁忙，请等待当前任务结束")
        self.sn, self.busy_task_id = sn, run_id
        self.reason_code = str(reason_code or "resource_busy")
        self.retryable = bool(retryable)
        self.retry_after_sec = retry_after_sec
        self.wait_condition = str(wait_condition or "")
        self.conflict_key = str(conflict_key or sn or "")
        self.capacity = dict(capacity or {})


def resource_group(row: dict, *, headless=True) -> str:
    """Return the one admission group for a target.

    ``headless`` is retained in the public call shape for compatibility, but it
    never changes grouping. Web run/debug/headed/headless share one SN pool.
    """
    sn, platform = str(row.get("sn") or ""), str(row.get("platform") or row.get("type") or "")
    node = str(row.get("node_id") or row.get("current_scout_id") or "")
    if platform in ("mac", "win"):
        from mino_nexus.core.platform_contract import native_sn
        if sn != native_sn(platform, node):
            raise ValueError("native_identity_conflict")
        # Device identities change; host desktop contention never splits.
        return f"desktop:{node}:console"
    if platform in {"desktop", "mac", "win"}:
        return f"desktop:{node}:console"
    if platform == "api":
        if sn != f"api{node}":
            raise ValueError("api_identity_conflict")
        return f"api:{node}"
    return f"web:{sn}" if platform == "web" else f"device:{sn}"


def _recorded_target(db, payload: dict, sn: str) -> dict:
    from mino_nexus.models.device import Device
    row = dict((payload.get("device_targets") or {}).get(sn) or {})
    stored = db.get(Device, sn) if sn else None
    row.setdefault("sn", sn)
    if not row.get("platform"):
        row["platform"] = (payload.get("platforms_by_sn") or {}).get(sn) or (stored.platform if stored else payload.get("platform"))
    if not row.get("node_id"):
        row["node_id"] = stored.node_id if stored else ""
    if not row["node_id"] and row.get("platform") in {"desktop", "mac", "win"} and str(sn).startswith(("desktop:", "mac:", "win:")):
        row["node_id"] = str(sn).split(":")[1]
    return row


def _run_lane_limit() -> int:
    """Largest number of shared Web lanes one run may reserve."""
    from mino_nexus.core.slots import (
        MAX_WEB_PLAYWRIGHT_PARALLEL_LANES,
        MIN_WEB_PLAYWRIGHT_PARALLEL_LANES,
    )

    raw = str(os.environ.get("MINO_WEB_RUN_MAX_LANES", "") or "").strip()
    try:
        value = int(raw) if raw else 8
    except ValueError:
        value = 8
    return max(MIN_WEB_PLAYWRIGHT_PARALLEL_LANES,
               min(MAX_WEB_PLAYWRIGHT_PARALLEL_LANES, value))


def _web_lane_demand(db, group: str, legacy_ids: set[str]) -> int:
    """Lane count held by the given runs, not the number of runs.

    A single run may reserve several lanes for parallel cases. Runs without a
    reservation row still count as one lane so a just-created run cannot be
    over-admitted before its rows commit.
    """
    rows = db.query(DeviceReservation).filter(
        DeviceReservation.resource_key.startswith(group + ":lane:", autoescape=True)).all()
    per_run: dict[str, int] = {}
    for row in rows:
        if row.run_id:
            per_run[row.run_id] = per_run.get(row.run_id, 0) + 1
    return sum(max(1, per_run.get(rid, 0)) for rid in legacy_ids)


def _web_pool_context(db, sn: str, legacy_ids: set[str]) -> tuple[dict, int]:
    """Combine Nexus reservations with lanes claimed outside Nexus.

    Scout reports both aggregate lane counts and the run ID on each claimed
    lane. Union the two ID sets so a formal reservation that has not reached
    Scout still counts, while the same run observed by both sides counts once.
    """
    from mino_nexus.core.slots import web_lane_snapshot
    from mino_nexus.resources.node_registry import get_registry

    group = f"web:{sn}"
    demand = _web_lane_demand(db, group, legacy_ids)
    node, _ = get_registry().resolve(sn)
    workloads = list(node.device_workload or []) if node else []
    capacity = next((item for item in workloads
                     if item.sn == sn and item.lanes_total is not None), None)
    pool = web_lane_snapshot(capacity, fallback_active=demand)
    if not pool["reported"]:
        # Without a heartbeat, Nexus reservations are the only trustworthy
        # evidence. fallback_active already equals this count, so subtracting
        # the overlap again would turn one run into two.
        return pool, demand
    from collections import Counter
    reported = Counter(str(item.run_id) for item in workloads
                       if item.sn == sn and item.run_id
                       and item.capability_id.startswith("web.lane.")
                       and item.capability_id != "web.lane.capacity")
    if not reported:
        # Older heartbeats identify jobs, not individual claims. Count each
        # named run once and retain anonymous aggregate occupancy below.
        reported.update({str(item.run_id): 1 for item in workloads
                         if item.sn == sn and item.run_id})
    reservations = db.query(DeviceReservation).filter(
        DeviceReservation.resource_key.startswith(group + ":lane:", autoescape=True)).all()
    reserved = Counter(row.run_id for row in reservations if row.run_id)
    for rid in legacy_ids:
        reserved[rid] = max(1, reserved[rid])
    anonymous = max(0, int(pool["active"]) - sum(reported.values()))
    committed = anonymous + sum(max(reserved[rid], reported[rid])
                                for rid in reserved.keys() | reported.keys())
    return pool, committed


def target_is_reserved(doc: dict, sn: str) -> bool:
    queue = doc.get("resource_queue")
    if not isinstance(queue, dict):
        return True
    return any(entry["state"] == "reserved" and
               (sn == (entry.get("bundle_claim") or {}).get("sn") if entry.get("mode") == "bundle" else sn in entry["sns"])
               for entry in queue.values())


def bundle_group_for(doc, sn):
    return next((group for group, entry in (doc.get("resource_queue") or {}).items()
                 if entry.get("mode") == "bundle" and sn in entry["sns"]), "")


def dynamic_account_capable(node):
    from mino_nexus.core.protocol import SCRIPT_DYNAMIC_ACCOUNT_FEATURE, SCRIPT_STORE_FEATURE
    required = {SCRIPT_DYNAMIC_ACCOUNT_FEATURE, SCRIPT_STORE_FEATURE}
    return getattr(node, "record_api_version", 0) == 1 and any(
        isinstance(cap, dict) and cap.get("id") == "case.execution"
        and cap.get("contract_version") == 1 and isinstance(cap.get("features"), list)
        and all(feature in cap["features"] for feature in required)
        for cap in (getattr(node, "runtime_capabilities", None) or []))


def public_waits(doc: dict) -> list[dict]:
    if doc.get("status") not in {"running", "queued"} or doc.get("cancel_requested"):
        return []
    return [{"sns": entry["sns"], "reason_code": entry["reason_code"],
             "queued_at": entry["queued_at"], "queue_deadline_at": deadline_at(doc, entry),
             "blockers": entry.get("blockers") or []}
            for entry in (doc.get("resource_queue") or {}).values() if entry["state"] == "waiting"]


def public_dispatch_waits(doc: dict) -> list[dict]:
    if doc.get("status") not in {"running", "queued"}:
        return []
    by_device: dict[str, str] = {}
    verification = []
    for case in doc.get("cases") or []:
        wait = case.get("scout_admission_wait") or {}
        if not wait.get("reason_code"):
            continue
        if wait.get("verification_state"):
            verification.append({"sns": [case["sn"]], "stage": "scout_admission",
                **{key: wait[key] for key in ("reason_code", "verification_state", "verification_reason",
                    "verification_started_at", "verification_deadline_at", "attempt_id", "session_id", "node_id") if key in wait}})
        elif not doc.get("cancel_requested") and case.get("status") in {"pending", "queued", "running"}:
            by_device[case["sn"]] = wait["reason_code"]
    return [*verification, *({"sns": [sn], "reason_code": reason, "stage": "scout_admission"}
                             for sn, reason in by_device.items())]


def public_account_waits(doc: dict) -> list[dict]:
    if doc.get("status") not in {"running", "queued"} or doc.get("cancel_requested"):
        return []
    by_device = {case["sn"]: case["account_admission_wait"] for case in doc.get("cases") or []
                 if case.get("status") == "pending" and case.get("account_admission_wait")}
    return [{"sns": [sn], "reason_code": reason, "stage": "account_admission"} for sn, reason in by_device.items()]


def only_resource_waits(doc: dict, waits: list[dict]) -> bool:
    nexus_wait = {sn for entry in waits if not entry.get("stage") for sn in entry["sns"]}
    open_cases = [case for case in doc.get("cases") or []
                  if (case.get("status") or "pending") in {"pending", "queued", "running"}]
    return bool(waits and open_cases and all(
        case.get("sn") in nexus_wait or case.get("scout_admission_wait") or case.get("account_admission_wait")
        for case in open_cases))


def busy_for(row: dict, *, headless=True) -> str:
    from mino_nexus.core.database import session_scope
    group = resource_group(row, headless=headless)
    from mino_nexus.models.run import AppRegressionRun
    with session_scope() as db:
        if group.startswith("web:"):
            reservations = db.query(DeviceReservation).filter(DeviceReservation.resource_key.startswith(group + ":lane:", autoescape=True)).all()
        else:
            found = db.get(DeviceReservation, group)
            reservations = [found] if found else []
        owners = {r.run_id for r in reservations}
        # Historical tasks without reservation rows remain visible as busy.
        for run in db.query(AppRegressionRun).filter(AppRegressionRun.status.in_(("running", "queued"))):
            payload = run.payload if isinstance(run.payload, dict) else {}
            for sn in payload.get("sns") or [payload.get("sn") or run.sn]:
                if not target_is_reserved(payload, sn):
                    continue
                target = _recorded_target(db, payload, sn)
                if resource_group(target, headless=payload.get("playwright_headless", True)) == group:
                    owners.add(run.run_id)
                    break
        if group.startswith("web:"):
            pool, committed = _web_pool_context(db, group.removeprefix("web:"), owners)
            if pool["free"] == 0 or committed >= pool["usable"]:
                return next(iter(owners), "") or f"web-lane-full:{group.removeprefix('web:')}"
            return ""
        if owners:
            return min(owners)
        from mino_nexus.models.execution_resource import ExecutionResource
        fence = db.get(ExecutionResource, "device:" + str(row.get("sn") or ""))
        return fence.run_id if fence and fence.state != "released" else ""


def _reservation_in_group(key: str, group: str) -> bool:
    return key == group or (group.startswith("web:") and
        (key.startswith(group + ":lane:") or key.startswith(group + ":v5-queue:")))


def reap_terminal_reservations(db, *, keep_run_id: str = "") -> int:
    """Drop lane/device reservations whose holder can no longer release them.

    A task that exits without settling leaves its reservation behind, and every
    later admission counts it as an occupied lane forever. Reap only holders that
    are provably gone: no run row at all, or a terminal status. Live/queued runs
    keep their rows, and any holder with an unresolved write or an isolated
    resource keeps them as well; that protection is why this must never widen to
    the whole node.
    """
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.records.write_state import protected
    removed = 0
    from sqlalchemy import or_
    # Filter before ORM payload decoding while the caller owns the SQLite writer.
    candidates = db.query(DeviceReservation).outerjoin(
        AppRegressionRun, AppRegressionRun.run_id == DeviceReservation.run_id).filter(
        or_(AppRegressionRun.run_id.is_(None), AppRegressionRun.status.is_(None),
            AppRegressionRun.status.notin_(("running", "queued"))))
    if keep_run_id:
        candidates = candidates.filter(DeviceReservation.run_id != keep_run_id)
    for row in candidates.all():
        try:
            if protected(row.run_id, db=db) and not row.resource_key.startswith("web:"):
                # A terminal Web run's lane token is pool capacity, not evidence.
                # The unknown write stays fenced by its ExecutionResource row and
                # Scout's quarantined lane count; keeping the token would leak a
                # lane forever and block unrelated tasks on the same Scout.
                continue
        except Exception:
            continue
        db.delete(row)
        removed += 1
    return removed


def admit_in_transaction(db, doc: dict) -> None:
    """Caller holds BEGIN IMMEDIATE and persists the run in the same transaction."""
    from mino_nexus.models.run import AppRegressionRun
    rid = str(doc["run_id"])
    if doc.get("status") not in ("running", "queued"):
        from mino_nexus.records.write_state import unresolved
        pending = unresolved(doc)
        from mino_nexus.models.execution_resource import ExecutionResource
        pending += [{"sn": row.sn} for row in db.query(ExecutionResource).filter_by(run_id=rid).all()
                    if row.state == "isolated" or (row.state == "held" and row.expires_at <= time.time())]
        # Web lane/queue rows only reserve pool capacity for a live run. Once the
        # run is terminal that capacity must return to the pool; isolation is
        # carried by the ledger and ExecutionResource rows, never by the token.
        for reservation in list(db.query(DeviceReservation).filter_by(run_id=rid).all()):
            if reservation.resource_key.startswith("web:"):
                db.delete(reservation)
        if not pending:
            db.query(DeviceReservation).filter_by(run_id=rid).delete()
            return
        protected_groups = set()
        for action in pending:
            sn = str(action.get("sn") or "")
            if not sn:
                return  # Unknown device identity must retain all physical reservations.
            target = _recorded_target(db, doc, sn)
            if not target.get("platform") or not target.get("node_id"):
                return
            try:
                protected_groups.add(resource_group(target, headless=doc.get("playwright_headless", True)))
            except ValueError:
                return
        for reservation in db.query(DeviceReservation).filter_by(run_id=rid).all():
            if not any(_reservation_in_group(reservation.resource_key, group) for group in protected_groups):
                db.delete(reservation)
        return
    previous = db.get(AppRegressionRun, rid)
    if previous is not None:
        return
    # Terminal holders cannot settle their own rows; stale rows would otherwise
    # inflate lane demand and block every later task on this Scout.
    reap_terminal_reservations(db, keep_run_id=rid)
    targets = {}
    queue = doc.get("resource_queue")
    from mino_nexus.resources.accounts.admission import account_blocker_reason, bundle_head, declared_slots, plan_account_slots
    if queue is not None:
        for index, case in enumerate(doc.get("cases") or []):
            slots, filters = declared_slots(case)
            case["bundle_order"] = index
            if filters:
                case["admission_account_filters"] = filters
            if slots:
                case["admission_account_slots"] = slots
                if "default" in slots:
                    case["admission_account_id"] = slots["default"]
                from mino_nexus.resources.accounts.admission import account_gate
                for aid in slots.values():
                    reason = account_gate(db, doc, {**case, "admission_account_id": aid})
                    if reason == "declared_account_unavailable":
                        raise ValueError(reason)
    assigned = {case.get("sn") or doc.get("sn") for case in doc.get("cases") or []}
    for sn in doc.get("sns") or [doc.get("sn")]:
        if sn and (queue is None or sn in assigned):
            row = _recorded_target(db, doc, sn)
            group = resource_group(row, headless=doc.get("playwright_headless", True))
            targets.setdefault(group, []).append(row)
    doc["allowed_node_ids"] = sorted({t["node_id"] for rows in targets.values() for t in rows})
    from mino_nexus.resources.scout_updates import check_admission, hold
    for group, rows in targets.items():
        sns = [row["sn"] for row in rows]
        dynamic = False
        if queue is not None and any(case.get("sn") in sns and case.get("script_path") for case in doc["cases"]):
            from mino_nexus.resources.node_registry import get_registry
            registry = get_registry()
            dynamic = all(dynamic_account_capable(registry.resolve(sn)[0]) for sn in sns)
        if queue is not None and (dynamic or any(
                case.get("sn") in sns and (case.get("admission_account_slots") or case.get("admission_account_filters"))
                for case in doc["cases"])):
            if "bundle_queue_rank" not in doc:
                from sqlalchemy import text
                rank = db.execute(text("SELECT coalesce(max(json_extract(payload,'$.bundle_queue_rank')),0) "
                                       "FROM app_regression_runs WHERE status IN ('queued','running')")).scalar_one()
                doc["bundle_queue_rank"] = int(rank) + 1
            entry = queue[group] = {"mode": "bundle", "sns": sns, "state": "waiting",
                                    **({"dynamic_account_requeue": True} if dynamic else {})}
            start_wait(doc, entry)
            head = bundle_head(doc, entry)
            _, blockers = plan_account_slots(db, doc, head, respect_queue=False)
            entry.update(reason_code=account_blocker_reason(blockers) or "resource_bundle_queued", blockers=blockers)
            continue
        try:
            if queue is None:
                check_admission(db, [row["node_id"] for row in rows], task_id=rid)
            else:
                updating = next((row for row in rows if hold(db, row["node_id"]) is not None), None)
                if updating:
                    raise ResourceBusy(updating["sn"], "", reason_code="blocked_by_update")
            _reserve_group(db, doc, group, rows[0]["sn"], [row["sn"] for row in rows])
        except ResourceBusy as exc:
            if queue is None:
                raise
            entry = queue[group] = {"sns": sns, "state": "waiting"}
            start_wait(doc, entry)
            set_device_wait(entry, exc.sn, exc.reason_code)
        else:
            if queue is not None:
                queue[group] = {"sns": [row["sn"] for row in rows], "state": "reserved"}
    if queue and all(entry["state"] == "waiting" for entry in queue.values()):
        doc["status"] = "queued"


def _reserve_group(db, doc: dict, group: str, sn: str, sns: list[str], *, one_lane=False, probe=False) -> str:
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.resources.accounts.admission import bundle_account_gate, bundle_head, group_account_wait
    from mino_nexus.resources.run_budget import remaining

    rid = doc["run_id"]
    live = db.query(AppRegressionRun).filter(AppRegressionRun.status.in_(("running", "queued"))).all()
    reserved = {row.run_id for row in db.query(DeviceReservation).all()
                if _reservation_in_group(row.resource_key, group)}
    legacy_ids = reserved - {rid}
    own = (doc.get("resource_queue") or {}).get(group, {})

    def publish(keys):
        if probe:
            return
        if own.get("state") == "waiting" and expired(doc, own):
            raise ResourceBusy(sn, "", reason_code=QUEUE_TIMEOUT, retryable=False)
        for key in keys:
            db.add(DeviceReservation(resource_key=key, run_id=rid))

    reason = "" if one_lane else group_account_wait(db, doc, sns)
    if reason:
        raise ResourceBusy(sn, "", reason_code=reason)
    sequence = (own.get("queued_at", float("inf")), rid)
    for run in live:
        if run.run_id == rid:
            continue
        payload = run.payload or {}
        queue = payload.get("resource_queue")
        if isinstance(queue, dict):
            entry = queue.get(group) or {}
            if (entry.get("state") != "waiting" or payload.get("cancel_requested") or expired(payload, entry)
                    or float(entry.get("not_before") or 0) > time.time()):
                continue
            own_rank, other_rank = doc.get("bundle_queue_rank"), payload.get("bundle_queue_rank")
            earlier = (entry["queued_at"], run.run_id) < sequence
            if one_lane and entry.get("mode") == "bundle" and type(own_rank) is int and type(other_rank) is int:
                # Use the same durable order for both shared-device and shared-account contention.
                earlier = (other_rank, run.run_id) < (own_rank, rid)
            if not earlier:
                continue
            if entry.get("mode") == "bundle":
                if (payload.get("execution_policy") or {}).get("run_wall_budget_sec") and remaining(payload) == 0:
                    continue
                head = bundle_head(payload, entry)
                if not head or target_wait_reason(db, payload, head["sn"]) or bundle_account_gate(db, payload, head):
                    continue
            elif group_account_wait(db, payload, entry["sns"]):
                continue
            raise ResourceBusy(sn, run.run_id, reason_code="device_queue_ahead")
        for other_sn in payload.get("sns") or [payload.get("sn") or run.sn]:
            if resource_group(_recorded_target(db, payload, other_sn),
                              headless=payload.get("playwright_headless", True)) == group:
                legacy_ids.add(run.run_id)
                break
    legacy_id = min(legacy_ids, default="")
    if group.startswith("web:"):
        pool, committed = _web_pool_context(db, sn, legacy_ids)
        limit = int(pool["usable"])
        available = min(int(pool["free"]), max(0, limit - committed))
        cases_on_sn = max(1, sum(1 for case in doc.get("cases") or []
                                 if str(case.get("sn") or "").strip() == sn))
        # Reserve one lane per parallel case, capped by the run limit and
        # by what the shared pool can actually give this run.
        take = min(cases_on_sn, _run_lane_limit(),
                   int((doc.get("execution_policy") or {}).get("max_parallelism") or 64), available)
        if one_lane:
            take = min(take, 1)
        if take < 1:
            raise ResourceBusy(
                sn, legacy_id, reason_code="web_parallel_full",
                retryable=True, retry_after_sec=15,
                wait_condition="等待任一并行 lane 释放后重试",
                conflict_key=group,
                capacity={"resource_class": group, "lanes_total": int(pool["total"]),
                          "lanes_free": int(pool["free"]),
                          "lanes_quarantined": int(pool["quarantined"]),
                          "lanes_in_use": int(pool["active"]),
                          "heartbeat_reported": bool(pool["reported"])})
        occupied = {r.resource_key for r in db.query(DeviceReservation).filter(DeviceReservation.resource_key.startswith(group + ":lane:", autoescape=True))}
        picked = [f"{group}:lane:{i}" for i in range(limit) if f"{group}:lane:{i}" not in occupied][:take]
        if len(picked) < take:
            raise ResourceBusy(
                sn, legacy_id, reason_code="web_parallel_full",
                retryable=True, retry_after_sec=15,
                wait_condition="等待任一并行 lane 释放后重试",
                conflict_key=group,
                capacity={"resource_class": group, "lanes_total": int(pool["total"]),
                          "lanes_free": int(pool["free"]),
                          "lanes_quarantined": int(pool["quarantined"]),
                          "lanes_in_use": int(pool["active"]),
                          "heartbeat_reported": bool(pool["reported"])})
        publish(picked)
        return picked[0]
    from mino_nexus.models.execution_resource import ExecutionResource
    device_resource = db.get(ExecutionResource, "device:" + sn)
    if device_resource and device_resource.run_id != rid and device_resource.state != "released":
        raise ResourceBusy(sn, device_resource.run_id,
                           reason_code=("resource_isolated" if device_resource.state == "isolated"
                                        or device_resource.expires_at <= time.time() else "resource_settlement_pending"))
    if legacy_ids:
        raise ResourceBusy(sn, legacy_id)
    occupied = db.get(DeviceReservation, group)
    if occupied and occupied.run_id != rid:
        raise ResourceBusy(sn, occupied.run_id)
    publish([group])
    return group


def target_wait_reason(db, doc, sn):
    from mino_nexus.resources.node_registry import get_registry
    from mino_nexus.resources.scout_updates import hold
    from mino_nexus.platform.identity import require_user_id
    from mino_nexus.contract.execution.device import is_physical_platform

    target = _recorded_target(db, doc, sn)
    node, _ = get_registry().resolve(sn)
    if node is None or node.node_id != target["node_id"]:
        return "waiting_for_original_scout"
    manifest = node.devices.get(sn)
    if manifest is None or (target.get("platform") in {"desktop", "mac", "win"} and manifest.desktop_state != "ready"):
        return "waiting_for_original_scout"
    if not is_physical_platform(getattr(manifest, "platform", ""), getattr(manifest, "device_kind", "")) and node.owner_user_id != require_user_id():
        return "waiting_for_original_scout"
    return "blocked_by_update" if hold(db, node.node_id) is not None else ""


def set_device_wait(entry, sn, reason):
    entry.update(reason_code=reason, blockers=[{"kind": "device", "sn": sn, "reason_code": reason}])


def claim_waiting_group(db, doc: dict, group: str) -> bool:
    entry = (doc.get("resource_queue") or {}).get(group)
    if not entry or entry["state"] != "waiting" or entry.get("mode") == "bundle":
        return False
    for sn in entry["sns"]:
        reason = target_wait_reason(db, doc, sn)
        if reason:
            set_device_wait(entry, sn, reason)
            return False
    reap_terminal_reservations(db, keep_run_id=doc["run_id"])
    try:
        _reserve_group(db, doc, group, entry["sns"][0], entry["sns"])
    except ResourceBusy as exc:
        if exc.reason_code == QUEUE_TIMEOUT:
            mark_expired(entry)
        else:
            set_device_wait(entry, exc.sn, exc.reason_code)
        return False
    entry.update(state="reserved", reason_code="", blockers=[])
    doc["status"] = "running"
    return True


def reserved_web_lanes(db, run_id: str, sn: str) -> int:
    """Lanes this exact run reserved on one Web SN."""
    return len(db.query(DeviceReservation).filter(
        DeviceReservation.run_id == run_id,
        DeviceReservation.resource_key.like(f"web:{sn}:lane:%")).all())


def reserved_web_lanes_for_run(run_id: str, sn: str) -> int:
    from mino_nexus.core.database import session_scope
    with session_scope() as db:
        return reserved_web_lanes(db, run_id, sn)


def owns_desktop(run_id: str, node_id: str) -> bool:
    from mino_nexus.core.database import session_scope
    with session_scope() as db:
        row = db.get(DeviceReservation, f"desktop:{node_id}:console")
        return bool(row and row.run_id == run_id)
