"""SQLite-backed resource admission; UI checks are informative, not locks."""
from __future__ import annotations

import os

from mino_nexus.models.device_reservation import DeviceReservation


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
                target = _recorded_target(db, payload, sn)
                if resource_group(target, headless=payload.get("playwright_headless", True)) == group:
                    owners.add(run.run_id)
                    break
        if group.startswith("web:"):
            pool, committed = _web_pool_context(db, group.removeprefix("web:"), owners)
            if pool["free"] == 0 or committed >= pool["usable"]:
                return next(iter(owners), "") or f"web-lane-full:{group.removeprefix('web:')}"
            return ""
        return next(iter(owners), "") if owners else ""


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
    for row in db.query(DeviceReservation).all():
        if keep_run_id and row.run_id == keep_run_id:
            continue
        holder = db.get(AppRegressionRun, row.run_id)
        if holder is not None and str(holder.status or "") in {"running", "queued"}:
            continue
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
        import time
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
    from mino_nexus.resources.scout_updates import check_admission
    targets = [_recorded_target(db, doc, sn) for sn in doc.get("sns") or [doc.get("sn")] if sn]
    check_admission(db, [t["node_id"] for t in targets], task_id=rid)
    doc["allowed_node_ids"] = sorted({t["node_id"] for t in targets})
    # Existing runs made before this upgrade also participate in admission.
    live = db.query(AppRegressionRun).filter(AppRegressionRun.status.in_(("running", "queued"))).all()
    from mino_nexus.records.write_state import unresolved
    reservations = db.query(DeviceReservation).all()
    reserved = {row.run_id for row in reservations}
    def participates(run, group):
        return run.status in {"running", "queued"} or any(
            row.run_id == run.run_id and _reservation_in_group(row.resource_key, group)
            for row in reservations)
    known = {row.run_id for row in live}
    if reserved - known:
        live += db.query(AppRegressionRun).filter(AppRegressionRun.run_id.in_(reserved - known)).all()
    acquired = set()
    for sn in doc.get("sns") or [doc.get("sn")]:
        if not sn:
            continue
        row = _recorded_target(db, doc, sn)
        group = resource_group(row, headless=doc.get("playwright_headless", True))
        if group in acquired:
            continue
        acquired.add(group)
        legacy_ids: set[str] = set()
        legacy_id = ""
        for run in live:
            if not participates(run, group):
                continue
            payload = run.payload if isinstance(run.payload, dict) else {}
            for other_sn in payload.get("sns") or [payload.get("sn")]:
                old_row = _recorded_target(db, payload, other_sn)
                if resource_group(old_row, headless=payload.get("playwright_headless", True)) == group:
                    legacy_ids.add(run.run_id)
                    legacy_id = run.run_id
                    break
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
            for key in picked:
                db.add(DeviceReservation(resource_key=key, run_id=rid))
            continue
        limited = 1
        if len(legacy_ids) >= limited:
            raise ResourceBusy(sn, legacy_id)
        occupied = db.get(DeviceReservation, group)
        if occupied and occupied.run_id != rid:
            raise ResourceBusy(sn, occupied.run_id)
        db.add(DeviceReservation(resource_key=group, run_id=rid))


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
