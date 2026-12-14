from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import re
from typing import Any

from sqlalchemy import func

from mino_nexus.casework import fabric_run_store
from mino_nexus.contract.quality import digest, now
from mino_nexus.core.database import ensure_store_schema, session_scope
from mino_nexus.core.ids import prefixed
from mino_nexus.models.project import App, Project
from mino_nexus.models.project_requirement import ProjectRequirement
from mino_nexus.models.requirement_delivery import (
    RequirementBug,
    RequirementDeliveryEvent,
    RequirementReport,
    RequirementStageState,
)
from mino_nexus.models.requirement_revision import RequirementRevision

DELIVERY_STAGES: tuple[dict[str, Any], ...] = (
    {"key": "kickoff", "order": 1, "label": "需求宣讲", "short_label": "宣讲", "supports_automation": False},
    {"key": "tech_review", "order": 2, "label": "技术评审", "short_label": "技评", "supports_automation": False},
    {"key": "case_ready", "order": 3, "label": "测试用例生成", "short_label": "用例", "supports_automation": False},
    {"key": "handover", "order": 4, "label": "提测", "short_label": "提测", "supports_automation": False},
    {"key": "testing", "order": 5, "label": "执行", "short_label": "执行", "supports_automation": True},
    {"key": "result_review", "order": 6, "label": "测试结果", "short_label": "结果", "supports_automation": False},
    {"key": "bug_verify", "order": 7, "label": "缺陷验证", "short_label": "缺陷", "supports_automation": False},
    {"key": "retest", "order": 8, "label": "补测", "short_label": "补测", "supports_automation": True},
    {"key": "report", "order": 9, "label": "测试报告", "short_label": "报告", "supports_automation": False},
    {"key": "release_verify", "order": 10, "label": "预发 & 线上回归", "short_label": "预发/线上", "supports_automation": True},
)

STAGE_KEYS: tuple[str, ...] = tuple(item["key"] for item in DELIVERY_STAGES)
STAGE_META: dict[str, dict[str, Any]] = {item["key"]: item for item in DELIVERY_STAGES}
STAGE_INDEX: dict[str, int] = {item["key"]: idx for idx, item in enumerate(DELIVERY_STAGES)}

ALLOWED_STAGE_STATUSES = frozenset({"pending", "active", "passed", "blocked", "skipped"})
ALLOWED_VERIFICATION_MODES = frozenset({"manual", "automated", "mixed"})
AUTOMATED_GATED_STAGES = frozenset({"testing", "retest", "release_verify"})
SETTLEMENT_STAGE_TAGS = frozenset({"testing", "retest", "pre", "prod", "release_verify"})

ALLOWED_EVENT_TYPES = frozenset({
    "feishu_msg",
    "stage_change",
    "fabric_run",
    "bug_update",
    "report_published",
    "note",
})

ALLOWED_BUG_SEVERITIES = frozenset({"P0", "P1", "P2", "P3"})
BLOCKER_SEVERITIES = frozenset({"P0", "P1"})
SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}

ALLOWED_BUG_STATUSES = frozenset({"open", "fixed", "verified", "closed"})
RESOLVED_BUG_STATUSES = frozenset({"verified", "closed"})

ALLOWED_VERDICTS = frozenset({"go", "conditional", "no_go"})
_VERDICT_LABELS = {
    "go": "建议发布 (GO)",
    "conditional": "有条件发布 (CONDITIONAL)",
    "no_go": "暂缓发布 (NO-GO)",
}
_STATUS_LABELS = {
    "pending": "待开始",
    "active": "进行中",
    "passed": "已通过",
    "blocked": "阻塞",
    "skipped": "已跳过",
}
_RUN_STATUS_LABELS = {
    "passed": "通过",
    "failed": "失败",
    "timed_out": "超时",
    "cancelled": "已取消",
    "error": "异常",
}

_AWAITING_HANDOVER_STAGES = frozenset({"kickoff", "tech_review", "case_ready", "handover"})
_IN_TESTING_STAGES = frozenset({"testing", "result_review", "bug_verify", "retest"})
_AWAITING_RELEASE_STAGES = frozenset({"report", "release_verify"})

_REQ_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_URL_RE = re.compile(r"^https?://[^\s\x00-\x1f]+$")

_READY_DBS: set[str] = set()
_DELIVERY_TABLES = (
    RequirementStageState.__table__,
    RequirementDeliveryEvent.__table__,
    RequirementBug.__table__,
    RequirementReport.__table__,
)


def _ensure_tables(db) -> None:
    conn = db.connection()
    for table in _DELIVERY_TABLES:
        table.create(bind=conn, checkfirst=True)


def _ensure_schema() -> None:
    ensure_store_schema(_READY_DBS, _ensure_tables)


def _validate_url(value: str | None) -> str:
    cleaned = str(value or "").strip()
    if cleaned and (len(cleaned) > 2000 or not _URL_RE.fullmatch(cleaned)):
        raise ValueError("document_url_invalid")
    return cleaned


def _parse_iso(value: str | None) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _compute_dwell_hours(entered_at: str | None, *, reference_now: datetime | None = None) -> float:
    entered = _parse_iso(entered_at)
    if entered is None:
        return 0.0
    current = reference_now or datetime.now(timezone.utc)
    delta_seconds = max(0.0, (current - entered).total_seconds())
    return round(delta_seconds / 3600.0, 2)


def _default_sub_state(stage_key: str) -> dict[str, Any]:
    if stage_key == "release_verify":
        return {"pre": {"status": "pending"}, "prod": {"status": "pending"}}
    if stage_key == "handover":
        return {"reject_count": 0}
    return {}


def _normalize_sub_state(stage_key: str, raw: Any) -> dict[str, Any]:
    data = deepcopy(raw) if isinstance(raw, dict) else {}
    if stage_key == "release_verify":
        pre = data.get("pre")
        prod = data.get("prod")
        data["pre"] = dict(pre) if isinstance(pre, dict) else {"status": "pending"}
        data["prod"] = dict(prod) if isinstance(prod, dict) else {"status": "pending"}
        data["pre"].setdefault("status", "pending")
        data["prod"].setdefault("status", "pending")
    elif stage_key == "handover":
        try:
            count = max(0, int(data.get("reject_count") or 0))
        except (TypeError, ValueError):
            count = 0
        data["reject_count"] = count
    return data


def _req_public(row: ProjectRequirement) -> dict[str, Any]:
    meta = deepcopy(row.metadata_json) if isinstance(row.metadata_json, dict) else {}
    owner = str(meta.get("owner") or "").strip()
    return {
        "uid": row.uid,
        "requirement_uid": row.uid,
        "id": row.requirement_id,
        "requirement_id": row.requirement_id,
        "project_id": row.project_id,
        "feature_id": row.feature_id,
        "title": row.title,
        "app_ids": list(row.app_ids or []),
        "source_url": row.source_url,
        "cases_url": row.cases_url,
        "owner": owner,
        "revision": row.revision,
        "created_by": row.created_by,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _stage_public(row: RequirementStageState) -> dict[str, Any]:
    meta = STAGE_META.get(row.stage_key) or {"order": 99, "label": row.stage_key, "short_label": row.stage_key, "supports_automation": False}
    sub_state = _normalize_sub_state(row.stage_key, row.sub_state_json)
    evidence_ids = [str(rid).strip() for rid in (row.evidence_run_ids_json or []) if str(rid).strip()]
    return {
        "id": row.id,
        "project_id": row.project_id,
        "requirement_uid": row.requirement_uid,
        "stage_key": row.stage_key,
        "order": meta["order"],
        "label": meta["label"],
        "short_label": meta["short_label"],
        "supports_automation": bool(meta["supports_automation"]),
        "status": row.status,
        "verification_mode": row.verification_mode,
        "owner": row.owner,
        "note": row.note,
        "sub_state": sub_state,
        "evidence_run_ids": evidence_ids,
        "entered_at": row.entered_at,
        "updated_by": row.updated_by,
        "updated_at": row.updated_at,
    }


def _event_public(row: RequirementDeliveryEvent) -> dict[str, Any]:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "requirement_uid": row.requirement_uid,
        "stage_key": row.stage_key,
        "stage_label": STAGE_META[row.stage_key]["label"] if row.stage_key in STAGE_META else "",
        "event_type": row.event_type,
        "actor_name": row.actor_name,
        "actor_role": row.actor_role,
        "summary": row.summary,
        "source_ref": deepcopy(row.source_ref_json) if isinstance(row.source_ref_json, dict) else {},
        "created_at": row.created_at,
    }


