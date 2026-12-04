"""助手：绑定、档案、轨迹、订阅、MCP token。UI（Workbench）打这里。

这里的接口都是「用户管理自己的助手」，用普通登录会话鉴权。
"""
from __future__ import annotations

import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from mino_nexus.core.http_util import ok
from mino_nexus.api.deps import current_session
from mino_nexus.assistant import store as store
from mino_nexus.assistant import store as assistant_store
from mino_nexus.resources.node_registry import get_registry

router = APIRouter(prefix="/assistant", tags=["Assistant"])


class WorkflowBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    project_id: str | None = None
    answer: str | None = None
    context_id: str | None = None
    category: str | None = None
    content: str | None = None
    reference: str | None = None
    affected_units: list[str] | None = None
    final: bool | None = None
    closeout: str | None = None
    scope: str | None = None
    source_read_id: str | None = None
    expected_units: list[str] | None = None
    units: list[str] | None = None
    requirement_id: str | None = None
    selection: dict[str, Any] | None = None
    source: dict[str, Any] | None = None
    target_matrix: list[dict[str, Any]] | None = None
    reuse_plan: dict[str, Any] | list[dict[str, Any]] | None = None
    stage_budget: int | None = None
    total_budget: int | None = None
    stage_time_budget_sec: int | None = None
    total_time_budget_sec: int | None = None
    attempt_id: str | None = None
    unit: str | None = None
    stage: str | None = None
    action: str | None = None
    writes: bool | None = None
    repair_script: bool | None = None
    evidence: list[str] | None = None
    blocker: str | None = None
    outcome: str | None = None
    task_id: str | None = None
    write_outcome: str | None = None
    note: str | None = None
    help_request: dict[str, Any] | None = None
    disposition: str | None = None
    finding: dict[str, Any] | None = None
    calibration: dict[str, Any] | None = None
    review: dict[str, Any] | None = None
    change: dict[str, Any] | None = None
    reuse: dict[str, Any] | None = None
    investigation_scope: dict[str, str] | None = None
    time_budget_policy: str | None = None
    dependency: dict[str, Any] | None = None
    verification_plan: dict[str, Any] | None = None
    wake: dict[str, Any] | None = None
    testing_plan: dict[str, Any] | None = None
    execution: dict[str, Any] | None = None
    script_path: str | None = None
    script_revision: str | None = None
    environment: str | None = None
    request_id: str | None = None
    expected_revision: int | None = None
    execution_policy: dict[str, Any] | None = None
    standards: dict[str, Any] | None = None


def _workflow(uid: str, workflow_id: str, operation: str, args: dict):
    from mino_nexus.assistant.agent_workflow import operate
    from mino_nexus.platform.identity import execution_user
    try:
        with execution_user(uid):
            result = operate(uid, workflow_id, operation, args)
            if operation == 'get' and args.get('section') == 'work_package':
                from mino_nexus.assistant.workflow_work_package import add_current_resources
                result = add_current_resources(result)
            return ok(result)
    except ValueError as exc:
        status_code = 404 if str(exc) in {"Unknown workflow", "source_read_missing"} else 422
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc


@router.get("/workflows")
def get_workflows(project_id: str = "", limit: int = Query(50, ge=1, le=100),
                  offset: int = Query(0, ge=0), sess: dict = Depends(current_session)):
    from mino_nexus.assistant.agent_workflow import list_workflows
    return ok(list_workflows(_uid(sess), project_id, limit, offset))


@router.get("/workflows/{workflow_id}")
def get_workflow(workflow_id: str, section: str = '', cursor: str = '', report_id: str = '',
                 limit: int = Query(20, ge=1, le=100), case_order: str = 'locked',
                 environment: str = '', app_id: str = '', surface: str = '', writeback_case_id: str = '',
                 expected_sheet_id: str = '', expected_spreadsheet_token: str = '', quality_context_id: str = '',
                 rerun_case_ids: list[str] | None = Query(None, min_length=1, max_length=1000),
                 rerun_request_id: str = Query('', max_length=128),
                 sess: dict = Depends(current_session)):
    from mino_nexus.assistant.workflow_execution_view import validate_rerun_query
    try:
        validate_rerun_query({'section': section, 'cursor': cursor, 'report_id': report_id,
                             'rerun_case_ids': rerun_case_ids, 'rerun_request_id': rerun_request_id})
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _workflow(_uid(sess), workflow_id, 'get', {'quality_context_id': quality_context_id, 'section': section, 'cursor': cursor, 'limit': limit, 'report_id': report_id,
        'case_order': case_order, 'environment': environment, 'app_id': app_id, 'surface': surface, 'writeback_case_id': writeback_case_id,
        'expected_sheet_id': expected_sheet_id, 'expected_spreadsheet_token': expected_spreadsheet_token,
        'rerun_case_ids': rerun_case_ids, 'rerun_request_id': rerun_request_id})


class SheetWritebackBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    app_id: str = Field(min_length=1, max_length=128)
    environment: str = Field(min_length=1, max_length=128)
    surface: str = Field(default='', max_length=128)
    sheet_id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,128}$')
    spreadsheet_token: str = Field(pattern=r'^[A-Za-z0-9_-]{1,128}$')
    result_column: str = Field(pattern=r'^[A-Z]{1,3}$')
    result_header: str = Field(min_length=1, max_length=120)
    note: str = Field(default='', max_length=2000)


@router.post("/workflows/{workflow_id}/sheet-writeback/{case_id}")
def apply_sheet_writeback(workflow_id: str, case_id: str, body: SheetWritebackBody,
                         sess: dict = Depends(current_session)):
    from mino_nexus.contract.native_integrations import retired
    raise HTTPException(status_code=410, detail=retired())


@router.get("/workflows/{workflow_id}/sheet-writeback/{case_id}")
def reconcile_sheet_writeback(workflow_id: str, case_id: str, writeback_id: str = '',
                             sess: dict = Depends(current_session)):
    from mino_nexus.assistant.workflow_sheet_writeback import recover
    from mino_nexus.platform.identity import execution_user
    owner = _uid(sess)
    try:
        with execution_user(owner):
            return ok(recover(owner, workflow_id, case_id, writeback_id))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


class SheetOutputPreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task_id: str = Field(min_length=1, max_length=128)
    output_read_id: str = Field(min_length=1, max_length=128)


class SheetOutputBindBody(SheetOutputPreviewBody):
    event_id: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=1)
    proof_hash: str = Field(pattern=r'^[0-9a-f]{64}$')
    confirm_equivalent_output: bool


def _sheet_output(owner, workflow_id, body, *, commit):
    from mino_nexus.assistant.workflow_sheet_binding import operate
    from mino_nexus.platform.identity import execution_user
    try:
        with execution_user(owner):
            return ok(operate(owner, workflow_id, body.model_dump(), commit=commit))
    except ValueError as exc:
        code = str(exc)
        status = 404 if code == 'Unknown workflow' else 409 if code in {
            'sheet_output_revision_conflict', 'sheet_output_proof_conflict',
            'sheet_output_event_conflict', 'sheet_output_binding_immutable'} else 422
        raise HTTPException(status_code=status, detail=code) from exc


@router.get("/workflows/{workflow_id}/sheet-output")
def get_sheet_output(workflow_id: str, sess: dict = Depends(current_session)):
    from mino_nexus.assistant.workflow_sheet_binding import get_binding
    from mino_nexus.platform.identity import execution_user
    owner = _uid(sess)
    try:
        with execution_user(owner):
            return ok(get_binding(owner, workflow_id))
    except ValueError as exc:
        raise HTTPException(status_code=404 if str(exc) == 'Unknown workflow' else 422, detail=str(exc)) from exc


@router.post("/workflows/{workflow_id}/sheet-output/preview")
def preview_sheet_output(workflow_id: str, body: SheetOutputPreviewBody,
                         sess: dict = Depends(current_session)):
    return _sheet_output(_uid(sess), workflow_id, body, commit=False)


@router.post("/workflows/{workflow_id}/sheet-output/bind")
def bind_sheet_output(workflow_id: str, body: SheetOutputBindBody,
                      sess: dict = Depends(current_session)):
    return _sheet_output(_uid(sess), workflow_id, body, commit=True)


class CalibrationCandidatesBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    unit: str = Field(min_length=1, max_length=128)
    investigation_scope: dict[str, str]
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)


