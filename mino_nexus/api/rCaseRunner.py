"""CaseRunner：启动、取消、重跑任务。会话轨迹的读接口在 rObserve。"""
from __future__ import annotations

from typing import Any, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from mino_nexus.resources.device_admission import ResourceBusy
from mino_nexus.resources.queue_deadline import DEFAULT_QUEUE_TIMEOUT_SEC, MAX_QUEUE_TIMEOUT_SEC
from pydantic import BaseModel, ConfigDict, Field, model_validator

from mino_nexus.resources import project_store as ps
from mino_nexus.casework import run_store
from mino_nexus.casework.workflow_gate import RunScopeRejected
from mino_nexus.core.http_util import ok
from mino_nexus.loop import case_runner as cr
from mino_nexus.loop.observe.agent_stream import emit_testing_task
from mino_nexus.loop.web.web_env import release_devices_for_run
from mino_nexus.api.deps import current_session, require_project_write
from mino_nexus.api.observation_transport import ObservationStreamResponse, observation_response
from mino_nexus.resources.ui_devices import ui_devices
from mino_nexus.core.slots import web_lane_snapshot

from mino_nexus.api.native_web import router as native_router

router = APIRouter(prefix="/case-runner", tags=["CaseRunner"])
router.include_router(native_router)


class DebugStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app_id: str
    sn: str
    node_id: str
    app_key: str
    workspace: str
    client_request_id: str = Field(min_length=1, max_length=160)
    project_id: str = ""
    env_profile: str = ""
    env_surface: str = ""


class DebugControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_request_id: str = ""
    workflow_id: str = ""
    case_id: str = ""
    code: str = ""
    script_path: str = ""
    workspace_hash: str = ""
    stage: str = "draft"
    evidence_request_id: str = ""
    checkpoint_id: str = ""
    timeout_sec: float = Field(default=60, ge=1, le=3600)
    after_version: int = Field(default=0, ge=0)
    wait_timeout_sec: float = Field(default=20, ge=0, le=30)
    terminal_only: bool = Field(default=False, strict=True)
    review_unknown: bool = Field(default=False, strict=True)


def _busy_detail(exc) -> dict:
    """One structured refusal shape for formal runs and local debug sessions."""
    from mino_nexus.resources.resource_claim_tx import admission_block
    block = admission_block(getattr(exc, "busy_task_id", ""), getattr(exc, "sn", ""))
    # A refusal computed at the refusal point is more precise than one
    # reconstructed later (e.g. a Web lane pool snapshot with no write-safety
    # ledger). Prefer its code/capacity and keep the ledger only as fallback.
    own_code = str(getattr(exc, "reason_code", "") or "")
    # ``resource_busy`` is ResourceBusy's constructor default, not a finding.
    # Let the holder ledger supply the precise code (write_outcome_unknown /
    # write_safety_isolated) instead of masking it with the generic default.
    if own_code == "resource_busy":
        own_code = ""
    # A generic ResourceBusy also carries constructor defaults for retryability.
    # When the ledger is the only precise source, those defaults must not turn an
    # isolation hold into a retryable conflict.
    precise = bool(own_code)
    own_capacity = getattr(exc, "capacity", None) or {}
    return {"operation_started": False, "message": "device busy", "busy_task_id": getattr(exc, "busy_task_id", ""),
            "sn": getattr(exc, "sn", ""),
            "reason": own_code if own_code.startswith(("web_", "resource_")) else (block.get("reason") or "resource_busy"),
            "reason_code": own_code or block.get("reason_code") or "resource_busy",
            "decision": block.get("decision") or "blocked",
            "retryable": (getattr(exc, "retryable", True) if precise
                          else block.get("retryable", True)),
            "retry_after_sec": (getattr(exc, "retry_after_sec", None) if precise
                                else block.get("retry_after_sec")),
            "wait_condition": ((getattr(exc, "wait_condition", "") or block.get("wait_condition"))
                               if precise else (block.get("wait_condition") or "")
                               ) or "",
            "required_action": block.get("required_action") or "",
            "conflict_key": getattr(exc, "conflict_key", "") or block.get("conflict_key") or getattr(exc, "sn", ""),
            "capacity": own_capacity or block.get("capacity") or {},
            "reason_detail": block.get("reason_detail") or {}}


def _web_full_detail(exc) -> dict:
    from mino_nexus.resources.resource_claim_tx import web_capacity
    return {"operation_started": False, "message": "web parallel full", "sn": exc.sn, "active": exc.active, "max": exc.limit,
            "reason": "web_parallel_full", "reason_code": "web_parallel_full",
            "decision": "blocked", "retryable": True, "retry_after_sec": 15,
            "wait_condition": "等待任一并行 lane 释放后重试", "conflict_key": exc.sn,
            "capacity": web_capacity(exc.sn)}