def _bug_public(row: RequirementBug) -> dict[str, Any]:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "requirement_uid": row.requirement_uid,
        "title": row.title,
        "severity": row.severity,
        "status": row.status,
        "is_blocker": row.severity in BLOCKER_SEVERITIES and row.status not in RESOLVED_BUG_STATUSES,
        "external_url": row.external_url,
        "source_message_id": row.source_message_id,
        "verify_run_id": row.verify_run_id,
        "assignee": row.assignee,
        "note": row.note,
        "created_by": row.created_by,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _report_public(row: RequirementReport) -> dict[str, Any]:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "requirement_uid": row.requirement_uid,
        "version": int(row.version),
        "verdict": row.verdict,
        "verdict_label": _VERDICT_LABELS.get(row.verdict, row.verdict),
        "snapshot": deepcopy(row.snapshot_json) if isinstance(row.snapshot_json, dict) else {},
        "lark_pushed": bool(row.lark_pushed),
        "created_by": row.created_by,
        "created_at": row.created_at,
    }


def _summarize_run(run: dict[str, Any], *, stage_keys: list[str] | None = None) -> dict[str, Any]:
    summary = run.get("summary") if isinstance(run.get("summary"), dict) else {}
    passed = summary.get("passed") if isinstance(summary.get("passed"), int) else 0
    failed = summary.get("failed") if isinstance(summary.get("failed"), int) else 0
    errors = summary.get("error") if isinstance(summary.get("error"), int) else 0
    skipped = summary.get("skipped") if isinstance(summary.get("skipped"), int) else 0
    total = summary.get("total") if isinstance(summary.get("total"), int) else 0
    failed_total = failed + errors
    if total <= 0:
        raw_cases = run.get("cases") if isinstance(run.get("cases"), list) else []
        total = max(len(raw_cases), passed + failed_total + skipped)
    if not summary and str(run.get("status") or "").lower() == "failed" and failed_total == 0:
        failed_total = total
    run_id = str(run.get("run_id") or "")
    out: dict[str, Any] = {
        "run_id": run_id,
        "status": str(run.get("status") or ""),
        "framework_status": str(run.get("framework_status") or ""),
        "platform": str(run.get("platform") or ""),
        "device_id": str(run.get("device_id") or ""),
        "env_name": str(run.get("env_name") or ""),
        "app_id": str(run.get("app_id") or ""),
        "revision": str(run.get("revision") or ""),
        "repo_url": str(run.get("repo_url") or ""),
        "passed": passed,
        "failed": failed_total,
        "skipped": skipped,
        "total": total,
        "error_message": str(run.get("error_message") or ""),
        "run_url": f"/testing/fabric/runs/{run_id}" if run_id else "",
        "created_at": str(run.get("created_at") or ""),
        "finished_at": str(run.get("finished_at") or ""),
    }
    if stage_keys is not None:
        out["stage_keys"] = list(stage_keys)
    return out


def _get_requirement_row(db, project_id: str, requirement_uid: str) -> ProjectRequirement:
    pid = str(project_id or "").strip()
    key = str(requirement_uid or "").strip()
    if not pid or not key:
        raise LookupError("requirement_not_found")
    row = (
        db.query(ProjectRequirement)
        .filter_by(project_id=pid, uid=key)
        .one_or_none()
    )
    if row is None:
        row = (
            db.query(ProjectRequirement)
            .filter_by(project_id=pid, requirement_id=key)
            .one_or_none()
        )
    if row is None:
        raise LookupError("requirement_not_found")
    return row


def _ensure_stages_in_db(
    db,
    project_id: str,
    requirement_uid: str,
    *,
    actor: str = "",
    owner: str = "",
    ts: str = "",
) -> list[RequirementStageState]:
    existing_rows = (
        db.query(RequirementStageState)
        .filter_by(requirement_uid=requirement_uid)
        .all()
    )
    by_key = {row.stage_key: row for row in existing_rows}
    none_existed = len(by_key) == 0
    stamp = ts or now()
    created_any = False
    for stage in DELIVERY_STAGES:
        key = stage["key"]
        if key in by_key:
            continue
        initial_status = "active" if (none_existed and key == "kickoff") else "pending"
        entered_at = stamp if initial_status == "active" else ""
        row = RequirementStageState(
            id=prefixed("rst"),
            project_id=project_id,
            requirement_uid=requirement_uid,
            stage_key=key,
            status=initial_status,
            verification_mode="manual",
            owner=owner if (none_existed and key == "kickoff") else "",
            note="",
            sub_state_json=_default_sub_state(key),
            evidence_run_ids_json=[],
            entered_at=entered_at,
            updated_by=actor,
            updated_at=stamp,
        )
        db.add(row)
        by_key[key] = row
        created_any = True
    if created_any:
        db.flush()
    return [by_key[key] for key in STAGE_KEYS]


def ensure_requirement_stages(
    project_id: str,
    requirement_uid: str,
    *,
    actor: str = "",
) -> list[dict[str, Any]]:
    _ensure_schema()
    with session_scope(immediate=True) as db:
        req = _get_requirement_row(db, project_id, requirement_uid)
        owner = str((req.metadata_json or {}).get("owner") or "").strip()
        rows = _ensure_stages_in_db(db, req.project_id, req.uid, actor=str(actor or "").strip(), owner=owner)
        return [_stage_public(row) for row in rows]


def _derive_release_verify_status(sub_state: dict[str, Any]) -> str:
    pre_status = str((sub_state.get("pre") or {}).get("status") or "pending").strip().lower()
    prod_status = str((sub_state.get("prod") or {}).get("status") or "pending").strip().lower()
    statuses = {pre_status, prod_status}
    if pre_status in {"passed", "skipped"} and prod_status in {"passed", "skipped"}:
        return "passed" if "passed" in statuses else "skipped"
    if "blocked" in statuses:
        return "blocked"
    if pre_status in {"active", "passed"} or prod_status in {"active", "passed"}:
        return "active"
    return "pending"


