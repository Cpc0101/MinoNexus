from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import re
from typing import Any, Collection
from uuid import uuid4

from sqlalchemy import func, or_, select, update

from mino_nexus.core.database import ensure_store_schema, session_scope
from mino_nexus.models.patrol_schedule import PatrolExecutionLog, PatrolSchedule

ALLOWED_STAGE_TAGS = frozenset({"patrol", "testing", "pre", "prod"})
ALLOWED_SCHEDULE_STATUSES = frozenset({"idle", "running", "passed", "failed", "infra_offline", "skipped_overlap"})
ALLOWED_LOG_STATUSES = frozenset({"dispatched", "passed", "failed", "infra_offline", "skipped_overlap", "error"})
ALLOWED_ALERT_STATES = frozenset({"ok", "alerting"})
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_READY_DBS: set[str] = set()


def _ensure_tables(db) -> None:
    conn = db.connection()
    PatrolSchedule.__table__.create(bind=conn, checkfirst=True)
    PatrolExecutionLog.__table__.create(bind=conn, checkfirst=True)


def _ensure_schema() -> None:
    ensure_store_schema(_READY_DBS, _ensure_tables)


def format_utc(dt: datetime | None = None) -> str:
    target = dt if dt is not None else datetime.now(UTC)
    if target.tzinfo is None:
        target = target.replace(tzinfo=UTC)
    else:
        target = target.astimezone(UTC)
    return target.replace(microsecond=0).isoformat()


def now_iso() -> str:
    return format_utc(datetime.now(UTC))


