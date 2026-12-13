"""Public views of already-authorized runs. No cache access or writes."""
from __future__ import annotations

import copy
from typing import Any

from mino_nexus.action_space.scheme import normalize_action_scheme
from mino_nexus.contract.execution_report import refresh_task_statistics, result, task_is_live
from mino_nexus.core.case_text import looks_like_engine_step, spec_lines


def _report_url(doc: dict[str, Any], *, db=None) -> str:
    from urllib.parse import quote
    from mino_nexus.core.public_endpoints import workbench_base
    origin = workbench_base()
    if not origin:
        return ""
    project = str(doc.get("project_id") or "")
    if not project and doc.get("app_id"):
        from mino_nexus.resources.project_store import require_app
        try:
            project = str(require_app(doc["app_id"], db=db).get("project_id") or "")
        except (KeyError, ValueError, PermissionError):
            return ""
    if not project or not doc.get("app_id"):
        return ""
    return origin + "/testing/projects/" + quote(project, safe="") + "/apps/" + quote(str(doc["app_id"]), safe="") + "/tasks/" + quote(str(doc.get("run_id") or ""), safe="")


def to_task_json(doc: dict[str, Any] | None, *, include_cases: bool = True, db=None) -> dict[str, Any]:
    from mino_nexus.records.write_state import unresolved
    from mino_nexus.resources.device_admission import only_resource_waits, public_account_waits, public_dispatch_waits, public_waits

    from mino_nexus.core.nexus_time import timestamp
    doc = copy.deepcopy(doc or {})
    for field in ("created_at", "started_at", "finished_at"):
        if doc.get(field):
            doc[field] = timestamp(doc[field])
    doc = refresh_task_statistics(doc)
    if not doc.get("app_name") and doc.get("app_id"):
        from mino_nexus.resources.project_store import find_app
        app = find_app(str(doc["app_id"]), db=db)
        if app:
            doc["app_name"] = app["name"]
    sns = [str(x).strip() for x in (doc.get("sns") or []) if str(x).strip()]
    sn = str(doc.get("sn") or (sns[0] if sns else ""))
    if sn and sn not in sns:
        sns.insert(0, sn)
    waits = [*public_waits(doc), *public_account_waits(doc), *public_dispatch_waits(doc)]
    task = {
        "task_id": doc.get("run_id") or doc.get("task_id") or "",
        "client_request_id": doc.get("client_request_id") or "",
        "execution_kind": doc.get("execution_kind", "case"),
        **({"workspace": doc.get("workspace", "")} if doc.get("execution_kind") == "debug" else {}),
        "derived_from": doc.get("derived_from") or "",
        "execution_policy": copy.deepcopy(doc.get("execution_policy") or {}),
        "run_id": doc.get("run_id") or "",
        "app_id": doc.get("app_id") or "",
        "app_name": doc.get("app_name") or "",
        "project_id": doc.get("project_id") or "",
        "source_context": copy.deepcopy(doc.get("source_context") or {}),
        "debug_origin": copy.deepcopy(doc.get("debug_origin") or {}),
        "workflow_binding": copy.deepcopy(doc.get("workflow_binding") or {}),
        "report_url": _report_url(doc, db=db),
        "cancel_requested": bool(doc.get("cancel_requested")),
        "execution_pending": task_is_live(doc),
        "waiting_resources": waits,
        "resource_wait_only": only_resource_waits(doc, waits),
        "run_type": doc.get("run_type") or "manual",
        "sn": sn,
        "sns": sns,
        "coverage": doc.get("coverage") or "once",
        "platform": doc.get("platform") or "android",
        "platforms_by_sn": dict(doc.get("platforms_by_sn") or {}),
        "env_profile": doc.get("env_profile") or "",
        "env_surface": doc.get("env_surface") or "",
        "action_scheme": normalize_action_scheme(doc.get("action_scheme")),
        "resource_isolated": bool(unresolved(doc) or doc.get("resource_isolated")
                                  or any(case.get("resource_isolated") for case in doc.get("cases") or [])
                                  or any(wait.get("verification_state") == "timed_out" for wait in waits)),
        "resource_resolution": copy.deepcopy(doc.get("resource_resolution")),
        "isolation_exit": copy.deepcopy(doc.get("isolation_exit")),
        "package": doc.get("package") or "",
        "requirement_id": doc.get("requirement_id") or "",
        "release_id": doc.get("release_id") or "",
        "slot_id": doc.get("slot_id") or "",
        "status": doc.get("status") or "running",
        "total": doc.get("total") or 0,
        "requested_total": doc.get("requested_total", doc.get("total") or 0),
        "skipped_cases": copy.deepcopy(doc.get("skipped_cases") or []),
        "execution_selection": copy.deepcopy(doc.get("execution_selection") or {}),
        "completed": doc.get("completed") or 0,
        "passed": doc.get("passed") or 0,
        "failed": doc.get("failed") or 0,
        "blocked": doc.get("blocked") or 0,
        "declined": doc.get("declined") or 0,
        "skipped": doc.get("skipped") or 0,
        "revision": doc.get("revision") or "",
        "repo_url": doc.get("repo_url") or "",
        "repo_branch": doc.get("repo_branch") or "",
        "untestable": doc.get("untestable") or 0,
        "progress": doc.get("progress") or 0,
        "pass_rate": doc.get("pass_rate"),
        "statistics": copy.deepcopy(doc["statistics"]),
        "result_status": doc["statistics"]["result_status"],
        "executed": doc["executed"], "not_run": doc["not_run"],
        "execution_unknown": doc["execution_unknown"],
        "cancelled": doc["cancelled"], "unverified": doc["unverified"],
        "error": doc.get("error") or "",
        "provider_name": doc.get("provider_name") or "",
        "model_name": doc.get("model_name") or "",
        "started_at": doc.get("started_at") or "",
        "finished_at": doc.get("finished_at") or None,
        "busy": task_is_live(doc),
        "current_case_id": doc.get("current_case_id") or "",
        "title": doc.get("title") or "",
        "engine": doc.get("engine") or "agent",
        "execution_mode": doc.get("execution_mode") or "",
        "boot_ms": int(doc.get("boot_ms") or 0),
        "boot_phases": list(doc.get("boot_phases") or []),
        "allure_report": copy.deepcopy(doc.get("allure_report") or {}),
        "case_matrix": copy.deepcopy(doc.get("case_matrix") or {}),
    }
    cases = [c for c in (doc.get("cases") or []) if isinstance(c, dict)]
    if any(c.get("record_source") == "scout" for c in cases):
        from mino_nexus.resources.scout_record_store import for_task
        from mino_nexus.platform.identity import execution_user
        with execution_user(str(doc.get("owner_user_id") or doc.get("plugin_user_id") or "")):
            index = {row["session_id"]: row for row in for_task(str(doc.get("run_id") or ""))}
        for case in cases:
            record = index.get(case.get("session_id"))
            if record:
                case.update(status_sync_at=record["updated_at"], summary_version=record["summary_version"],
                            detail_availability=record["summary"].get("detail_availability", "pending"))
    render = _public_case if include_cases else _case_brief
    # Compute against the full admitted case, before summary filtering removes evidence.
    task["cases"] = [
        {**render(case), "result_status": result(case, doc),
         "resource_isolated": bool(case.get("resource_isolated"))}
        for case in cases
    ]
    if not task["title"] and cases:
        names = [str(c.get("name") or c.get("case_id") or "").strip() for c in cases]
        names = [n for n in names if n]
        if len(names) == 1:
            task["title"] = names[0]
        elif names:
            task["title"] = f"{names[0]} 等 {len(cases)} 条"
    if include_cases:
        from mino_nexus.contract.case_receipts import project
        task["observability"] = project(task)
    return task