def _derive_current_stage_info(
    req: ProjectRequirement,
    stages_map: dict[str, dict[str, Any]],
    *,
    reference_now: datetime | None = None,
) -> tuple[str, bool, str, float]:
    current_stage = "release_verify"
    completed = True
    for key in STAGE_KEYS:
        st = stages_map[key]["status"]
        if st not in {"passed", "skipped"}:
            current_stage = key
            completed = False
            break
    if completed:
        stage_entered_at = (
            stages_map["release_verify"].get("entered_at")
            or stages_map["release_verify"].get("updated_at")
            or req.updated_at
            or req.created_at
        )
        return current_stage, True, stage_entered_at, 0.0

    entered_at = stages_map[current_stage].get("entered_at") or ""
    if not entered_at:
        cur_idx = STAGE_INDEX[current_stage]
        if cur_idx > 0:
            prev_key = STAGE_KEYS[cur_idx - 1]
            entered_at = stages_map[prev_key].get("updated_at") or ""
    if not entered_at:
        entered_at = stages_map[current_stage].get("updated_at") or req.updated_at or req.created_at
    dwell_hours = _compute_dwell_hours(entered_at, reference_now=reference_now)
    return current_stage, False, entered_at, dwell_hours


def _collect_run_ids_for_stages(
    stage_rows: list[RequirementStageState],
    bug_rows: list[RequirementBug] | None = None,
) -> dict[str, list[str]]:
    run_stages: dict[str, list[str]] = {}

    def _add(rid: Any, stage_key: str) -> None:
        cleaned = str(rid or "").strip()
        if not cleaned:
            return
        bucket = run_stages.setdefault(cleaned, [])
        if stage_key and stage_key not in bucket:
            bucket.append(stage_key)

    for row in stage_rows:
        for rid in (row.evidence_run_ids_json or []):
            _add(rid, row.stage_key)
        if row.stage_key == "release_verify" and isinstance(row.sub_state_json, dict):
            for gate_key in ("pre", "prod"):
                gate = row.sub_state_json.get(gate_key)
                if isinstance(gate, dict):
                    _add(gate.get("run_id"), f"release_verify:{gate_key}")
    for bug in (bug_rows or []):
        _add(bug.verify_run_id, "bug_verify")
    return run_stages


def _resolve_runs(
    run_stages: dict[str, list[str]],
    *,
    cache: dict[str, dict[str, Any] | None] | None = None,
) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    local_cache = cache if cache is not None else {}
    for rid, stage_keys in run_stages.items():
        if rid not in local_cache:
            local_cache[rid] = fabric_run_store.get_run(rid)
        run = local_cache[rid]
        if run is None:
            continue
        resolved.append(_summarize_run(run, stage_keys=stage_keys))
    resolved.sort(
        key=lambda item: (item.get("finished_at") or item.get("created_at") or "", item.get("run_id") or ""),
        reverse=True,
    )
    return resolved


def _has_passed_fabric_run(run_ids: list[str], *, project_id: str) -> bool:
    checked: set[str] = set()
    for raw_id in run_ids:
        rid = str(raw_id or "").strip()
        if not rid or rid in checked:
            continue
        checked.add(rid)
        run = fabric_run_store.get_run(rid)
        if not isinstance(run, dict):
            continue
        run_project = str(run.get("project_id") or "").strip()
        if run_project and run_project != project_id:
            continue
        if str(run.get("status") or "").strip().lower() == "passed":
            return True
    return False


def _add_event_in_db(
    db,
    project_id: str,
    requirement_uid: str,
    *,
    event_type: str,
    summary: str,
    stage_key: str = "",
    actor_name: str = "",
    actor_role: str = "",
    source_ref: dict[str, Any] | None = None,
    ts: str = "",
) -> RequirementDeliveryEvent:
    row = RequirementDeliveryEvent(
        id=prefixed("rev"),
        project_id=project_id,
        requirement_uid=requirement_uid,
        stage_key=stage_key,
        event_type=event_type,
        actor_name=str(actor_name or "").strip(),
        actor_role=str(actor_role or "").strip(),
        summary=str(summary or "").strip(),
        source_ref_json=deepcopy(source_ref) if isinstance(source_ref, dict) else {},
        created_at=ts or now(),
    )
    db.add(row)
    db.flush()
    return row


def _sort_bugs(rows: list[RequirementBug]) -> list[RequirementBug]:
    return sorted(
        rows,
        key=lambda b: (
            1 if b.status in RESOLVED_BUG_STATUSES else 0,
            SEVERITY_RANK.get(b.severity, 9),
            b.updated_at or "",
        ),
    )


def _sync_bug_verify_stage(
    db,
    project_id: str,
    requirement_uid: str,
    *,
    actor: str = "",
    ts: str = "",
) -> tuple[RequirementStageState, int, int]:
    stages = _ensure_stages_in_db(db, project_id, requirement_uid, actor=actor, ts=ts)
    bug_stage = next(row for row in stages if row.stage_key == "bug_verify")
    bugs = db.query(RequirementBug).filter_by(project_id=project_id, requirement_uid=requirement_uid).all()
    unresolved = [b for b in bugs if b.status not in RESOLVED_BUG_STATUSES]
    blockers = [b for b in unresolved if b.severity in BLOCKER_SEVERITIES]
    stamp = ts or now()

    if blockers:
        bug_stage.status = "blocked"
        if not bug_stage.entered_at:
            bug_stage.entered_at = stamp
    elif unresolved:
        bug_stage.status = "active"
        if not bug_stage.entered_at:
            bug_stage.entered_at = stamp
    elif bugs and bug_stage.status in {"blocked", "active"}:
        bug_stage.status = "passed"
        if not bug_stage.entered_at:
            bug_stage.entered_at = stamp

    sub = deepcopy(bug_stage.sub_state_json) if isinstance(bug_stage.sub_state_json, dict) else {}
    sub["total_bugs"] = len(bugs)
    sub["open_bugs"] = len(unresolved)
    sub["blocker_bugs"] = len(blockers)
    bug_stage.sub_state_json = sub
    bug_stage.updated_by = actor or bug_stage.updated_by
    bug_stage.updated_at = stamp
    db.flush()
    return bug_stage, len(unresolved), len(blockers)


def _build_board_item(
    req: ProjectRequirement,
    stage_rows: list[RequirementStageState],
    bug_rows: list[RequirementBug],
    latest_event_row: RequirementDeliveryEvent | None,
    latest_report_row: RequirementReport | None,
    *,
    run_cache: dict[str, dict[str, Any] | None],
    reference_now: datetime,
) -> dict[str, Any]:
    stages_list = [_stage_public(row) for row in stage_rows]
    stages_map = {item["stage_key"]: item for item in stages_list}
    current_stage, completed, stage_entered_at, dwell_hours = _derive_current_stage_info(
        req, stages_map, reference_now=reference_now
    )
    unresolved_bugs = [b for b in bug_rows if b.status not in RESOLVED_BUG_STATUSES]
    blocker_bugs = [b for b in unresolved_bugs if b.severity in BLOCKER_SEVERITIES]
    handover_sub = stages_map["handover"]["sub_state"]
    handover_reject_count = int(handover_sub.get("reject_count") or 0)

    run_stages = _collect_run_ids_for_stages(stage_rows)
    resolved_runs = _resolve_runs(run_stages, cache=run_cache)
    latest_run = resolved_runs[0] if resolved_runs else None

    latest_report = None
    if latest_report_row is not None:
        latest_report = {
            "id": latest_report_row.id,
            "version": int(latest_report_row.version),
            "verdict": latest_report_row.verdict,
            "verdict_label": _VERDICT_LABELS.get(latest_report_row.verdict, latest_report_row.verdict),
            "lark_pushed": bool(latest_report_row.lark_pushed),
            "created_at": latest_report_row.created_at,
        }

    owner = str((req.metadata_json or {}).get("owner") or "").strip()
    return {
        "uid": req.uid,
        "requirement_uid": req.uid,
        "id": req.requirement_id,
        "requirement_id": req.requirement_id,
        "project_id": req.project_id,
        "title": req.title,
        "app_ids": list(req.app_ids or []),
        "source_url": req.source_url,
        "cases_url": req.cases_url,
        "owner": owner,
        "current_stage": current_stage,
        "current_stage_label": STAGE_META[current_stage]["label"],
        "current_stage_status": stages_map[current_stage]["status"],
        "completed": completed,
        "stage_entered_at": stage_entered_at,
        "dwell_hours": dwell_hours,
        "open_bug_count": len(unresolved_bugs),
        "blocker_bug_count": len(blocker_bugs),
        "handover_reject_count": handover_reject_count,
        "latest_event": _event_public(latest_event_row) if latest_event_row is not None else None,
        "latest_run": latest_run,
        "latest_report": latest_report,
        "stages": stages_map,
        "created_at": req.created_at,
        "updated_at": req.updated_at,
    }