@router.post("/workflows/{workflow_id}/calibration-candidates")
def calibration_candidates(workflow_id: str, body: CalibrationCandidatesBody,
                           sess: dict = Depends(current_session)):
    from mino_nexus.assistant.workflow_calibration_reuse import candidates
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.agent_workflow import AgentWorkflow
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.platform.quality_access import project_actor
    owner = _uid(sess)
    try:
        with execution_user(owner), session_scope() as db:
            row = db.get(AgentWorkflow, (owner, workflow_id))
            if not row:
                raise HTTPException(status_code=404, detail='Unknown workflow')
            project_actor(db, row.state['project_id'])
            return ok(candidates(db, row.state, owner, unit=body.unit, target=body.investigation_scope,
                                 context=body.investigation_scope, offset=body.offset, limit=body.limit))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/workflows/{workflow_id}/{operation}")
def update_workflow(workflow_id: str, operation: str, body: WorkflowBody, request: Request, sess: dict = Depends(current_session)):
    if operation not in {"bootstrap", "draft", "init", "start", "finish", "resolve", "answer", "context", "report", "finding", "calibration", "calibration-review", "calibration-change", "calibration-reuse", "dependency", "plan", "schedule", "execution", "script-binding"}:
        raise HTTPException(status_code=404, detail="Unknown operation")
    if operation == 'calibration-review':
        from mino_nexus.core.http_util import bearer
        if store.is_api_token(bearer(request.headers.get('authorization', ''))):
            raise HTTPException(status_code=403, detail='calibration_review_requires_interactive_session')
    uid = _uid(sess)
    args = body.model_dump(exclude_unset=True)
    return _workflow(uid, workflow_id, operation, args)


class ProfileBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    persona: Optional[str] = None


class BindCodeBody(BaseModel):
    node_id: str
    channel: str
    instance_id: str


class McpTokenBody(BaseModel):
    name: str = ""


class ImHoldBody(BaseModel):
    channel: str  # wechat 或 langbot:<平台>
    node_id: str


def _uid(sess: dict[str, Any]) -> str:
    uid = str(sess.get("user_id") or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="请先登录")
    return uid


def _mcp_url(request: Request) -> str:
    return str(request.base_url).rstrip("/") + "/mcp"


def _im_nodes(sess: dict[str, Any]) -> list[dict[str, Any]]:
    from mino_nexus.assistant.im_status import identity_channel
    from mino_nexus.resources.node_store import filter_nodes
    from mino_nexus.resources.ui_devices import ui_nodes

    bound = {(row["node_id"], identity_channel(row["channel"]), row["instance_id"])
             for row in store.list_identities(_uid(sess))}
    out: list[dict[str, Any]] = []
    for node in filter_nodes(ui_nodes(), sess):
        channels = [{**row, "bound": (node["node_id"], identity_channel(row["channel"]), row.get("instance_id") or "") in bound}
                    for row in node.get("im_channels") or []]
        if channels:
            out.append({
                "node_id": node["node_id"],
                "name": node.get("hostname") or node["node_id"],
                "alive": bool(node.get("alive")),
                "channels": channels,
            })
    return out


@router.get("/status")
def status(request: Request, sess: dict = Depends(current_session)):
    uid = _uid(sess)
    enabled = store.get_profile(uid)["enabled"]
    return ok({
        "enabled": enabled,
        "online": False,
        "mcp_available": enabled,
        "mcp_url": _mcp_url(request),
        "im_nodes": [],
        "im_handoff": {"enabled": False, "channels": []},
    })


def _profile_view(uid: str) -> dict[str, Any]:
    prof = store.get_profile(uid)
    return {
        "user_id": uid,
        "persona": prof["persona"],
        "enabled": prof["enabled"],
    }


@router.get("/profile")
def get_profile(sess: dict = Depends(current_session)):
    return ok(_profile_view(_uid(sess)))


@router.put("/profile")
def put_profile(body: ProfileBody, sess: dict = Depends(current_session)):
    uid = _uid(sess)
    store.save_profile(uid, body.model_dump(exclude_unset=True))
    return ok(_profile_view(uid))


@router.post("/bind/code")
def bind_code(body: BindCodeBody, sess: dict = Depends(current_session)):
    uid = _uid(sess)
    from mino_nexus.platform.identity import execution_user
    # 前端提供的路由只作选择；必须与当前用户可见的节点快照一致。
    from mino_nexus.assistant.im_status import identity_channel
    if not any(n["node_id"] == body.node_id and any(
            identity_channel(c["channel"]) == body.channel and c.get("instance_id") == body.instance_id
            for c in n["channels"]) for n in _im_nodes(sess)):
        raise HTTPException(status_code=409, detail="渠道实例已变化或不可用，请刷新节点后重试")
    with execution_user(uid):
        return ok(store.create_bind_code(uid, **body.model_dump()))