@router.post("/debug")
def start_debug(body: DebugStartRequest, sess: dict = Depends(current_session)):
    from mino_nexus.loop.debug_cases import DebugCallError, start
    try:
        app = ps.require_app(body.app_id)
        require_project_write(str(app.get("project_id") or ""), sess)
        return ok(start(app, body.model_dump()))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="App not found") from exc
    except (cr.DeviceBusy, ResourceBusy) as exc:
        # Local authoring binds the same admission. A debug refusal must keep the
        # same 409 decision/capacity payload as a formal run; a plain 422 would
        # hide the conflict and invite blind retries.
        raise HTTPException(status_code=409, detail=_busy_detail(exc)) from exc
    except cr.WebSlotFull as exc:
        raise HTTPException(status_code=409, detail=_web_full_detail(exc)) from exc
    except DebugCallError as exc:
        raise HTTPException(
            status_code=504 if exc.transport else 409,
            detail={"reason_code": exc.reason_code, "message": exc.message, "transport": exc.transport},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"reason_code": str(exc), "message": str(exc)}) from exc


@router.post("/debug/{session_id}/wait")
async def wait_debug(request: Request, session_id: str, body: DebugControlRequest, _sess: dict = Depends(current_session)):
    from mino_nexus.loop.debug_cases import DebugCallError, wait
    from mino_nexus.core.wait_signals import WaitCapacity

    async def read():
        try:
            return ok(await wait(session_id, body.model_dump()))
        except WaitCapacity as exc:
            raise HTTPException(status_code=429, detail={"reason_code": "wait_capacity_exhausted", "retry_after": 2},
                                headers={"Retry-After": "2"}) from exc
        except DebugCallError as exc:
            raise HTTPException(status_code=504 if exc.transport else 409,
                detail={"reason_code": exc.reason_code, "message": exc.message, "transport": exc.transport}) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail={"reason_code": str(exc), "message": str(exc)}) from exc

    return await observation_response(request, read())


@router.post("/debug/{session_id}/{operation}")
def control_debug(session_id: str, operation: str, body: DebugControlRequest, _sess: dict = Depends(current_session)):
    from mino_nexus.loop.debug_cases import DebugCallError, control
    try:
        return ok(control(session_id, operation, body.model_dump()))
    except DebugCallError as exc:
        raise HTTPException(
            status_code=504 if exc.transport else 409,
            detail={"reason_code": exc.reason_code, "message": exc.message, "transport": exc.transport},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail={"reason_code": str(exc), "message": str(exc)}) from exc


class CaseResultsBody(BaseModel):
    app_id: str
    case_ids: list[str] = Field(default_factory=list, max_length=200)
    history_limit: int = Field(default=20, ge=1, le=100)


@router.post("/case-results")
def case_results(body: CaseResultsBody, _sess: dict = Depends(current_session)):
    try:
        app = ps.require_app(body.app_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="App not found") from exc
    from mino_nexus.casework.case_store import get_case_ids

    allowed = set(get_case_ids(str(app.get("project_id") or ""), body.case_ids))
    case_ids = [cid for cid in body.case_ids if cid in allowed]
    from mino_nexus.casework.failure_analysis import analyze_app_history
    from mino_nexus.core.protocol import validate_failure_analysis

    analysis = analyze_app_history(
        body.app_id, case_ids=case_ids, history_limit=body.history_limit,
    )
    validate_failure_analysis(analysis)
    return ok({
        "items": run_store.last_case_results(body.app_id, case_ids),
        "failure_analysis": analysis,
    })


def _plugin_user(sess: dict[str, Any]) -> str:
    return str(sess.get("user_id") or "").strip()



class RunRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    app_id: str = ""
    client_request_id: str = Field(default="", max_length=160)
    sn: str = ""
    sns: Optional[List[str]] = None
    pool_tags: List[str] = Field(default_factory=list, max_length=16)
    coverage: str = ""
    platform: str = "android"
    case_ids: Optional[List[str]] = None
    include_tags: List[str] = Field(default_factory=list, max_length=32)
    exclude_tags: List[str] = Field(default_factory=list, max_length=32)
    start_index: int = 0
    async_exec: bool = True
    use_persisted_baseline: bool = True
    use_cache: bool = True
    run_type: str = "manual"
    slot_id: str = ""
    requirement_id: str = ""
    release_id: str = ""
    provider_id: str = ""
    playwright_headless: bool = True
    env_profile: str = ""
    env_surface: str = ""
    revision: str = ""
    expected_build: str = Field(default="", max_length=200)
    workflow_id: str = Field(default="", max_length=120)
    plan_part_id: str = Field(default="", max_length=80)
    rerun_request_id: str = Field(default="", max_length=128)
    rerun_base_run_id: str = Field(default="", max_length=160)
    script_targets: Optional[List["ScriptTarget"]] = None
    case_inputs: dict = Field(default_factory=dict)
    case_matrix: dict = Field(default_factory=dict)
    quality_baseline_id: str = Field(default="", max_length=200)
    quality_context_id: str = Field(default="", max_length=200)
    source_context: dict = Field(default_factory=dict)
    debug_origin: dict = Field(default_factory=dict)
    # 0 keeps the per-case default; a positive value caps every case in this
    # run after matrix expansion. Data-sweep runs use a short cap so one
    # stuck product cannot consume the whole batch window.
    case_wall_budget_sec: int = Field(default=0, ge=0, le=86400)
    run_wall_budget_sec: int = Field(default=0, ge=0, le=86400)
    queue_timeout_sec: int = Field(default=DEFAULT_QUEUE_TIMEOUT_SEC, ge=1, le=MAX_QUEUE_TIMEOUT_SEC, strict=True)
    max_parallelism: int = Field(default=0, ge=0, le=64)
    phase_budgets: dict[str, int] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_pool_selection(self):
        if self.pool_tags:
            if self.sn.strip() or any(value.strip() for value in self.sns or []):
                raise ValueError("sn/sns 与 pool_tags 互斥，不能同时指定")
            if any(not tag or len(tag) > 64 or any(c.isspace() for c in tag) for tag in self.pool_tags):
                raise ValueError("pool_tag_invalid")
        return self


class ScriptTarget(BaseModel):
    model_config = ConfigDict(extra="ignore")
    requirement_id: str = ""
    case_ids: List[str] = Field(default_factory=list)


class PromoteBaselineRequest(BaseModel):
    run_id: str
    blessed_by: str = "manual"
    notes: str = ""


class TaskAccountTemplateStateBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    account_id: str
    facets: Optional[dict[str, Any]] = None
    env: Optional[str] = None
    display_name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    otp: Optional[str] = None
    note: Optional[str] = None
    case_id: str = ""
    sn: str = ""
    package_id: str = ""
    message: str = ""


@router.get("/devices")
def list_devices(only_online: bool = Query(False), compatible_only: bool = False, app_id: str = "", env_surface: str = "", env_profile: str = "", playwright_headless: bool = True, pool_tags: str = "", _sess: dict = Depends(current_session)):
    from mino_nexus.resources.device_targets import apply_target_identity, evaluate
    app = None
    if app_id:
        try:
            app = ps.require_app(app_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="App not found") from exc
    rows = ui_devices()
    required_tags = {t.strip() for t in str(pool_tags or "").split(",") if t.strip()}
    if required_tags:
        rows = [
            row for row in rows
            if required_tags.issubset({str(t or "").strip() for t in (row.get("pool_tags") or []) if str(t or "").strip()})
        ]
    if compatible_only and app is not None:
        from mino_nexus.resources.device_targets import target_channel

        compatible = []
        for row in rows:
            try:
                target_channel(app, row, surface=env_surface, profile=env_profile)
            except (ValueError, KeyError):
                continue
            compatible.append(row)
        rows = compatible
    items = [evaluate(row, app=app, surface=env_surface, profile=env_profile, headless=playwright_headless) for row in rows]
    if only_online:
        items = [d for d in items if d.get("status") == "online"]
    running = run_store.running_index()
    for row in items:
        sn = str(row.get("sn") or "")
        plat = str(row.get("platform") or row.get("device_type") or row.get("type") or "")
        from mino_nexus.runtime.run_context import is_web_slot

        ids = running.get(sn) or []
        if is_web_slot(sn, plat):
            from mino_nexus.resources.node_registry import get_registry

            node, _ = get_registry().resolve(sn)
            workload = next(
                (item for item in (node.device_workload if node else [])
                 if item.sn == sn and item.lanes_total is not None),
                None,
            )
            pool = web_lane_snapshot(workload, fallback_active=len(ids))
            row["active_run_count"] = pool["active"]
            row["web_parallel_max"] = pool["usable"]
            row["web_parallel_free"] = pool["free"]
            row["web_lanes_total"] = pool["total"]
            row["web_lanes_quarantined"] = pool["quarantined"]
            row["web_lanes_reported"] = pool["reported"]
            row["web_parallel_full"] = pool["full"]
            row["busy_task_id"] = ""
        else:
            row["active_run_count"] = 0
            row["web_parallel_max"] = 0
            row["web_parallel_full"] = False
            row["busy_task_id"] = ids[0] if ids else ""
    # 槽位与运行索引必须先按物理 SN 统计，最后才把 Agent 可见身份切到应用维度。
    items = [apply_target_identity(row, app=app, surface=env_surface, profile=env_profile) for row in items]
    return ok({"count": len(items), "items": items})