_CASE_BRIEF_KEYS = (
    "case_id", "name", "title", "sn", "status", "summary", "report_run_id", "matrix_variant_id",
    "session_id", "duration_ms", "attempt_id", "record_source", "record_node_id",
    "detail_availability", "status_sync_at", "summary_version", "assertions", "source_coverage",
    "phases", "elapsed_ms", "module", "platform", "hitl", "test_report", "run_purpose",
    "execution_started", "started_at", "finished_at", "sealed", "last_event_seq", "reason_code", "source_hash", "contract_hash", "source_text_hash", "case_body_started", "execution_evidence", "script_path", "revision",
    "failure_stage", "case_step", "session_state", "session_age_ms", "command", "active_command",
)


def _case_display_title(case: dict[str, Any]) -> str:
    return str(case.get("title") or case.get("name") or case.get("case_id") or "").strip()


def _case_brief(case: dict[str, Any]) -> dict[str, Any]:
    out = {k: case.get(k) for k in _CASE_BRIEF_KEYS}
    out["title"] = _case_display_title(case)
    out["elapsed_ms"] = int(case.get("elapsed_ms") or 0)
    out["hitl"] = bool(case.get("hitl"))
    duration = case.get("duration_ms")
    out["duration_ms"] = int(duration) if isinstance(duration, int) else None
    out["session_id"] = str(case.get("session_id") or "") or None
    return out


def _public_case(case: dict[str, Any]) -> dict[str, Any]:
    """详情接口：保留用例原文，执行轨迹单独放 engine_steps。"""
    row = dict(case)
    row.pop("runtime_account_selectors", None)
    row["title"] = _case_display_title(row)
    leaked = [x for x in (row.get("steps") or []) if looks_like_engine_step(x)]
    if leaked and not row.get("engine_steps"):
        row["engine_steps"] = leaked
    if leaked:
        row["steps"] = spec_lines(row.get("steps"))
    row.setdefault("engine_steps", [])
    return row


def app_summary(aid: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    running = [r for r in rows if task_is_live(r)]
    latest = rows[0] if rows else {}
    task = to_task_json(latest, include_cases=False) if latest else {}
    return {
        "app_id": aid,
        "running_count": len(running),
        "latest_task_id": task.get("task_id") or "",
        "status": task.get("status") or "",
        "completed": task.get("completed") or 0,
        "total": task.get("total") or 0,
        "started_at": task.get("started_at"),
        "pass_rate": task.get("pass_rate"),
        "last_status": task.get("status") or "",
        "last_task_id": task.get("task_id") or "",
        "last_started_at": task.get("started_at"),
        "last_pass_rate": task.get("pass_rate"),
        "statistics": task.get("statistics"),
        "result_status": task.get("result_status"),
        "total_count": len(rows),
    }