@router.get("/identities")
def identities(sess: dict = Depends(current_session)):
    return ok({"items": store.list_identities(_uid(sess), merge_accounts=True)})


@router.delete("/identities/{identity_id}")
def delete_identity(identity_id: int, sess: dict = Depends(current_session)):
    if not store.delete_identity(_uid(sess), identity_id):
        raise HTTPException(status_code=404, detail="绑定不存在")
    return ok({"id": identity_id})


@router.get("/tools")
def tools(_sess: dict = Depends(current_session)):
    from mino_nexus.assistant.assistant_tools import list_tools_public

    return ok({"items": list_tools_public()})


@router.get("/turns")
def turns(
    limit: int = Query(30),
    offset: int = Query(0),
    surface: str = Query(""),
    node_id: str = Query(""),
    sess: dict = Depends(current_session),
):
    return ok(store.list_turns(_uid(sess), limit=limit, offset=offset, surface=surface, node_id=node_id))


@router.get("/turns/{turn_id}")
def turn_detail(turn_id: str, sess: dict = Depends(current_session)):
    row = store.get_turn(_uid(sess), turn_id)
    if row is None:
        raise HTTPException(status_code=404, detail="轨迹不存在")
    return ok({k: v for k, v in row.items() if not k.startswith("_")})


@router.get("/turns/{turn_id}/messages")
def turn_messages(turn_id: str, sess: dict = Depends(current_session)):
    """只读取已保存正文；旧 IM 记录不再请求停用渠道。"""
    row = store.get_turn(_uid(sess), turn_id)
    if row is None:
        raise HTTPException(status_code=404, detail="轨迹不存在")
    detail = row.get("detail") or {}
    if row.get("user_text") or row.get("assistant_text"):
        messages = []
        if row.get("user_text"):
            messages.append({"role": "user", "text": row["user_text"], "ts": row["created_at"]})
        status = str(detail.get("delivery_status") or "unconfirmed")
        assistant_text = str(detail.get("sent_text") or row.get("assistant_text") or "")
        if assistant_text:
            if status != "sent":
                assistant_text = ("【仅部分回复已确认发送】" if detail.get("sent_text") else "【生成回复，未确认发送】") + "\n" + assistant_text
            messages.append({"role": "assistant", "text": assistant_text, "ts": row["created_at"]})
        return ok({"available": True, "reason": "", "source": "nexus_turn", "messages": messages,
                   "request_id": row.get("request_id") or "", "delivery_status": status,
                   "text_truncated": bool(detail.get("text_truncated"))})
    if row.get("surface") == "im":
        return ok({"available": False, "reason": "历史渠道已停用，正文不可获取",
                   "reason_code": "im_channel_retired", "retryable": False, "messages": []})
    return ok({"available": False, "reason": "这条记录没有对话正文", "messages": []})


@router.get("/mcp-tokens")
def mcp_tokens(sess: dict = Depends(current_session)):
    return ok({"items": store.list_mcp_tokens(_uid(sess))})


@router.post("/mcp-tokens")
def create_mcp_token(body: McpTokenBody, request: Request, sess: dict = Depends(current_session)):
    out = store.create_mcp_token(_uid(sess), body.name)
    return ok({**out, "mcp_url": _mcp_url(request)})


@router.delete("/mcp-tokens/{token_id}")
def revoke_mcp_token(token_id: int, sess: dict = Depends(current_session)):
    if not store.revoke_mcp_token(_uid(sess), token_id):
        raise HTTPException(status_code=404, detail="token 不存在")
    return ok({"id": token_id})


@router.get("/oauth-grants")
def oauth_grants(sess: dict = Depends(current_session)):
    from mino_nexus.platform import mcp_oauth
    return ok({"items": mcp_oauth.list_grants(_uid(sess))})


@router.delete("/oauth-grants/{family_id}")
def revoke_oauth_grant(family_id: str, sess: dict = Depends(current_session)):
    from mino_nexus.platform import mcp_oauth
    if not mcp_oauth.revoke_grant(_uid(sess), family_id):
        raise HTTPException(status_code=404, detail="授权不存在")
    return ok({"family_id": family_id})