def parse_utc(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("Timestamp must be non-empty")
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def normalize_iso_utc(value: str | datetime) -> str:
    return parse_utc(value).isoformat()


@dataclass(frozen=True)
class _CronSpec:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    minutes_sorted: tuple[int, ...]
    hours_sorted: tuple[int, ...]
    months_sorted: tuple[int, ...]
    dom_wildcard: bool
    dow_wildcard: bool


def _parse_cron_field(
    field_text: str,
    lo: int,
    hi: int,
    field_name: str,
    *,
    allow_sunday_7: bool = False,
) -> tuple[frozenset[int], bool]:
    raw = str(field_text or "").strip()
    if not raw:
        raise ValueError(f"Empty cron field: {field_name}")
    max_input = 7 if allow_sunday_7 else hi
    values: set[int] = set()
    parts = raw.split(",")
    for part in parts:
        token = part.strip()
        if not token:
            raise ValueError(f"Invalid empty token in cron {field_name}: {field_text!r}")
        if "/" in token:
            slash_parts = token.split("/")
            if len(slash_parts) != 2:
                raise ValueError(f"Invalid step syntax in cron {field_name}: {token!r}")
            base, step_raw = slash_parts[0].strip(), slash_parts[1].strip()
            if not step_raw.isdigit():
                raise ValueError(f"Invalid step in cron {field_name}: {token!r}")
            step = int(step_raw)
            if step <= 0:
                raise ValueError(f"Step must be positive in cron {field_name}: {token!r}")
            has_step = True
        else:
            base = token
            step = 1
            has_step = False

        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            range_parts = base.split("-")
            if len(range_parts) != 2:
                raise ValueError(f"Invalid range syntax in cron {field_name}: {token!r}")
            a_raw, b_raw = range_parts[0].strip(), range_parts[1].strip()
            if not a_raw.isdigit() or not b_raw.isdigit():
                raise ValueError(f"Non-numeric range in cron {field_name}: {token!r}")
            start, end = int(a_raw), int(b_raw)
            if start < lo or end > max_input or start > end:
                raise ValueError(f"Range out of bounds in cron {field_name}: {token!r}")
        else:
            if not base.isdigit():
                raise ValueError(f"Invalid token in cron {field_name}: {token!r}")
            num = int(base)
            if num < lo or num > max_input:
                raise ValueError(f"Value out of bounds in cron {field_name}: {token!r}")
            start = num
            end = max_input if has_step else num

        for val in range(start, end + 1, step):
            values.add(0 if (allow_sunday_7 and val == 7) else val)

    if not values:
        raise ValueError(f"Cron {field_name} produced no matching values: {field_text!r}")
    return frozenset(values), raw == "*"


def parse_cron_expr(cron_expr: str) -> _CronSpec:
    text = str(cron_expr or "").strip()
    fields = text.split()
    if len(fields) != 5:
        raise ValueError(f"Cron expression must have exactly 5 fields: {cron_expr!r}")
    minutes, _ = _parse_cron_field(fields[0], 0, 59, "minute")
    hours, _ = _parse_cron_field(fields[1], 0, 23, "hour")
    days, dom_wildcard = _parse_cron_field(fields[2], 1, 31, "day_of_month")
    months, _ = _parse_cron_field(fields[3], 1, 12, "month")
    weekdays, dow_wildcard = _parse_cron_field(fields[4], 0, 6, "day_of_week", allow_sunday_7=True)
    return _CronSpec(
        minutes=minutes,
        hours=hours,
        days=days,
        months=months,
        weekdays=weekdays,
        minutes_sorted=tuple(sorted(minutes)),
        hours_sorted=tuple(sorted(hours)),
        months_sorted=tuple(sorted(months)),
        dom_wildcard=dom_wildcard,
        dow_wildcard=dow_wildcard,
    )


def _cron_day_matches(candidate: datetime, spec: _CronSpec) -> bool:
    dom_ok = candidate.day in spec.days
    cron_dow = (candidate.weekday() + 1) % 7
    dow_ok = cron_dow in spec.weekdays
    if spec.dom_wildcard and spec.dow_wildcard:
        return True
    if spec.dom_wildcard:
        return dow_ok
    if spec.dow_wildcard:
        return dom_ok
    return dom_ok or dow_ok


def compute_next_run_at(
    now_dt: datetime | str | None = None,
    *,
    interval_sec: int = 0,
    cron_expr: str = "",
) -> str:
    if now_dt is None:
        base_dt = datetime.now(UTC)
    elif isinstance(now_dt, str):
        base_dt = parse_utc(now_dt)
    elif isinstance(now_dt, datetime):
        base_dt = now_dt if now_dt.tzinfo is not None else now_dt.replace(tzinfo=UTC)
    else:
        raise ValueError("now_dt must be a datetime or ISO-8601 string")

    expr = str(cron_expr or "").strip()
    if expr:
        spec = parse_cron_expr(expr)
        tz = base_dt.tzinfo or UTC
        candidate = (base_dt + timedelta(minutes=1)).replace(second=0, microsecond=0)
        max_year = base_dt.year + 8
        while candidate.year <= max_year:
            if candidate.month not in spec.months:
                next_months = [m for m in spec.months_sorted if m > candidate.month]
                if next_months:
                    candidate = datetime(candidate.year, next_months[0], 1, 0, 0, tzinfo=tz)
                else:
                    candidate = datetime(candidate.year + 1, spec.months_sorted[0], 1, 0, 0, tzinfo=tz)
                continue
            if not _cron_day_matches(candidate, spec):
                next_date = candidate.date() + timedelta(days=1)
                candidate = datetime(next_date.year, next_date.month, next_date.day, 0, 0, tzinfo=tz)
                continue
            if candidate.hour not in spec.hours:
                next_hours = [h for h in spec.hours_sorted if h > candidate.hour]
                if next_hours:
                    candidate = datetime(
                        candidate.year, candidate.month, candidate.day,
                        next_hours[0], spec.minutes_sorted[0], tzinfo=tz,
                    )
                else:
                    next_date = candidate.date() + timedelta(days=1)
                    candidate = datetime(next_date.year, next_date.month, next_date.day, 0, 0, tzinfo=tz)
                continue
            if candidate.minute not in spec.minutes:
                next_mins = [m for m in spec.minutes_sorted if m > candidate.minute]
                if next_mins:
                    candidate = datetime(
                        candidate.year, candidate.month, candidate.day,
                        candidate.hour, next_mins[0], tzinfo=tz,
                    )
                else:
                    advanced = candidate + timedelta(hours=1)
                    candidate = datetime(
                        advanced.year, advanced.month, advanced.day,
                        advanced.hour, 0, tzinfo=tz,
                    )
                continue
            return format_utc(candidate)
        raise ValueError(f"Cron expression never matches any valid future date: {expr!r}")

    if isinstance(interval_sec, bool) or not isinstance(interval_sec, int) or interval_sec <= 0:
        raise ValueError("interval_sec must be a positive integer when cron_expr is empty")
    return format_utc(base_dt + timedelta(seconds=interval_sec))


def _validate_hhmm(value: str, field_name: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    match = _HHMM_RE.fullmatch(text)
    if not match:
        raise ValueError(f"{field_name} must use HH:MM format: {value!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not ((0 <= hour <= 23 and 0 <= minute <= 59) or (hour == 24 and minute == 0)):
        raise ValueError(f"{field_name} out of range: {value!r}")
    return f"{hour:02d}:{minute:02d}"


def _normalize_alert_policy(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("alert_policy must be a JSON object")
    policy = dict(raw)
    if "fail_threshold" in policy and policy["fail_threshold"] is not None:
        ft = policy["fail_threshold"]
        if isinstance(ft, bool) or not isinstance(ft, int) or ft < 1:
            raise ValueError("alert_policy.fail_threshold must be an integer >= 1")
    for key in ("quiet_hours_start", "quiet_hours_end"):
        if key in policy and policy[key] is not None:
            policy[key] = _validate_hhmm(str(policy[key]), f"alert_policy.{key}")
    for key in ("notify_recovery", "notify_infra_offline", "p0_bypass_quiet"):
        if key in policy and policy[key] is not None:
            policy[key] = bool(policy[key])
    return policy


def _normalize_run_template(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("run_template must be a JSON object")
    return dict(raw)


def _normalize_stage_tag(raw: Any) -> str:
    tag = str(raw if raw is not None else "patrol").strip().lower() or "patrol"
    if tag not in ALLOWED_STAGE_TAGS:
        raise ValueError(f"Unsupported stage_tag: {tag}. Allowed: {', '.join(sorted(ALLOWED_STAGE_TAGS))}")
    return tag


def _extract_dict_field(payload: dict[str, Any], primary: str, alias: str) -> tuple[bool, Any]:
    if primary in payload and payload[primary] is not None:
        return True, payload[primary]
    if alias in payload and payload[alias] is not None:
        return True, payload[alias]
    return False, None


def _log_dict(row: PatrolExecutionLog) -> dict[str, Any]:
    return {
        "id": row.id,
        "schedule_id": row.schedule_id,
        "project_id": row.project_id or "",
        "run_id": row.run_id or "",
        "trigger_source": row.trigger_source or "schedule",
        "status": row.status or "",
        "summary": row.summary or "",
        "alert_sent": bool(row.alert_sent),
        "created_at": row.created_at or "",
        "finished_at": row.finished_at or "",
    }


def _schedule_dict(
    row: PatrolSchedule,
    *,
    recent_runs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    run_template = dict(row.run_template_json or {}) if isinstance(row.run_template_json, dict) else {}
    alert_policy = dict(row.alert_policy_json or {}) if isinstance(row.alert_policy_json, dict) else {}
    out: dict[str, Any] = {
        "id": row.id,
        "owner_user_id": row.owner_user_id or "",
        "project_id": row.project_id or "",
        "requirement_uid": row.requirement_uid or "",
        "stage_tag": row.stage_tag or "patrol",
        "name": row.name or "",
        "interval_sec": int(row.interval_sec or 0),
        "cron_expr": row.cron_expr or "",
        "enabled": bool(row.enabled),
        "run_template": run_template,
        "alert_policy": alert_policy,
        "consecutive_failures": int(row.consecutive_failures or 0),
        "active_run_id": row.active_run_id or "",
        "last_run_id": row.last_run_id or "",
        "last_status": row.last_status or "idle",
        "last_triggered_at": row.last_triggered_at or "",
        "next_run_at": row.next_run_at or "",
        "alert_state": row.alert_state or "ok",
        "created_at": row.created_at or "",
        "updated_at": row.updated_at or "",
    }
    if recent_runs is not None:
        out["recent_runs"] = recent_runs
    return out


def _fetch_recent_runs_by_schedule(
    db,
    schedule_ids: list[str],
    limit: int = 20,
) -> dict[str, list[dict[str, Any]]]:
    if not schedule_ids:
        return {}
    bounded = max(1, min(int(limit), 200))
    ranked = (
        select(
            PatrolExecutionLog.id.label("log_id"),
            func.row_number()
            .over(
                partition_by=PatrolExecutionLog.schedule_id,
                order_by=(PatrolExecutionLog.created_at.desc(), PatrolExecutionLog.id.desc()),
            )
            .label("rn"),
        )
        .where(PatrolExecutionLog.schedule_id.in_(schedule_ids))
        .subquery()
    )
    rows = (
        db.query(PatrolExecutionLog)
        .join(ranked, PatrolExecutionLog.id == ranked.c.log_id)
        .filter(ranked.c.rn <= bounded)
        .order_by(PatrolExecutionLog.created_at.desc(), PatrolExecutionLog.id.desc())
        .all()
    )
    grouped: dict[str, list[dict[str, Any]]] = {sid: [] for sid in schedule_ids}
    for row in rows:
        grouped.setdefault(row.schedule_id, []).append(_log_dict(row))
    return grouped


def create_schedule(owner_user_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Schedule payload must be a JSON object")
    owner = str(owner_user_id or "").strip()
    if not owner:
        raise ValueError("owner_user_id is required")
    project_id = str(payload.get("project_id") or "").strip()
    if not project_id:
        raise ValueError("project_id is required")
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("name is required")

    requirement_uid = str(payload.get("requirement_uid") or "").strip()
    stage_tag = _normalize_stage_tag(payload.get("stage_tag"))
    cron_expr = str(payload.get("cron_expr") or "").strip()
    raw_interval = payload.get("interval_sec")
    if cron_expr:
        interval_sec = 0
    else:
        interval_sec = 1800 if raw_interval is None else raw_interval
        if isinstance(interval_sec, bool) or not isinstance(interval_sec, int) or interval_sec <= 0:
            raise ValueError("interval_sec must be a positive integer when cron_expr is empty")

    enabled = 1 if bool(payload.get("enabled", True)) else 0
    _, raw_template = _extract_dict_field(payload, "run_template", "run_template_json")
    _, raw_policy = _extract_dict_field(payload, "alert_policy", "alert_policy_json")
    run_template = _normalize_run_template(raw_template)
    alert_policy = _normalize_alert_policy(raw_policy)

    now_dt = datetime.now(UTC)
    now_str = format_utc(now_dt)
    explicit_next = str(payload.get("next_run_at") or "").strip()
    computed_next = compute_next_run_at(now_dt, interval_sec=interval_sec, cron_expr=cron_expr)
    next_run = format_utc(parse_utc(explicit_next)) if explicit_next else computed_next

    schedule_id = f"patrol_{uuid4().hex[:16]}"
    row = PatrolSchedule(
        id=schedule_id,
        owner_user_id=owner,
        project_id=project_id,
        requirement_uid=requirement_uid,
        stage_tag=stage_tag,
        name=name,
        interval_sec=interval_sec,
        cron_expr=cron_expr,
        enabled=enabled,
        run_template_json=run_template,
        alert_policy_json=alert_policy,
        consecutive_failures=0,
        active_run_id="",
        last_run_id="",
        last_status="idle",
        last_triggered_at="",
        next_run_at=next_run,
        alert_state="ok",
        created_at=now_str,
        updated_at=now_str,
    )
    _ensure_schema()
    with session_scope(immediate=True) as db:
        db.add(row)
        db.flush()
        return _schedule_dict(row, recent_runs=[])


def update_schedule(schedule_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Schedule update payload must be a JSON object")
    sid = str(schedule_id or "").strip()
    if not sid:
        raise LookupError("Patrol schedule not found")

    _ensure_schema()
    with session_scope(immediate=True) as db:
        row = db.get(PatrolSchedule, sid)
        if row is None:
            raise LookupError("Patrol schedule not found")

        now_dt = datetime.now(UTC)
        now_str = format_utc(now_dt)
        timing_changed = False
        was_enabled = bool(row.enabled)

        if "project_id" in payload and payload["project_id"] is not None:
            pid = str(payload["project_id"]).strip()
            if not pid:
                raise ValueError("project_id must be non-empty")
            row.project_id = pid
        if "requirement_uid" in payload and payload["requirement_uid"] is not None:
            row.requirement_uid = str(payload["requirement_uid"]).strip()
        if "stage_tag" in payload and payload["stage_tag"] is not None:
            row.stage_tag = _normalize_stage_tag(payload["stage_tag"])
        if "name" in payload and payload["name"] is not None:
            name = str(payload["name"]).strip()
            if not name:
                raise ValueError("name must be non-empty")
            row.name = name

        has_cron = "cron_expr" in payload and payload["cron_expr"] is not None
        has_interval = "interval_sec" in payload and payload["interval_sec"] is not None
        if has_cron or has_interval:
            new_cron = str(payload["cron_expr"]).strip() if has_cron else str(row.cron_expr or "").strip()
            if new_cron:
                new_interval = 0
            else:
                candidate_interval = payload["interval_sec"] if has_interval else int(row.interval_sec or 0)
                if isinstance(candidate_interval, bool) or not isinstance(candidate_interval, int) or candidate_interval <= 0:
                    raise ValueError("interval_sec must be a positive integer when cron_expr is empty")
                new_interval = candidate_interval
            # Validate new timing immediately before committing
            recomputed = compute_next_run_at(now_dt, interval_sec=new_interval, cron_expr=new_cron)
            row.cron_expr = new_cron
            row.interval_sec = new_interval
            row.next_run_at = recomputed
            timing_changed = True

        has_template, raw_template = _extract_dict_field(payload, "run_template", "run_template_json")
        if has_template:
            row.run_template_json = _normalize_run_template(raw_template)
        has_policy, raw_policy = _extract_dict_field(payload, "alert_policy", "alert_policy_json")
        if has_policy:
            row.alert_policy_json = _normalize_alert_policy(raw_policy)

        if "enabled" in payload and payload["enabled"] is not None:
            new_enabled = 1 if bool(payload["enabled"]) else 0
            row.enabled = new_enabled
            if new_enabled == 1 and not was_enabled and not timing_changed:
                if not row.next_run_at or row.next_run_at <= now_str:
                    row.next_run_at = compute_next_run_at(
                        now_dt,
                        interval_sec=int(row.interval_sec or 0),
                        cron_expr=str(row.cron_expr or ""),
                    )

        if "next_run_at" in payload and payload["next_run_at"] is not None:
            explicit_next = str(payload["next_run_at"]).strip()
            if explicit_next:
                row.next_run_at = format_utc(parse_utc(explicit_next))

        row.updated_at = now_str
        db.flush()
        recent = _fetch_recent_runs_by_schedule(db, [row.id]).get(row.id, [])
        return _schedule_dict(row, recent_runs=recent)


def delete_schedule(schedule_id: str) -> bool:
    sid = str(schedule_id or "").strip()
    if not sid:
        return False
    _ensure_schema()
    with session_scope(immediate=True) as db:
        row = db.get(PatrolSchedule, sid)
        if row is None:
            return False
        db.query(PatrolExecutionLog).filter(PatrolExecutionLog.schedule_id == sid).delete()
        db.delete(row)
        return True


def get_schedule(schedule_id: str, *, include_recent: bool = False) -> dict[str, Any] | None:
    sid = str(schedule_id or "").strip()
    if not sid:
        return None
    _ensure_schema()
    with session_scope() as db:
        row = db.get(PatrolSchedule, sid)
        if row is None:
            return None
        recent = _fetch_recent_runs_by_schedule(db, [row.id]).get(row.id, []) if include_recent else None
        return _schedule_dict(row, recent_runs=recent)


def list_schedules(
    project_id: str = "",
    owner_user_id: str = "",
    *,
    project_ids: Collection[str] | None = None,
    recent_limit: int = 20,
) -> list[dict[str, Any]]:
    _ensure_schema()
    pid = str(project_id or "").strip()
    owner = str(owner_user_id or "").strip()
    with session_scope() as db:
        query = db.query(PatrolSchedule)
        if pid:
            query = query.filter(PatrolSchedule.project_id == pid)
            if owner:
                query = query.filter(PatrolSchedule.owner_user_id == owner)
        elif project_ids is not None:
            visible = [str(p).strip() for p in project_ids if str(p).strip()]
            if visible and owner:
                query = query.filter(
                    or_(
                        PatrolSchedule.project_id.in_(visible),
                        PatrolSchedule.owner_user_id == owner,
                    )
                )
            elif visible:
                query = query.filter(PatrolSchedule.project_id.in_(visible))
            elif owner:
                query = query.filter(PatrolSchedule.owner_user_id == owner)
            else:
                return []
        elif owner:
            query = query.filter(PatrolSchedule.owner_user_id == owner)

        rows = query.order_by(PatrolSchedule.created_at.desc(), PatrolSchedule.id.desc()).all()
        if not rows:
            return []
        recent_map = _fetch_recent_runs_by_schedule(db, [row.id for row in rows], limit=recent_limit)
        return [_schedule_dict(row, recent_runs=recent_map.get(row.id, [])) for row in rows]


def list_due_schedules(now_iso: str, limit: int = 20) -> list[dict[str, Any]]:
    cutoff = normalize_iso_utc(now_iso)
    bounded = max(1, min(int(limit), 200))
    _ensure_schema()
    with session_scope() as db:
        rows = (
            db.query(PatrolSchedule)
            .filter(
                PatrolSchedule.enabled == 1,
                PatrolSchedule.next_run_at != "",
                PatrolSchedule.next_run_at <= cutoff,
            )
            .order_by(PatrolSchedule.next_run_at.asc(), PatrolSchedule.id.asc())
            .limit(bounded)
            .all()
        )
        return [_schedule_dict(row) for row in rows]


def list_history(schedule_id: str, limit: int = 20) -> list[dict[str, Any]]:
    sid = str(schedule_id or "").strip()
    if not sid:
        return []
    bounded = max(1, min(int(limit), 200))
    _ensure_schema()
    with session_scope() as db:
        rows = (
            db.query(PatrolExecutionLog)
            .filter(PatrolExecutionLog.schedule_id == sid)
            .order_by(PatrolExecutionLog.created_at.desc(), PatrolExecutionLog.id.desc())
            .limit(bounded)
            .all()
        )
        return [_log_dict(row) for row in rows]


def record_execution_log(
    schedule_id: str,
    project_id: str,
    *,
    run_id: str = "",
    trigger_source: str = "schedule",
    status: str = "dispatched",
    summary: str = "",
    alert_sent: bool = False,
    created_at: str = "",
    finished_at: str = "",
) -> dict[str, Any]:
    log_status = str(status or "dispatched").strip().lower()
    if log_status not in ALLOWED_LOG_STATUSES:
        raise ValueError(f"Invalid patrol log status: {status}")
    source = str(trigger_source or "schedule").strip().lower()
    if source not in {"schedule", "manual"}:
        source = "schedule"
    created = format_utc(parse_utc(created_at)) if created_at else now_iso()
    finished = format_utc(parse_utc(finished_at)) if finished_at else ""
    row = PatrolExecutionLog(
        id=f"plog_{uuid4().hex[:16]}",
        schedule_id=str(schedule_id or "").strip(),
        project_id=str(project_id or "").strip(),
        run_id=str(run_id or "").strip(),
        trigger_source=source,
        status=log_status,
        summary=str(summary or "")[:2000],
        alert_sent=1 if alert_sent else 0,
        created_at=created,
        finished_at=finished,
    )
    _ensure_schema()
    with session_scope(immediate=True) as db:
        db.add(row)
        db.flush()
        return _log_dict(row)


def update_execution_log_by_run(
    run_id: str,
    *,
    status: str | None = None,
    summary: str | None = None,
    alert_sent: bool | None = None,
    finished_at: str | None = None,
) -> dict[str, Any] | None:
    rid = str(run_id or "").strip()
    if not rid:
        return None
    if status is not None and status not in ALLOWED_LOG_STATUSES:
        raise ValueError(f"Invalid patrol log status: {status}")
    _ensure_schema()
    with session_scope(immediate=True) as db:
        row = (
            db.query(PatrolExecutionLog)
            .filter(PatrolExecutionLog.run_id == rid)
            .order_by(PatrolExecutionLog.created_at.desc(), PatrolExecutionLog.id.desc())
            .first()
        )
        if row is None:
            return None
        if status is not None:
            row.status = status
        if summary is not None:
            row.summary = str(summary)[:2000]
        if alert_sent is not None:
            row.alert_sent = 1 if alert_sent else 0
        if finished_at is not None:
            row.finished_at = format_utc(parse_utc(finished_at)) if finished_at else ""
        db.flush()
        return _log_dict(row)


def get_execution_log_by_run(run_id: str) -> dict[str, Any] | None:
    rid = str(run_id or "").strip()
    if not rid:
        return None
    _ensure_schema()
    with session_scope() as db:
        row = (
            db.query(PatrolExecutionLog)
            .filter(PatrolExecutionLog.run_id == rid)
            .order_by(PatrolExecutionLog.created_at.desc(), PatrolExecutionLog.id.desc())
            .first()
        )
        return _log_dict(row) if row is not None else None


def find_schedule_by_active_run(run_id: str) -> dict[str, Any] | None:
    rid = str(run_id or "").strip()
    if not rid:
        return None
    _ensure_schema()
    with session_scope() as db:
        row = (
            db.query(PatrolSchedule)
            .filter(PatrolSchedule.active_run_id == rid)
            .first()
        )
        return _schedule_dict(row) if row is not None else None


def find_schedule_by_run_log(run_id: str) -> dict[str, Any] | None:
    rid = str(run_id or "").strip()
    if not rid:
        return None
    _ensure_schema()
    with session_scope() as db:
        log = (
            db.query(PatrolExecutionLog)
            .filter(PatrolExecutionLog.run_id == rid)
            .order_by(PatrolExecutionLog.created_at.desc(), PatrolExecutionLog.id.desc())
            .first()
        )
        if log is None:
            return None
        row = db.get(PatrolSchedule, log.schedule_id)
        return _schedule_dict(row) if row is not None else None


def claim_schedule_tick(
    schedule_id: str,
    expected_next_run_at: str,
    new_next_run_at: str,
    now_iso: str,
) -> bool:
    sid = str(schedule_id or "").strip()
    if not sid or not expected_next_run_at or not new_next_run_at:
        return False
    ts = format_utc(parse_utc(now_iso))
    next_ts = format_utc(parse_utc(new_next_run_at))
    _ensure_schema()
    with session_scope(immediate=True) as db:
        result = db.execute(
            update(PatrolSchedule)
            .where(
                PatrolSchedule.id == sid,
                PatrolSchedule.enabled == 1,
                PatrolSchedule.next_run_at == expected_next_run_at,
            )
            .values(
                next_run_at=next_ts,
                last_triggered_at=ts,
                updated_at=ts,
            )
        )
        return int(result.rowcount or 0) == 1


def update_schedule_runtime(
    schedule_id: str,
    *,
    active_run_id: str | None = None,
    clear_active_run_if: str | None = None,
    last_run_id: str | None = None,
    last_status: str | None = None,
    last_triggered_at: str | None = None,
    consecutive_failures: int | None = None,
    alert_state: str | None = None,
    next_run_at: str | None = None,
) -> dict[str, Any] | None:
    sid = str(schedule_id or "").strip()
    if not sid:
        return None
    if last_status is not None and last_status not in ALLOWED_SCHEDULE_STATUSES:
        raise ValueError(f"Invalid patrol schedule status: {last_status}")
    if alert_state is not None and alert_state not in ALLOWED_ALERT_STATES:
        raise ValueError(f"Invalid patrol alert_state: {alert_state}")
    _ensure_schema()
    with session_scope(immediate=True) as db:
        row = db.get(PatrolSchedule, sid)
        if row is None:
            return None
        if clear_active_run_if is not None:
            if row.active_run_id == clear_active_run_if:
                row.active_run_id = ""
        elif active_run_id is not None:
            row.active_run_id = active_run_id
        if last_run_id is not None:
            row.last_run_id = last_run_id
        if last_status is not None:
            row.last_status = last_status
        if last_triggered_at is not None:
            row.last_triggered_at = format_utc(parse_utc(last_triggered_at)) if last_triggered_at else ""
        if consecutive_failures is not None:
            row.consecutive_failures = max(0, int(consecutive_failures))
        if alert_state is not None:
            row.alert_state = alert_state
        if next_run_at is not None:
            row.next_run_at = format_utc(parse_utc(next_run_at)) if next_run_at else ""
        row.updated_at = now_iso()
        db.flush()
        return _schedule_dict(row)