@router.post("/run")
def run_cases(body: RunRequest, sess: dict = Depends(current_session)):
    if not str(body.app_id or "").strip():
        raise HTTPException(status_code=400, detail="缺少 app_id")
    try:
        app = ps.require_app(body.app_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="App not found") from exc
    require_project_write(str(app.get("project_id") or ""), sess)
    from mino_nexus.resources import repo_apps
    if repo_apps.has_app(str(app.get("project_id") or ""), str(app.get("id") or body.app_id)) is False:
        raise HTTPException(status_code=400, detail={
            "reason_code": "app_not_in_repo_config", "operation_started": False,
            "message": "仓库应用清单里没有 app_id 为这个应用的条目；改了 config.yaml 请先 push 并调用 repo_apps_sync"})
    cov = str(body.coverage or "").strip().lower()
    if cov not in ("", "once", "per_device"):
        raise HTTPException(status_code=400, detail="coverage 必须是 once 或 per_device")
    revision = str(body.revision or "").strip()
    try:
        snapshot = cr.run_cases(
            app,
            sn=body.sn,
            sns=body.sns,
            pool_tags=body.pool_tags,
            coverage=cov,
            platform=body.platform or "android",
            case_ids=body.case_ids,
            include_tags=body.include_tags,
            exclude_tags=body.exclude_tags,
            start_index=body.start_index or 0,
            async_exec=body.async_exec,
            run_type=(body.run_type or "manual").lower(),
            requirement_id=body.requirement_id or "",
            release_id=body.release_id or "",
            slot_id=body.slot_id or "",
            provider_id=str(body.provider_id or "").strip(),
            playwright_headless=bool(body.playwright_headless),
            env_profile=str(body.env_profile or "").strip(),
            env_surface=str(body.env_surface or "").strip(),
            plugin_user_id=_plugin_user(sess),
            execution_mode="agent",
            client_request_id=body.client_request_id,
            revision=revision,
            expected_build=body.expected_build,
            workflow_id=str(body.workflow_id or "").strip(),
            plan_part_id=body.plan_part_id,
            rerun_request_id=body.rerun_request_id,
            rerun_base_run_id=body.rerun_base_run_id,
            script_targets=[item.model_dump() for item in body.script_targets] if body.script_targets else None,
            case_inputs=body.case_inputs,
            case_matrix=body.case_matrix,
            case_wall_budget_sec=body.case_wall_budget_sec,
            run_wall_budget_sec=body.run_wall_budget_sec,
            queue_timeout_sec=body.queue_timeout_sec,
            max_parallelism=body.max_parallelism,
            phase_budgets=body.phase_budgets,
            source_context=body.source_context,
            debug_origin=body.debug_origin,
            quality_baseline_id=body.quality_baseline_id,
            quality_context_id=body.quality_context_id,
        )
        return ok(snapshot, msg="回归任务已接单")
    except (cr.DeviceBusy, ResourceBusy) as exc:
        raise HTTPException(status_code=409, detail=_busy_detail(exc)) from exc
    except cr.WebSlotFull as exc:
        raise HTTPException(status_code=409, detail=_web_full_detail(exc)) from exc
    except cr.UiNotCoverable as exc:
        raise HTTPException(
            status_code=409 if exc.compilation_jobs else 400,
            detail={"message": str(exc), "operation_started": False, "blocked": exc.blocked, "compilation_jobs": exc.compilation_jobs},
        ) from exc
    except RunScopeRejected as exc:
        raise HTTPException(status_code=400, detail={"operation_started": False, "reason_code": exc.reason_code, "message": str(exc)}) from exc
    except ValueError as exc:
        reason = str(exc)
        if reason == 'quality_baseline_required':
            raise HTTPException(status_code=400, detail={'reason_code':reason}) from exc
        if body.quality_baseline_id and reason.startswith(('quality_', 'baseline_')):
            raise HTTPException(status_code=409, detail={'reason_code':reason}) from exc
        raise HTTPException(status_code=400, detail=reason) from exc


@router.get("/runs")
def list_runs(limit: int = Query(30), app_id: str = "", _sess: dict = Depends(current_session)):
    rows = run_store.list_runs(limit=limit, app_id=(app_id or "").strip())
    return ok({"runs": [run_store.to_task_json(r, include_cases=False) for r in rows], "limit": limit})


@router.get("/run/{run_id:path}")
def get_run(run_id: str, _sess: dict = Depends(current_session)):
    doc = run_store.get(run_id)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"run not found: {run_id}")
    return ok(run_store.to_task_json(doc))


@router.get("/tasks/summary")
def tasks_summary(app_ids: str = Query(""), _sess: dict = Depends(current_session)):
    ids = [a.strip() for a in (app_ids or "").split(",") if a.strip()]
    return ok({"items": run_store.summary_for_apps(ids)})