def create_board_requirement(
    project_id: str,
    *,
    title: str,
    requirement_id: str = "",
    app_ids: list[str] | None = None,
    source_url: str = "",
    cases_url: str = "",
    owner: str = "",
    actor: str = "",
) -> dict[str, Any]:
    _ensure_schema()
    pid = str(project_id or "").strip()
    title_clean = str(title or "").strip()
    if not title_clean or len(title_clean) > 200 or any(ord(ch) < 32 for ch in title_clean):
        raise ValueError("requirement_title_invalid")

    rid = str(requirement_id or "").strip()
    if rid and not _REQ_ID_RE.fullmatch(rid):
        raise ValueError("requirement_id_invalid")

    clean_source_url = _validate_url(source_url)
    clean_cases_url = _validate_url(cases_url)
    owner_clean = str(owner or "").strip()
    actor_clean = str(actor or "").strip() or owner_clean or "system"

    clean_app_ids = list(dict.fromkeys(str(aid or "").strip() for aid in (app_ids or []) if str(aid or "").strip()))
    if len(clean_app_ids) > 100:
        raise ValueError("app_scope_invalid")

    with session_scope(immediate=True) as db:
        project = db.get(Project, pid)
        if project is None:
            raise LookupError("project_not_found")
        if clean_app_ids:
            actual_apps = {
                row.id
                for row in db.query(App).filter(App.project_id == pid, App.id.in_(clean_app_ids)).all()
            }
            if set(clean_app_ids) != actual_apps:
                raise ValueError("app_scope_invalid")

        final_rid = rid or prefixed("req", 16)
        duplicate = (
            db.query(ProjectRequirement)
            .filter_by(project_id=pid, requirement_id=final_rid)
            .one_or_none()
        )
        if duplicate is not None:
            raise ValueError("requirement_id_conflict")

        ts = now()
        meta: dict[str, Any] = {}
        if owner_clean:
            meta["owner"] = owner_clean

        req = ProjectRequirement(
            uid=prefixed("rq"),
            project_id=pid,
            requirement_id=final_rid,
            feature_id="",
            title=title_clean,
            app_ids=clean_app_ids,
            source_url=clean_source_url,
            cases_url=clean_cases_url,
            revision=1,
            metadata_json=meta,
            created_by=actor_clean,
            created_at=ts,
            updated_at=ts,
        )
        db.add(req)
        db.flush()

        snapshot_val = _req_public(req)
        db.add(
            RequirementRevision(
                id=prefixed("rr"),
                project_id=pid,
                requirement_uid=req.uid,
                revision=1,
                snapshot=snapshot_val,
                content_hash=digest(snapshot_val),
                created_by=actor_clean,
                created_at=ts,
            )
        )

        stage_rows = _ensure_stages_in_db(db, pid, req.uid, actor=actor_clean, owner=owner_clean, ts=ts)
        initial_event = _add_event_in_db(
            db,
            pid,
            req.uid,
            event_type="stage_change",
            stage_key="kickoff",
            actor_name=actor_clean,
            summary=f"创建需求并进入需求宣讲：{title_clean}",
            source_ref={"action": "requirement_created", "requirement_uid": req.uid, "requirement_id": final_rid},
            ts=ts,
        )

        stages_list = [_stage_public(row) for row in stage_rows]
        stages_map = {item["stage_key"]: item for item in stages_list}
        reference_now = datetime.now(timezone.utc)
        item = _build_board_item(
            req,
            stage_rows,
            [],
            initial_event,
            None,
            run_cache={},
            reference_now=reference_now,
        )
        req_dict = {
            **snapshot_val,
            "current_stage": item["current_stage"],
            "completed": item["completed"],
            "dwell_hours": item["dwell_hours"],
            "open_bug_count": 0,
            "blocker_bug_count": 0,
            "handover_reject_count": 0,
        }
        return {
            "requirement": req_dict,
            "stages": stages_list,
            "stages_map": stages_map,
            "events": [_event_public(initial_event)],
            "runs": [],
            "bugs": [],
            "reports": [],
            "item": item,
        }


def get_project_board(project_id: str) -> dict[str, Any]:
    _ensure_schema()
    pid = str(project_id or "").strip()
    reference_now = datetime.now(timezone.utc)
    with session_scope(immediate=True) as db:
        req_rows = (
            db.query(ProjectRequirement)
            .filter_by(project_id=pid)
            .order_by(ProjectRequirement.updated_at.desc(), ProjectRequirement.created_at.desc())
            .all()
        )
        all_stage_rows = (
            db.query(RequirementStageState)
            .filter_by(project_id=pid)
            .all()
        )
        stages_by_uid: dict[str, dict[str, RequirementStageState]] = {}
        for row in all_stage_rows:
            stages_by_uid.setdefault(row.requirement_uid, {})[row.stage_key] = row

        ordered_stages_by_uid: dict[str, list[RequirementStageState]] = {}
        for req in req_rows:
            existing = stages_by_uid.get(req.uid) or {}
            if len(existing) < len(STAGE_KEYS):
                owner = str((req.metadata_json or {}).get("owner") or "").strip()
                ordered_stages_by_uid[req.uid] = _ensure_stages_in_db(db, pid, req.uid, owner=owner)
            else:
                ordered_stages_by_uid[req.uid] = [existing[key] for key in STAGE_KEYS]

        all_bugs = (
            db.query(RequirementBug)
            .filter_by(project_id=pid)
            .all()
        )
        bugs_by_uid: dict[str, list[RequirementBug]] = {}
        for bug in all_bugs:
            bugs_by_uid.setdefault(bug.requirement_uid, []).append(bug)

        all_events = (
            db.query(RequirementDeliveryEvent)
            .filter_by(project_id=pid)
            .order_by(RequirementDeliveryEvent.created_at.desc(), RequirementDeliveryEvent.id.desc())
            .all()
        )
        latest_event_by_uid: dict[str, RequirementDeliveryEvent] = {}
        for ev in all_events:
            if ev.requirement_uid not in latest_event_by_uid:
                latest_event_by_uid[ev.requirement_uid] = ev

        all_reports = (
            db.query(RequirementReport)
            .filter_by(project_id=pid)
            .order_by(RequirementReport.version.desc(), RequirementReport.created_at.desc())
            .all()
        )
        latest_report_by_uid: dict[str, RequirementReport] = {}
        for rep in all_reports:
            if rep.requirement_uid not in latest_report_by_uid:
                latest_report_by_uid[rep.requirement_uid] = rep

        run_cache: dict[str, dict[str, Any] | None] = {}
        items = [
            _build_board_item(
                req,
                ordered_stages_by_uid[req.uid],
                bugs_by_uid.get(req.uid, []),
                latest_event_by_uid.get(req.uid),
                latest_report_by_uid.get(req.uid),
                run_cache=run_cache,
                reference_now=reference_now,
            )
            for req in req_rows
        ]

    summary = {
        "total": len(items),
        "awaiting_handover": sum(
            1 for item in items if not item["completed"] and item["current_stage"] in _AWAITING_HANDOVER_STAGES
        ),
        "in_testing": sum(
            1 for item in items if not item["completed"] and item["current_stage"] in _IN_TESTING_STAGES
        ),
        "blocked_bugs": sum(
            1
            for item in items
            if item["blocker_bug_count"] > 0 or item["stages"]["bug_verify"]["status"] == "blocked"
        ),
        "awaiting_release_verify": sum(
            1 for item in items if not item["completed"] and item["current_stage"] in _AWAITING_RELEASE_STAGES
        ),
        "completed": sum(1 for item in items if item["completed"]),
    }

    return {
        "project_id": pid,
        "stages": [dict(stage) for stage in DELIVERY_STAGES],
        "summary": summary,
        "items": items,
    }