@router.get("/subscriptions")
def subscriptions(node_id: str = Query(""), sess: dict = Depends(current_session)):
    return ok({"items": store.list_subscriptions(_uid(sess), node_id=node_id)})


@router.delete("/subscriptions/{sub_id}")
def delete_subscription(sub_id: int, sess: dict = Depends(current_session)):
    if not store.delete_subscription(_uid(sess), sub_id):
        raise HTTPException(status_code=404, detail="订阅不存在")
    return ok({"id": sub_id})


@router.post("/im-hold")
def set_im_hold(body: ImHoldBody, sess: dict = Depends(current_session)):
    raise HTTPException(status_code=410, detail="微信与 IM 对话能力已移除")


class ImInboxBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    channel: str = ""
    limit: int = 20
    wait_seconds: int = 0
    include_text: bool = True
    history_limit: int = 8
    only_pending: bool = True


class ImAckBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ids: list[str] = []


class ImHandoffBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    channels: list[str] = []


def _im_conversation_text(uid: str, item: dict[str, Any], *, limit: int) -> tuple[list[dict[str, Any]], str]:
    """正文只在调用时从 Scout 现取；Nexus 不缓存原话。"""
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.platform.im_channels import im_route
    from mino_nexus.resources.node_plugin_call import PluginCallError, call_plugin

    channel, node_id = str(item.get("channel") or ""), str(item.get("node_id") or "")
    ctx = dict(item.get("reply_ctx") or {})
    try:
        store.require_im_binding(uid, channel, node_id, ctx)
    except PermissionError:
        return [], "binding_missing"
    try:
        kind, plugin_id, _row, _scout = im_route(channel)
    except ValueError:
        return [], "channel_unsupported"
    with execution_user(uid):
        try:
            data = call_plugin(
                kind=kind,
                plugin_id=plugin_id,
                node_id=node_id,
                capability_id="plugin.im.history",
                params={"channel": channel, "chat_id": str(item.get("chat_id") or ""),
                        "sender_id": str(item.get("sender_id") or ""), "reply_ctx": ctx,
                        "after_ts": max(0, int(item.get("created_at") or 0) - 180), "limit": limit},
                timeout=15,
            )
        except PluginCallError as exc:
            return [], str(exc)[:160]
    raw = data.get("messages") if isinstance(data.get("messages"), list) else []
    messages: list[dict[str, Any]] = []
    for row in raw[-limit:]:
        if not isinstance(row, dict):
            continue
        messages.append({"role": str(row.get("role") or ""), "text": str(row.get("text") or "")[:1500],
                         "ts": int(row.get("ts") or 0)})
    return messages, ""


@router.post("/im/inbox")
def im_inbox_list(body: ImInboxBody, sess: dict = Depends(current_session)):
    raise HTTPException(status_code=410, detail="IM 收发已移除")


@router.post("/im/ack")
def im_inbox_ack(body: ImAckBody, sess: dict = Depends(current_session)):
    raise HTTPException(status_code=410, detail="IM 收发已移除")


@router.get("/im/handoff")
def im_handoff_get(sess: dict = Depends(current_session)):
    raise HTTPException(status_code=410, detail="IM 收发已移除")


@router.post("/im/handoff")
def im_handoff_set(body: ImHandoffBody, sess: dict = Depends(current_session)):
    raise HTTPException(status_code=410, detail="IM 收发已移除")


class RequestReplyBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int
    values: dict[str, Any]

class RequestRevisionBody(BaseModel):
    revision: int


class PreferenceBody(BaseModel):
    value: str | None = None


class GroupPolicyBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    channel: str
    instance_id: str
    tenant: str = ''
    chat_id: str
    enabled: bool = False
    allow_execute: bool = False
    disclose_results: bool = False
    project_ids: list[str] = []


@router.get('/requests')
def assistant_requests(node_id: str = Query(""), sess: dict = Depends(current_session)):
    from mino_nexus.assistant.assistant_conversation import list_requests
    return ok(list_requests(_uid(sess), node_id=node_id))