@router.get("/tasks")
def list_tasks(
    app_id: str = "",
    status: str = "",
    limit: int = 50,
    offset: int = 0,
    summary: bool = False,
    _sess: dict = Depends(current_session),
):
    return ok(run_store.list_tasks(app_id=app_id, status=status, limit=limit, offset=offset, summary=summary))


@router.get("/tasks/{task_id}")
def get_task(task_id: str, _sess: dict = Depends(current_session)):
    doc = run_store.get(task_id)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"task not found: {task_id}")
    return ok(run_store.to_task_json(doc))


@router.get("/tasks/{task_id}/sheet-results")
def task_sheet_results(task_id: str, _sess: dict = Depends(current_session)):
    from mino_nexus.assistant.task_sheet_results import get_status
    from mino_nexus.platform.identity import require_user_id
    try:
        return ok(get_status(require_user_id(), task_id))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/sheet-results/reconcile")
def reconcile_task_sheet_results(task_id: str, _sess: dict = Depends(current_session)):
    from mino_nexus.assistant.task_sheet_results import get_status
    from mino_nexus.platform.identity import require_user_id
    try:
        return ok(get_status(require_user_id(), task_id, reconcile=True))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/account-claims/{session_id}/{claim_request_id}")
def account_claim_receipt(session_id: str, claim_request_id: str, _sess: dict = Depends(current_session)):
    from mino_nexus.resources.account_claim_receipts import read_owned
    try:
        return ok(read_owned(session_id, claim_request_id))
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="account_claim_not_found") from exc


@router.get("/tasks/{task_id}/snapshot")
def task_snapshot(task_id: str, status: str = "", phase: str = "", phase_status: str = "", offset: int = Query(0, ge=0),
                  limit: int = Query(20, ge=1, le=200), view: str = Query("page", pattern="^(summary|page|reconciliation)$"), _sess: dict = Depends(current_session)):
    from mino_nexus.casework.task_snapshot import snapshot
    doc = run_store.get(task_id)
    if doc is None:
        raise HTTPException(status_code=404, detail={'reason_code': 'task_not_found',
            'task_id_kind': 'scout_execution_task_id',
            'hint': 'task_id 不是 Agent 看板 ID；若传入 agent_task_id，请用 agent_task_get(task_id=该 ID)。',
            'agent_task_id_semantics': 'agent_task_id 只绑定所属看板，task_id 仍须来自原 Scout 派发回执。'})
    try:
        return ok(snapshot(doc, status=status, phase=phase, phase_status=phase_status, offset=offset, limit=limit, view=view))
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc


@router.get("/tasks/{task_id}/wait")
async def wait_task(request: Request, task_id: str,
                    after_version: str = Query("", max_length=64, pattern="^$|^[a-f0-9]{64}$"),
                    timeout_sec: float = Query(20, ge=0, le=30), _sess: dict = Depends(current_session)):
    from mino_nexus.casework.task_snapshot import wait
    from mino_nexus.core.wait_signals import WaitCapacity

    async def read():
        try:
            result = await wait(task_id, str(_sess["user_id"]), after_version, timeout_sec)
        except WaitCapacity as exc:
            raise HTTPException(status_code=429, detail={"reason_code": "wait_capacity_exhausted", "retry_after": 2},
                                headers={"Retry-After": "2"}) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="task_not_found")
        return ok(result)

    return await observation_response(request, read())


@router.get("/requests/{request_id}")
def request_receipt(request_id: str, _sess: dict = Depends(current_session)):
    receipt = run_store.request_receipt(request_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail="run_request_not_found")
    # This durable admission binds the request to a task, not to a Scout verdict.
    return ok({**receipt, "task_id": receipt["run_id"], "admission_state": "accepted"})