def get_requirement_detail(project_id: str, requirement_uid: str) -> dict[str, Any]:
    _ensure_schema()
    reference_now = datetime.now(timezone.utc)
    with session_scope(immediate=True) as db:
        req = _get_requirement_row(db, project_id, requirement_uid)
        owner = str((req.metadata_json or {}).get("owner") or "").strip()
        stage_rows = _ensure_stages_in_db(db, req.project_id, req.uid, owner=owner)
        event_rows = (
            db.query(RequirementDeliveryEvent)
            .filter_by(project_id=req.project_id, requirement_uid=req.uid)
            .order_by(RequirementDeliveryEvent.created_at.desc(), RequirementDeliveryEvent.id.desc())
            .limit(200)
            .all()
        )
        bug_rows = _sort_bugs(
            db.query(RequirementBug)
            .filter_by(project_id=req.project_id, requirement_uid=req.uid)
            .all()
        )
        report_rows = (
            db.query(RequirementReport)
            .filter_by(project_id=req.project_id, requirement_uid=req.uid)
            .order_by(RequirementReport.version.desc(), RequirementReport.created_at.desc())
            .all()
        )

        stages_list = [_stage_public(row) for row in stage_rows]
        stages_map = {item["stage_key"]: item for item in stages_list}
        current_stage, completed, stage_entered_at, dwell_hours = _derive_current_stage_info(
            req, stages_map, reference_now=reference_now
        )
        unresolved_bugs = [b for b in bug_rows if b.status not in RESOLVED_BUG_STATUSES]
        blocker_bugs = [b for b in unresolved_bugs if b.severity in BLOCKER_SEVERITIES]
        handover_reject_count = int(stages_map["handover"]["sub_state"].get("reject_count") or 0)

        run_stages = _collect_run_ids_for_stages(stage_rows, bug_rows)
        runs = _resolve_runs(run_stages)

        req_dict = {
            **_req_public(req),
            "current_stage": current_stage,
            "current_stage_label": STAGE_META[current_stage]["label"],
            "current_stage_status": stages_map[current_stage]["status"],
            "completed": completed,
            "stage_entered_at": stage_entered_at,
            "dwell_hours": dwell_hours,
            "open_bug_count": len(unresolved_bugs),
            "blocker_bug_count": len(blocker_bugs),
            "handover_reject_count": handover_reject_count,
        }
        return {
            "requirement": req_dict,
            "stages": stages_list,
            "stages_map": stages_map,
            "events": [_event_public(ev) for ev in event_rows],
            "runs": runs,
            "bugs": [_bug_public(b) for b in bug_rows],
            "reports": [_report_public(rep) for rep in report_rows],
        }