@router.post('/requests/{request_id}/respond')
def respond_to_request(request_id: str, body: RequestReplyBody, sess: dict = Depends(current_session)):
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.assistant.assistant_runtime import continue_request
    with execution_user(_uid(sess)):
        try:
            result = continue_request(request_id, body.revision, body.values)
        except (ValueError, PermissionError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ok(result)


@router.post('/requests/{request_id}/cancel')
def cancel_pending_request(request_id: str, body: RequestRevisionBody, sess: dict = Depends(current_session)):
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.assistant.assistant_conversation import cancel
    with execution_user(_uid(sess)):
        if not cancel(request_id, body.revision):
            raise HTTPException(status_code=409, detail='请求已变化；已提交的任务请在任务页停止')
    return ok({'cancelled': True})


@router.get('/preferences')
def assistant_preferences(sess: dict = Depends(current_session)):
    from mino_nexus.assistant.assistant_conversation import preferences
    return ok(preferences(_uid(sess)))


@router.put('/preferences/{key}')
def update_preference(key: str, body: PreferenceBody, sess: dict = Depends(current_session)):
    from mino_nexus.assistant.assistant_conversation import set_preference
    try:
        result = set_preference(_uid(sess), key, body.value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ok(result)


@router.get('/group-policies')
def group_policies(sess: dict = Depends(current_session)):
    raise HTTPException(status_code=410, detail="IM 群聊策略已移除")


@router.put('/group-policies')
def update_group_policy(body: GroupPolicyBody, sess: dict = Depends(current_session)):
    raise HTTPException(status_code=410, detail="IM 群聊策略已移除")


@router.get('/capabilities')
def assistant_capabilities(sess: dict = Depends(current_session)):
    raise HTTPException(status_code=410, detail="IM 渠道能力已移除")


class MediaSettingsBody(BaseModel):
    asr_provider_id: str = ''
    asr_model: str = ''


class ReportSettingsBody(BaseModel):
    workbench_url: str = ''


@router.get('/report-settings')
def report_settings(sess: dict = Depends(current_session)):
    from mino_nexus.assistant.assistant_reports import configuration
    return ok(configuration(_uid(sess)))


@router.put('/report-settings')
def save_report_settings(body: ReportSettingsBody, sess: dict = Depends(current_session)):
    from mino_nexus.assistant.assistant_reports import configure
    try:
        return ok(configure(_uid(sess), body.workbench_url))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get('/media-settings')
def media_settings(sess: dict = Depends(current_session)):
    raise HTTPException(status_code=410, detail="IM 附件与语音配置已移除")


@router.put('/media-settings')
def update_media_settings(body: MediaSettingsBody, sess: dict = Depends(current_session)):
    raise HTTPException(status_code=410, detail="IM 附件与语音配置已移除")



class RequestScopeBody(BaseModel):
    revision: int
    modules: list[str]


@router.get('/requests/{request_id}/modules')
def request_modules(request_id: str, sess: dict = Depends(current_session)):
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.assistant.assistant_conversation import available_modules
    with execution_user(_uid(sess)):
        try:
            result = available_modules(request_id)
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=404, detail='请求或项目范围不存在') from exc
    return ok(result)


@router.post('/requests/{request_id}/scope')
def update_request_scope(request_id: str, body: RequestScopeBody, sess: dict = Depends(current_session)):
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.assistant.assistant_conversation import revise_scope
    from mino_nexus.assistant.assistant_runtime import execute_request
    with execution_user(_uid(sess)):
        try:
            result = execute_request(revise_scope(request_id, body.revision, body.modules))
        except (ValueError, PermissionError, KeyError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ok(result)


@router.post('/requests/{request_id}/focus')
def focus_assistant_request(request_id: str, sess: dict = Depends(current_session)):
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.assistant.assistant_conversation import focus_request
    with execution_user(_uid(sess)):
        try:
            result = focus_request(request_id)
        except (ValueError, PermissionError) as exc:
            raise HTTPException(status_code=404, detail='任务不存在或无权访问') from exc
    return ok(result)


@router.get("/agent-guide")
def get_agent_guide(detail: str = "brief", section: str = "", topic: str = "", _sess: dict = Depends(current_session)):
    from mino_nexus.assistant.agent_guide import agent_guide

    if str(detail or "brief").strip().lower() not in {"brief", "full"}:
        raise HTTPException(status_code=422, detail="detail 只能是 brief 或 full")
    try:
        return ok(agent_guide(detail, section=section, topic=topic))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


from mino_nexus.api.rAgentTasks import router as agent_task_router
router.include_router(agent_task_router)