@router.get("/tasks/{task_id}/comparison")
def compare_runs(task_id: str, other_run_id: str = "", _sess: dict = Depends(current_session)):
    from mino_nexus.casework.run_comparison import compare
    try:
        return ok(compare(task_id, other_run_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/tasks/{task_id}/resource-restore-logs")
def list_task_resource_restore_logs(
    task_id: str,
    page: int = 1,
    page_size: int = 30,
    case_id: str = "",
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.account_facet_sync import resolve_task_project_id
    from mino_nexus.resources.resource_allocation_log import ACTION_FACET_UPDATE, list_allocation_logs

    project_id, _app_id, err = resolve_task_project_id(task_id)
    if not project_id:
        raise HTTPException(status_code=400, detail=err or "无法解析项目")
    payload = list_allocation_logs(
        project_id,
        page=page,
        page_size=page_size,
        run_id=str(task_id or "").strip(),
        case_id=str(case_id or "").strip(),
        action=ACTION_FACET_UPDATE,
    )
    payload["project_id"] = project_id
    payload["task_id"] = str(task_id or "").strip()
    return ok(payload)


@router.post("/tasks/{task_id}/resource-restore-logs/{log_id}/restore")
def restore_task_resource_log(
    task_id: str,
    log_id: int,
    _sess: dict = Depends(current_session),
):
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.resource_ops import ResourceAllocationLog
    from mino_nexus.resources.account_facet_sync import resolve_task_project_id, restore_account_from_allocation_log

    project_id, _app_id, err = resolve_task_project_id(task_id)
    if not project_id:
        raise HTTPException(status_code=400, detail=err or "无法解析项目")
    tid = str(task_id or "").strip()
    with session_scope() as db:
        row = (
            db.query(ResourceAllocationLog)
            .filter(ResourceAllocationLog.project_id == project_id, ResourceAllocationLog.id == int(log_id))
            .one_or_none()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="日志不存在")
        if tid and tid not in str(row.run_id or ""):
            raise HTTPException(status_code=400, detail="该日志不属于本任务")
    saved, rerr = restore_account_from_allocation_log(project_id, log_id)
    if not saved:
        raise HTTPException(status_code=400, detail=rerr or "恢复失败")
    return ok({"account_id": str(saved.get("id") or ""), "log_id": log_id, "project_id": project_id}, msg="已从任务资源日志恢复")


@router.patch("/tasks/{task_id}/account-template-state")
def patch_task_account_template_state(
    task_id: str,
    body: TaskAccountTemplateStateBody,
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.account_facet_schema import facets_for_storage
    from mino_nexus.resources.account_facet_sync import FacetLogContext, apply_account_template_state, resolve_task_project_id
    from mino_nexus.resources.accounts.pool_templates import merged_pool_field_defs

    doc = run_store.get(task_id)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"task not found: {task_id}")
    project_id, _app_id, err = resolve_task_project_id(task_id)
    if not project_id:
        raise HTTPException(status_code=400, detail=err or "无法解析项目")
    account_id = str(body.account_id or "").strip()
    if not account_id:
        raise HTTPException(status_code=400, detail="account_id required")
    raw = body.model_dump(exclude_unset=True)
    raw.pop("account_id", None)
    facets = raw.pop("facets", None)
    message = str(raw.pop("message", "") or "执行任务修改模板参数")[:2000]
    case_id = str(raw.pop("case_id", "") or "")[:80]
    sn = str(raw.pop("sn", "") or doc.get("sn") or "")[:64]
    package_id = str(raw.pop("package_id", "") or "")[:120]
    log_ctx = FacetLogContext(
        source="run_task",
        run_id=str(task_id or "")[:80],
        case_id=case_id,
        sn=sn,
        package_id=package_id,
        env=str(raw.get("env") or doc.get("env_profile") or "")[:32],
        message=message,
    )
    row_patch = raw
    if facets is not None:
        env_doc = ps.project_env(project_id)
        stored = facets_for_storage(facets, merged_pool_field_defs(env_doc))
        saved, errors = apply_account_template_state(
            project_id,
            account_id,
            stored_facets=stored,
            row_patch=row_patch or None,
            log_ctx=log_ctx,
        )
    else:
        saved, errors = apply_account_template_state(
            project_id,
            account_id,
            row_patch=row_patch or None,
            log_ctx=log_ctx,
        )
    if not saved:
        raise HTTPException(status_code=400, detail=errors[0] if errors else "同步失败")
    env_doc = ps.project_env(project_id)
    from mino_nexus.resources.accounts.pool_templates import merged_pool_field_defs
    from mino_nexus.resources.project_env import public_test_accounts

    public = public_test_accounts(
        [saved],
        include_password=False,
        pool_field_defs=merged_pool_field_defs(env_doc),
    )[0]
    return ok({"account": public, "project_id": project_id, "warnings": errors}, msg="已同步到号池资源")


@router.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: str, _sess: dict = Depends(current_session)):
    result = run_store.cancel_run(task_id, reason="已取消")
    if not result.get("ok"):
        raise HTTPException(status_code=int(result.get("code") or 404), detail=result.get("reason") or "cancel failed")
    doc = result.get("doc") or run_store.get(task_id) or {}
    if result.get("already"):
        return ok(result, msg="任务已结束")
    if result.get("pending"):
        return ok(result, msg="取消请求已保存，等待 Scout 确认停止")
    sns = list(doc.get("sns") or [])
    head = str(doc.get("sn") or "").strip()
    if head and head not in sns:
        sns = [head, *sns]
    from mino_nexus.resources.device_admission import target_is_reserved
    sns = [sn for sn in sns if target_is_reserved(doc, sn)]
    release_devices_for_run(
        task_id,
        sns=sns,
        platforms_by_sn=doc.get("platforms_by_sn") if isinstance(doc.get("platforms_by_sn"), dict) else {},
    )
    from mino_nexus.casework.run_resource_release import release_run_resource_holdings

    release_run_resource_holdings(doc, run_id=task_id)
    emit_testing_task({
        "event": "task_finished",
        "run_id": task_id,
        "task_id": task_id,
        "status": doc.get("status") or "cancelled",
        "app_id": str(doc.get("app_id") or ""),
    })
    return ok(result, msg="任务已取消")


@router.get("/tasks/{task_id}/write-safety")
def task_write_safety(task_id: str, _sess: dict = Depends(current_session)):
    from mino_nexus.casework.run_safety_status import status
    try:
        return ok(status(task_id))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc


class ReceiptClosureEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    stop_ref: str = Field(min_length=3, max_length=500)
    stop_finding: str = Field(min_length=3, max_length=2000)
    write_ref: str = Field(min_length=3, max_length=500)
    write_finding: str = Field(min_length=3, max_length=2000)
    write_outcome: Literal["no_write", "committed", "not_committed", "mixed_resolved"]


class ReceiptClosureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: str = Field(min_length=1, max_length=200)
    evidence: ReceiptClosureEvidence


class ReceiptClosureApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    stopped: bool = Field(strict=True)
    writes_resolved: bool = Field(strict=True)


def _receipt_closure_call(operation, *args, **kwargs):
    try:
        return ok(operation(*args, **kwargs))
    except (ValueError, PermissionError) as exc:
        code = str(exc)
        status = 404 if code == "record_not_found" else 403 if isinstance(exc, PermissionError) else 409
        raise HTTPException(status_code=status, detail={"reason_code": code}) from exc


def _receipt_closure_admin(sess: dict) -> bool:
    from mino_nexus.platform.auth_store import is_admin_role
    return is_admin_role(str(sess.get("role") or ""))


@router.get("/tasks/{task_id}/receipt-closures/{session_id}")
def get_receipt_closure(task_id: str, session_id: str, _sess: dict = Depends(current_session)):
    from mino_nexus.loop.scout_receipt_closure import inspect
    return _receipt_closure_call(inspect, task_id, session_id, admin=_receipt_closure_admin(_sess))


@router.post("/tasks/{task_id}/receipt-closures/{session_id}")
def submit_receipt_closure(task_id: str, session_id: str, body: ReceiptClosureRequest, _sess: dict = Depends(current_session)):
    from mino_nexus.loop.scout_receipt_closure import submit
    return _receipt_closure_call(submit, task_id, session_id, attempt_id=body.attempt_id, evidence=body.evidence.model_dump())


@router.post("/tasks/{task_id}/receipt-closures/{session_id}/approve")
def approve_receipt_closure(task_id: str, session_id: str, body: ReceiptClosureApproval, _sess: dict = Depends(current_session)):
    from mino_nexus.loop.scout_receipt_closure import approve
    return _receipt_closure_call(approve, task_id, session_id, admin=_receipt_closure_admin(_sess), **body.model_dump())


class ResourceReconcileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_unknown: bool = Field(default=False, strict=True)


class ResourceForceReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=500)
    request_id: str = Field(default="", max_length=160)


@router.post("/tasks/{task_id}/resources/force-release")
def force_release_task_resources(task_id: str, body: ResourceForceReleaseRequest,
                                 _sess: dict = Depends(current_session)):
    from mino_nexus.loop.lease_reaper import force_release_task_resources as release
    from mino_nexus.platform.identity import require_user_id
    try:
        result = release(task_id, reason=body.reason, actor=require_user_id(),
                         request_id=body.request_id)
        message = "任务资源已释放" if not result.get("already_released") else "任务资源此前已释放"
        return ok(result, msg=message)
    except ValueError as exc:
        code = str(exc)
        if code == "task_not_found":
            raise HTTPException(status_code=404, detail={"reason_code": code}) from exc
        raise HTTPException(status_code=409, detail={"reason_code": code}) from exc


@router.post("/tasks/{task_id}/resources/reconcile")
def reconcile_task_resources(task_id: str, body: ResourceReconcileRequest | None = None, _sess: dict = Depends(current_session)):
    from mino_nexus.loop.scout_resource_resolution import reconcile_task_resources as reconcile
    from mino_nexus.loop.scout_record_proxy import RecordReadError
    try:
        return ok(reconcile(task_id, review_unknown=bool(body and body.review_unknown)), msg="任务资源已核验")
    except RecordReadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except ValueError as exc:
        code = str(exc)
        raise HTTPException(status_code=404 if code in {"task_not_found", "record_not_found"} else 409,
                            detail={"reason_code": code}) from exc


@router.get("/baseline/{case_id}")
def get_baseline(case_id: str, _sess: dict = Depends(current_session)):
    return ok({"case_id": case_id, "baseline": None, "prompt_block": "", "note": "基线库尚未搬迁"})


@router.post("/baseline/promote")
def promote_baseline(body: PromoteBaselineRequest, _sess: dict = Depends(current_session)):
    doc = run_store.get(body.run_id)
    if doc is None:
        raise HTTPException(status_code=400, detail="找不到这条 run，无法提升为基线")
    return ok({"ok": True, "run_id": body.run_id, "blessed_by": body.blessed_by, "note": "基线库尚未搬迁，已记下请求"})


@router.post("/tasks/{task_id}/write-safety/recheck")
async def recheck_write_safety(task_id: str, _sess: dict = Depends(current_session)):
    from mino_nexus.loop.run_write_recovery import recover_stopped
    from mino_nexus.loop.scout_record_proxy import RecordReadError
    try:
        return ok(await recover_stopped(task_id))
    except RecordReadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404 if str(exc) == "task_not_found" else 409, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/write-safety/baseline")
async def baseline_write_safety(task_id: str, _sess: dict = Depends(current_session)):
    from mino_nexus.loop.run_write_recovery import confirm_baseline
    from mino_nexus.loop.scout_record_proxy import RecordReadError
    try:
        return ok(await confirm_baseline(task_id))
    except RecordReadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404 if str(exc) == "task_not_found" else 409, detail={"reason_code": str(exc), "message": str(exc)}) from exc


class TestingSettingsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    settings: dict


@router.get("/testing/nodes/{node_id}/settings")
def get_testing_settings(node_id: str, _sess: dict = Depends(current_session)):
    from mino_nexus.loop.testing_configuration import call
    try:
        return ok(call(node_id))
    except PermissionError as exc:
        raise HTTPException(403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc


@router.put("/testing/nodes/{node_id}/settings")
def configure_testing_settings(node_id: str, body: TestingSettingsBody, _sess: dict = Depends(current_session)):
    from mino_nexus.loop.testing_configuration import call
    try:
        return ok(call(node_id, body.settings))
    except PermissionError as exc:
        raise HTTPException(403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/allure")
async def generate_allure_report(request: Request, task_id: str, _sess: dict = Depends(current_session)):
    from mino_nexus.core.wait_signals import WaitCapacity
    from mino_nexus.loop.allure_reports import build_report
    from mino_nexus.loop.scout_record_proxy import RecordReadError

    async def wait():
        try:
            return ok(await build_report(task_id, str(_sess["user_id"])))
        except KeyError as exc:
            raise HTTPException(404, detail="task_not_found") from exc
        except WaitCapacity as exc:
            raise HTTPException(429, detail="report_wait_capacity", headers={"Retry-After": "2"}) from exc
        except TimeoutError as exc:
            raise HTTPException(504, detail="report_generation_pending", headers={"Retry-After": "2"}) from exc
        except ValueError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        except RecordReadError as exc:
            raise HTTPException(exc.status_code, detail=exc.detail) from exc

    return await observation_response(request, wait())


@router.get("/tasks/{task_id}/allure/{filename}")
async def download_allure_report(request: Request, task_id: str, filename: str, report_id: str = "",
                                 _sess: dict = Depends(current_session)):
    from mino_nexus.loop.allure_reports import read_async
    from mino_nexus.loop.scout_record_proxy import RecordReadError

    chunks = None

    async def prepare():
        nonlocal chunks
        try:
            index, chunks = await read_async(task_id, filename, report_id or None)
            # Keep Scout and integrity failures visible as HTTP errors before the first body chunk.
            first = await anext(chunks)
        except KeyError as exc:
            raise HTTPException(404, detail="task_not_found") from exc
        except (ValueError, StopAsyncIteration) as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        except RecordReadError as exc:
            raise HTTPException(exc.status_code, detail=exc.detail) from exc
        prefix = "html" if filename == "index.html" else "archive"
        return ObservationStreamResponse(first, chunks, media_type="text/html" if prefix == "html" else "application/zip",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                     "Content-Disposition": 'attachment; filename="' + filename + '"',
                     "Content-Length": str(index[prefix + "_size_bytes"]),
                     "ETag": '"' + index[prefix + "_sha256"] + '"'})

    response: Response | None = None
    try:
        response = await observation_response(request, prepare())
        return response
    finally:
        if chunks is not None and not isinstance(response, ObservationStreamResponse):
            await chunks.aclose()


@router.get("/tasks/{task_id}/defects")
def task_defects(task_id: str, _sess: dict = Depends(current_session)):
    from mino_nexus.loop.defect_writeback import status
    try:
        return ok(status(task_id))
    except KeyError as exc:
        raise HTTPException(404, detail="task_not_found") from exc
    except ValueError as exc:
        raise HTTPException(502, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/defects/sync")
def synchronize_task_defects(task_id: str, _sess: dict = Depends(current_session)):
    from mino_nexus.loop.defect_writeback import status
    try:
        return ok(status(task_id, synchronize=True))
    except KeyError as exc:
        raise HTTPException(404, detail="task_not_found") from exc
    except ValueError as exc:
        raise HTTPException(502, detail=str(exc)) from exc