def update_stage(
    project_id: str,
    requirement_uid: str,
    stage_key: str,
    *,
    status: str | None = None,
    actor: str = "",
    owner: str | None = None,
    note: str | None = None,
    verification_mode: str | None = None,
    sub_state: dict[str, Any] | None = None,
    evidence_run_id: str | None = None,
    reject_handover: bool = False,
) -> dict[str, Any]:
    _ensure_schema()
    key = str(stage_key or "").strip()
    if key not in STAGE_META:
        raise ValueError("invalid_stage_key")
    if reject_handover and key != "handover":
        raise ValueError("reject_handover_only_for_handover_stage")

    status_clean = str(status).strip().lower() if status is not None and str(status).strip() else None
    if status_clean is not None and status_clean not in ALLOWED_STAGE_STATUSES:
        raise ValueError("invalid_stage_status")

    mode_clean = str(verification_mode).strip().lower() if verification_mode is not None and str(verification_mode).strip() else None
    if mode_clean is not None and mode_clean not in ALLOWED_VERIFICATION_MODES:
        raise ValueError("invalid_verification_mode")

    if sub_state is not None and not isinstance(sub_state, dict):
        raise ValueError("invalid_sub_state")

    run_id_clean = str(evidence_run_id or "").strip()
    actor_clean = str(actor or "").strip()

    with session_scope(immediate=True) as db:
        req = _get_requirement_row(db, project_id, requirement_uid)
        req_owner = str((req.metadata_json or {}).get("owner") or "").strip()
        ts = now()
        stage_rows = _ensure_stages_in_db(db, req.project_id, req.uid, actor=actor_clean, owner=req_owner, ts=ts)
        row = next(item for item in stage_rows if item.stage_key == key)

        old_status = row.status
        effective_mode = mode_clean or row.verification_mode
        existing_rids = [str(rid).strip() for rid in (row.evidence_run_ids_json or []) if str(rid).strip()]
        merged_rids = list(existing_rids)
        if run_id_clean and run_id_clean not in merged_rids:
            merged_rids.append(run_id_clean)

        merged_sub = _normalize_sub_state(key, row.sub_state_json)
        new_status = status_clean or row.status

        if key == "handover" and reject_handover:
            merged_sub["reject_count"] = int(merged_sub.get("reject_count") or 0) + 1
            new_status = "blocked"
        elif key == "release_verify" and sub_state is not None:
            gate_updated = False
            for extra_k, extra_v in sub_state.items():
                if extra_k not in {"pre", "prod"}:
                    merged_sub[extra_k] = deepcopy(extra_v)
            for gate_name in ("pre", "prod"):
                if gate_name not in sub_state:
                    continue
                incoming_gate = sub_state[gate_name]
                if not isinstance(incoming_gate, dict):
                    raise ValueError("invalid_sub_state")
                gate_updated = True
                gate = dict(merged_sub.get(gate_name) or {"status": "pending"})
                for gk, gv in incoming_gate.items():
                    gate[gk] = deepcopy(gv)
                gate_status = str(gate.get("status") or "pending").strip().lower()
                if gate_status not in ALLOWED_STAGE_STATUSES:
                    raise ValueError("invalid_stage_status")
                gate["status"] = gate_status
                gate_mode_raw = gate.get("verification_mode")
                gate_mode = (
                    str(gate_mode_raw).strip().lower()
                    if gate_mode_raw is not None and str(gate_mode_raw).strip()
                    else effective_mode
                )
                if gate_mode not in ALLOWED_VERIFICATION_MODES:
                    raise ValueError("invalid_verification_mode")
                if gate_mode_raw is not None:
                    gate["verification_mode"] = gate_mode
                gate_run_id = str(gate.get("run_id") or "").strip()
                if gate_status == "passed" and gate_mode == "automated":
                    gate_candidates = [cid for cid in (gate_run_id, run_id_clean) if cid]
                    if not _has_passed_fabric_run(gate_candidates, project_id=req.project_id):
                        raise ValueError("automated_stage_requires_passed_fabric_run")
                    if not gate_run_id and run_id_clean:
                        gate_run_id = run_id_clean
                        gate["run_id"] = gate_run_id
                if gate_run_id and gate_run_id not in merged_rids:
                    merged_rids.append(gate_run_id)
                gate["updated_at"] = ts
                merged_sub[gate_name] = gate
            if gate_updated:
                new_status = _derive_release_verify_status(merged_sub)
        elif sub_state is not None:
            for extra_k, extra_v in sub_state.items():
                merged_sub[extra_k] = deepcopy(extra_v)

        if key in AUTOMATED_GATED_STAGES and effective_mode == "automated" and new_status == "passed":
            candidate_rids = list(merged_rids)
            if key == "release_verify":
                for gate_name in ("pre", "prod"):
                    grid = str((merged_sub.get(gate_name) or {}).get("run_id") or "").strip()
                    if grid and grid not in candidate_rids:
                        candidate_rids.append(grid)
            if not _has_passed_fabric_run(candidate_rids, project_id=req.project_id):
                raise ValueError("automated_stage_requires_passed_fabric_run")

        row.status = new_status
        row.verification_mode = effective_mode
        if owner is not None:
            row.owner = str(owner).strip()
        if note is not None:
            row.note = str(note).strip()
        row.sub_state_json = merged_sub
        row.evidence_run_ids_json = merged_rids

        if new_status != "pending" and (not row.entered_at or old_status in {"pending", "passed", "skipped"}):
            row.entered_at = ts
        row.updated_by = actor_clean or row.updated_by
        row.updated_at = ts
        req.updated_at = ts
        db.flush()

        stage_label = STAGE_META[key]["label"]
        if key == "handover" and reject_handover:
            reject_count = int(merged_sub.get("reject_count") or 1)
            note_text = str(note or "").strip()
            summary = f"提测打回（第 {reject_count} 次）" + (f"：{note_text}" if note_text else "")
        elif key == "release_verify" and sub_state is not None and any(g in sub_state for g in ("pre", "prod")):
            pre_st = _STATUS_LABELS.get(str((merged_sub.get("pre") or {}).get("status") or "pending"), "待开始")
            prod_st = _STATUS_LABELS.get(str((merged_sub.get("prod") or {}).get("status") or "pending"), "待开始")
            summary = f"{stage_label}更新：预发={pre_st} / 线上={prod_st}（总状态：{_STATUS_LABELS.get(new_status, new_status)}）"
        else:
            status_label = _STATUS_LABELS.get(new_status, new_status)
            note_text = str(note or "").strip()
            summary = f"{stage_label}状态变更为「{status_label}」" + (f"：{note_text}" if note_text else "")

        event_row = _add_event_in_db(
            db,
            req.project_id,
            req.uid,
            event_type="stage_change",
            stage_key=key,
            actor_name=actor_clean,
            summary=summary,
            source_ref={
                "from_status": old_status,
                "to_status": new_status,
                "verification_mode": effective_mode,
                "reject_handover": bool(reject_handover),
                "evidence_run_id": run_id_clean,
            },
            ts=ts,
        )

        stages_map = {item.stage_key: _stage_public(item) for item in stage_rows}
        current_stage, completed, _entered, _dwell = _derive_current_stage_info(req, stages_map)
        return {
            "stage": stages_map[key],
            "current_stage": current_stage,
            "completed": completed,
            "event": _event_public(event_row),
        }


def append_event(
    project_id: str,
    requirement_uid: str,
    *,
    event_type: str,
    summary: str,
    stage_key: str = "",
    actor_name: str = "",
    actor_role: str = "",
    source_ref: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _ensure_schema()
    ev_type = str(event_type or "").strip().lower()
    if ev_type not in ALLOWED_EVENT_TYPES:
        raise ValueError("invalid_event_type")
    text_summary = str(summary or "").strip()
    if not text_summary or len(text_summary) > 4000:
        raise ValueError("event_summary_invalid")
    key = str(stage_key or "").strip()
    if key and key not in STAGE_META:
        raise ValueError("invalid_stage_key")
    if source_ref is not None and not isinstance(source_ref, dict):
        raise ValueError("invalid_source_ref")

    with session_scope(immediate=True) as db:
        req = _get_requirement_row(db, project_id, requirement_uid)
        ts = now()
        req.updated_at = ts
        row = _add_event_in_db(
            db,
            req.project_id,
            req.uid,
            event_type=ev_type,
            summary=text_summary,
            stage_key=key,
            actor_name=actor_name,
            actor_role=actor_role,
            source_ref=source_ref,
            ts=ts,
        )
        return _event_public(row)


def create_bug(
    project_id: str,
    requirement_uid: str,
    *,
    title: str,
    severity: str = "P2",
    status: str = "open",
    external_url: str = "",
    source_message_id: str = "",
    verify_run_id: str = "",
    assignee: str = "",
    note: str = "",
    actor: str = "",
) -> dict[str, Any]:
    _ensure_schema()
    title_clean = str(title or "").strip()
    if not title_clean or len(title_clean) > 300:
        raise ValueError("bug_title_invalid")
    sev = str(severity or "P2").strip().upper()
    if sev not in ALLOWED_BUG_SEVERITIES:
        raise ValueError("invalid_bug_severity")
    st = str(status or "open").strip().lower()
    if st not in ALLOWED_BUG_STATUSES:
        raise ValueError("invalid_bug_status")
    clean_url = _validate_url(external_url)
    actor_clean = str(actor or "").strip()

    with session_scope(immediate=True) as db:
        req = _get_requirement_row(db, project_id, requirement_uid)
        ts = now()
        bug = RequirementBug(
            id=prefixed("rbg"),
            project_id=req.project_id,
            requirement_uid=req.uid,
            title=title_clean,
            severity=sev,
            status=st,
            external_url=clean_url,
            source_message_id=str(source_message_id or "").strip(),
            verify_run_id=str(verify_run_id or "").strip(),
            assignee=str(assignee or "").strip(),
            note=str(note or "").strip(),
            created_by=actor_clean,
            created_at=ts,
            updated_at=ts,
        )
        db.add(bug)
        req.updated_at = ts
        db.flush()

        bug_stage, open_count, blocker_count = _sync_bug_verify_stage(
            db, req.project_id, req.uid, actor=actor_clean, ts=ts
        )
        event_row = _add_event_in_db(
            db,
            req.project_id,
            req.uid,
            event_type="bug_update",
            stage_key="bug_verify",
            actor_name=actor_clean,
            summary=f"新增缺陷 [{sev}] {title_clean}",
            source_ref={
                "action": "created",
                "bug_id": bug.id,
                "severity": sev,
                "status": st,
                "external_url": clean_url,
            },
            ts=ts,
        )
        return {
            "bug": _bug_public(bug),
            "bug_verify_stage": _stage_public(bug_stage),
            "open_bug_count": open_count,
            "blocker_bug_count": blocker_count,
            "event": _event_public(event_row),
        }


def update_bug(
    project_id: str,
    requirement_uid: str,
    bug_id: str,
    *,
    title: str | None = None,
    severity: str | None = None,
    status: str | None = None,
    external_url: str | None = None,
    verify_run_id: str | None = None,
    assignee: str | None = None,
    note: str | None = None,
    actor: str = "",
) -> dict[str, Any]:
    _ensure_schema()
    bid = str(bug_id or "").strip()
    actor_clean = str(actor or "").strip()

    with session_scope(immediate=True) as db:
        req = _get_requirement_row(db, project_id, requirement_uid)
        bug = (
            db.query(RequirementBug)
            .filter_by(id=bid, project_id=req.project_id, requirement_uid=req.uid)
            .one_or_none()
        )
        if bug is None:
            raise LookupError("bug_not_found")

        old_status = bug.status
        old_severity = bug.severity

        if title is not None:
            cleaned = str(title).strip()
            if not cleaned or len(cleaned) > 300:
                raise ValueError("bug_title_invalid")
            bug.title = cleaned
        if severity is not None:
            sev = str(severity).strip().upper()
            if sev not in ALLOWED_BUG_SEVERITIES:
                raise ValueError("invalid_bug_severity")
            bug.severity = sev
        if status is not None:
            st = str(status).strip().lower()
            if st not in ALLOWED_BUG_STATUSES:
                raise ValueError("invalid_bug_status")
            bug.status = st
        if external_url is not None:
            bug.external_url = _validate_url(external_url)
        if verify_run_id is not None:
            bug.verify_run_id = str(verify_run_id).strip()
        if assignee is not None:
            bug.assignee = str(assignee).strip()
        if note is not None:
            bug.note = str(note).strip()

        ts = now()
        bug.updated_at = ts
        req.updated_at = ts
        db.flush()

        bug_stage, open_count, blocker_count = _sync_bug_verify_stage(
            db, req.project_id, req.uid, actor=actor_clean, ts=ts
        )
        if bug.status != old_status:
            summary = f"缺陷状态更新 [{bug.severity}] {bug.title}：{old_status} -> {bug.status}"
        elif bug.severity != old_severity:
            summary = f"缺陷级别调整 {bug.title}：{old_severity} -> {bug.severity}"
        else:
            summary = f"更新缺陷 [{bug.severity}] {bug.title}"

        event_row = _add_event_in_db(
            db,
            req.project_id,
            req.uid,
            event_type="bug_update",
            stage_key="bug_verify",
            actor_name=actor_clean,
            summary=summary,
            source_ref={
                "action": "updated",
                "bug_id": bug.id,
                "from_status": old_status,
                "to_status": bug.status,
                "severity": bug.severity,
                "verify_run_id": bug.verify_run_id,
            },
            ts=ts,
        )
        return {
            "bug": _bug_public(bug),
            "bug_verify_stage": _stage_public(bug_stage),
            "open_bug_count": open_count,
            "blocker_bug_count": blocker_count,
            "event": _event_public(event_row),
        }


def list_bugs(project_id: str, requirement_uid: str) -> list[dict[str, Any]]:
    _ensure_schema()
    with session_scope() as db:
        req = _get_requirement_row(db, project_id, requirement_uid)
        rows = _sort_bugs(
            db.query(RequirementBug)
            .filter_by(project_id=req.project_id, requirement_uid=req.uid)
            .all()
        )
        return [_bug_public(row) for row in rows]


def record_fabric_run_settlement(run: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(run, dict):
        return None
    wb = run.get("workflow_binding") if isinstance(run.get("workflow_binding"), dict) else {}
    req_key = str(run.get("requirement_uid") or wb.get("requirement_uid") or "").strip()
    if not req_key:
        return None

    stage_tag = str(run.get("stage_tag") or wb.get("stage_tag") or "").strip().lower()
    if not stage_tag:
        stage_tag = "testing"
    if stage_tag not in SETTLEMENT_STAGE_TAGS:
        return None

    run_id = str(run.get("run_id") or "").strip()
    if not run_id:
        return None

    run_status = str(run.get("status") or "").strip().lower()
    if run_status == "passed":
        target_status: str | None = "passed"
    elif run_status in {"failed", "timed_out", "error"}:
        target_status = "blocked"
    else:
        target_status = None

    _ensure_schema()
    run_summary = _summarize_run(run)
    ts = str(run.get("finished_at") or now())
    actor = str(run.get("owner_user_id") or "mino-runner").strip()

    with session_scope(immediate=True) as db:
        project_id = str(run.get("project_id") or "").strip()
        req: ProjectRequirement | None = None
        if project_id:
            req = db.query(ProjectRequirement).filter_by(project_id=project_id, uid=req_key).one_or_none()
            if req is None:
                req = db.query(ProjectRequirement).filter_by(project_id=project_id, requirement_id=req_key).one_or_none()
        else:
            req = db.query(ProjectRequirement).filter_by(uid=req_key).one_or_none()
        if req is None:
            return None

        req_owner = str((req.metadata_json or {}).get("owner") or "").strip()
        stage_rows = _ensure_stages_in_db(db, req.project_id, req.uid, actor=actor, owner=req_owner, ts=ts)
        target_stage_key = "release_verify" if stage_tag in {"pre", "prod"} else stage_tag
        row = next(item for item in stage_rows if item.stage_key == target_stage_key)

        evidence_ids = [str(rid).strip() for rid in (row.evidence_run_ids_json or []) if str(rid).strip()]
        if run_id not in evidence_ids:
            evidence_ids.append(run_id)
        row.evidence_run_ids_json = evidence_ids

        if stage_tag in {"pre", "prod"}:
            sub = _normalize_sub_state("release_verify", row.sub_state_json)
            gate = dict(sub.get(stage_tag) or {"status": "pending"})
            if target_status is not None:
                gate["status"] = target_status
            gate["verification_mode"] = "automated"
            gate["run_id"] = run_id
            gate["updated_at"] = ts
            sub[stage_tag] = gate
            row.sub_state_json = sub
            row.status = _derive_release_verify_status(sub)
            other_gate = sub["prod" if stage_tag == "pre" else "pre"]
            other_mode = str(other_gate.get("verification_mode") or "").strip().lower()
            row.verification_mode = "mixed" if other_mode == "manual" else "automated"
        else:
            if target_status is not None:
                row.status = target_status
                row.verification_mode = "automated"

        if not row.entered_at:
            row.entered_at = ts
        row.updated_by = actor
        row.updated_at = ts
        req.updated_at = ts
        db.flush()

        stage_desc = {
            "pre": "预发回归",
            "prod": "线上回归",
        }.get(stage_tag, STAGE_META[target_stage_key]["label"])
        status_label = _RUN_STATUS_LABELS.get(run_status, run_status or "完成")
        short_sha = run_summary["revision"][:8]
        meta_parts = [p for p in (run_summary["platform"], short_sha) if p]
        meta_suffix = f" ({' · '.join(meta_parts)})" if meta_parts else ""
        summary = (
            f"Fabric 自动化执行{status_label} [{stage_desc}]{meta_suffix}："
            f"通过 {run_summary['passed']} / 失败 {run_summary['failed']} / 总计 {run_summary['total']}"
        )
        event_row = _add_event_in_db(
            db,
            req.project_id,
            req.uid,
            event_type="fabric_run",
            stage_key=target_stage_key,
            actor_name=actor,
            actor_role="automation",
            summary=summary,
            source_ref={
                "run_id": run_id,
                "run_url": run_summary["run_url"],
                "stage_tag": stage_tag,
                "status": run_status,
                "framework_status": run_summary["framework_status"],
                "platform": run_summary["platform"],
                "device_id": run_summary["device_id"],
                "revision": run_summary["revision"],
                "passed": run_summary["passed"],
                "failed": run_summary["failed"],
                "skipped": run_summary["skipped"],
                "total": run_summary["total"],
            },
            ts=ts,
        )
        return {
            "project_id": req.project_id,
            "requirement_uid": req.uid,
            "stage_key": target_stage_key,
            "stage_tag": stage_tag,
            "stage": _stage_public(row),
            "event": _event_public(event_row),
        }


def generate_report(
    project_id: str,
    requirement_uid: str,
    *,
    actor: str = "",
    verdict: str = "",
    summary_note: str = "",
    residual_risks: list[str] | None = None,
) -> dict[str, Any]:
    _ensure_schema()
    verdict_clean = str(verdict or "").strip().lower()
    if verdict_clean and verdict_clean not in ALLOWED_VERDICTS:
        raise ValueError("invalid_report_verdict")
    actor_clean = str(actor or "").strip()
    note_clean = str(summary_note or "").strip()
    risks = [str(item or "").strip() for item in (residual_risks or []) if str(item or "").strip()][:50]

    with session_scope(immediate=True) as db:
        req = _get_requirement_row(db, project_id, requirement_uid)
        req_owner = str((req.metadata_json or {}).get("owner") or "").strip()
        ts = now()
        stage_rows = _ensure_stages_in_db(db, req.project_id, req.uid, actor=actor_clean, owner=req_owner, ts=ts)
        bug_rows = _sort_bugs(
            db.query(RequirementBug)
            .filter_by(project_id=req.project_id, requirement_uid=req.uid)
            .all()
        )
        event_rows = (
            db.query(RequirementDeliveryEvent)
            .filter_by(project_id=req.project_id, requirement_uid=req.uid)
            .order_by(RequirementDeliveryEvent.created_at.desc(), RequirementDeliveryEvent.id.desc())
            .limit(30)
            .all()
        )

        run_stages = _collect_run_ids_for_stages(stage_rows, bug_rows)
        runs = _resolve_runs(run_stages)

        unresolved = [b for b in bug_rows if b.status not in RESOLVED_BUG_STATUSES]
        blockers = [b for b in unresolved if b.severity in BLOCKER_SEVERITIES]
        latest_run_failed = bool(runs and runs[0]["status"] in {"failed", "timed_out", "error"})

        if verdict_clean:
            final_verdict = verdict_clean
        elif blockers or latest_run_failed:
            final_verdict = "no_go"
        elif unresolved:
            final_verdict = "conditional"
        else:
            final_verdict = "go"

        max_version = (
            db.query(func.max(RequirementReport.version))
            .filter_by(project_id=req.project_id, requirement_uid=req.uid)
            .scalar()
            or 0
        )
        version = int(max_version) + 1

        report_stage = next(row for row in stage_rows if row.stage_key == "report")
        report_id = prefixed("rep")
        report_stage.status = "passed"
        if not report_stage.entered_at:
            report_stage.entered_at = ts
        report_stage.updated_by = actor_clean or report_stage.updated_by
        report_stage.updated_at = ts
        report_stage.sub_state_json = {
            **(deepcopy(report_stage.sub_state_json) if isinstance(report_stage.sub_state_json, dict) else {}),
            "latest_report_id": report_id,
            "latest_version": version,
            "latest_verdict": final_verdict,
        }

        stages_list = [_stage_public(row) for row in stage_rows]
        stages_map = {item["stage_key"]: item for item in stages_list}
        handover_reject_count = int(stages_map["handover"]["sub_state"].get("reject_count") or 0)

        platforms = sorted({r["platform"] for r in runs if r.get("platform")})
        revisions = list(dict.fromkeys(r["revision"] for r in runs if r.get("revision")))
        automation_summary = {
            "total_runs": len(runs),
            "passed_runs": sum(1 for r in runs if r["status"] == "passed"),
            "failed_runs": sum(1 for r in runs if r["status"] in {"failed", "timed_out", "error"}),
            "assertions_passed": sum(int(r.get("passed") or 0) for r in runs),
            "assertions_failed": sum(int(r.get("failed") or 0) for r in runs),
            "assertions_skipped": sum(int(r.get("skipped") or 0) for r in runs),
            "assertions_total": sum(int(r.get("total") or 0) for r in runs),
            "platforms": platforms,
            "revisions": revisions,
        }

        bug_summary = {
            "total": len(bug_rows),
            "open": sum(1 for b in bug_rows if b.status == "open"),
            "fixed": sum(1 for b in bug_rows if b.status == "fixed"),
            "verified": sum(1 for b in bug_rows if b.status == "verified"),
            "closed": sum(1 for b in bug_rows if b.status == "closed"),
            "unresolved": len(unresolved),
            "blocker_open": len(blockers),
            "by_severity": {sev: sum(1 for b in bug_rows if b.severity == sev) for sev in ("P0", "P1", "P2", "P3")},
            "open_by_severity": {sev: sum(1 for b in unresolved if b.severity == sev) for sev in ("P0", "P1", "P2", "P3")},
        }

        snapshot = {
            "report_id": report_id,
            "version": version,
            "verdict": final_verdict,
            "verdict_label": _VERDICT_LABELS.get(final_verdict, final_verdict),
            "generated_at": ts,
            "generated_by": actor_clean,
            "summary_note": note_clean,
            "residual_risks": risks,
            "requirement": _req_public(req),
            "stages": stages_list,
            "handover_reject_count": handover_reject_count,
            "automation_summary": automation_summary,
            "runs": runs,
            "bug_summary": bug_summary,
            "bugs": [_bug_public(b) for b in bug_rows],
            "timeline": [_event_public(ev) for ev in event_rows],
        }

        report_row = RequirementReport(
            id=report_id,
            project_id=req.project_id,
            requirement_uid=req.uid,
            version=version,
            verdict=final_verdict,
            snapshot_json=snapshot,
            lark_pushed=0,
            created_by=actor_clean,
            created_at=ts,
        )
        db.add(report_row)
        req.updated_at = ts
        db.flush()

        verdict_label = _VERDICT_LABELS.get(final_verdict, final_verdict)
        ev_summary = f"发布测试报告 v{version}（结论：{verdict_label}）" + (f"：{note_clean}" if note_clean else "")
        _add_event_in_db(
            db,
            req.project_id,
            req.uid,
            event_type="report_published",
            stage_key="report",
            actor_name=actor_clean,
            summary=ev_summary,
            source_ref={"report_id": report_id, "version": version, "verdict": final_verdict},
            ts=ts,
        )
        return _report_public(report_row)


def get_report(report_id: str) -> dict[str, Any] | None:
    _ensure_schema()
    rid = str(report_id or "").strip()
    if not rid:
        return None
    with session_scope() as db:
        row = db.get(RequirementReport, rid)
        if row is None:
            return None
        return _report_public(row)


def mark_report_lark_pushed(report_id: str) -> None:
    _ensure_schema()
    rid = str(report_id or "").strip()
    if not rid:
        return
    with session_scope(immediate=True) as db:
        row = db.get(RequirementReport, rid)
        if row is not None:
            row.lark_pushed = 1
            db.flush()
