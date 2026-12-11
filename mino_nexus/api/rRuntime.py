"""节点列表、归属过滤、Scout 安装凭证与节点指令（EXECUTE node.stop 等）。"""
from __future__ import annotations

import asyncio
import inspect
import threading
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from mino_nexus.platform import auth_store
from mino_nexus.core import protocol as P
from mino_nexus.core.http_util import client_header, ok
from mino_nexus.core.runtime_mode import is_development
from mino_nexus.resources.node_registry import get_registry
from mino_nexus.resources.node_store import filter_nodes, get_node as stored_node, is_admin, node_visible
from mino_nexus.api.deps import current_session, require_packs_writer
from mino_nexus.resources.node_store import sanitize_id, upsert
from mino_nexus.resources.runtime_tokens import issue
from mino_nexus.resources.runtime_tokens import installation_status, revoke_node_credential
from mino_nexus.api.scout_install import install_commands, installation_release, public_nexus_url, uninstall_commands
from mino_nexus.resources.ui_devices import ui_assets, ui_devices, ui_nodes
from mino_nexus.resources.node_workload import workload_for_node_id

router = APIRouter(prefix="/runtime", tags=["Runtime"])

_SCOUT_UPDATE_LOCK = threading.Lock()
_SCOUT_UPDATES: set[str] = set()

_REMOTE_COMMANDS = frozenset({"stop", "restart", "sleep", "wake"})


class NodeCommandBody(BaseModel):
    command: str
    reason: str = ""


class ScoutUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,100}$")
    build_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
    release_tag: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
    action: str = Field(default="update", pattern=r"^(update|rollback)$")
    rollback_of: str = Field(default="", max_length=100)
    wait_seconds: int = Field(default=1800, ge=1, le=1800)
    reason: str = Field(default="mcp", max_length=500)
    resume_expired_deadline: float | None = Field(default=None, gt=0, allow_inf_nan=False)


class NodePatchBody(BaseModel):
    owner_user_id: str | None = None
    studio_id: str | None = None


class NodePluginConfigBody(BaseModel):
    kind: str
    plugin_id: str
    values: dict[str, Any] = {}
    clear: list[str] = []


class NodeConfigImportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    archive: str = Field(min_length=1, max_length=2796208)
    overwrite: bool = False


class NodePluginActionBody(BaseModel):
    kind: str
    plugin_id: str


class NodePluginCallBody(BaseModel):
    capability_id: str
    params: dict[str, Any] = {}


class ChannelProgramBody(BaseModel):
    """把渠道程序安装转成节点下载中心已有请求。不接收临时地址，Nexus 不保存安装包。"""
    model_config = ConfigDict(extra='forbid')
    node_id: str = Field(min_length=1, max_length=128)
    tool_id: Literal['chromium', 'adb.keyboard', 'appium']
    action: Literal['install', 'update'] = 'install'
    operation_id: str = Field(default='', max_length=100)
    wait_ms: int = Field(default=0, ge=0, le=60000)


class PluginInstallBody(BaseModel):
    """插件安装/更新任务；不接收下载地址或密钥。"""
    model_config = ConfigDict(extra='forbid')
    node_id: str = Field(min_length=1, max_length=128)
    plugin: Literal['cli.feishu', 'cli.meego']
    action: Literal['install', 'update'] = 'install'
    operation_id: str = Field(default='', max_length=100)
    wait_ms: int = Field(default=0, ge=0, le=60000)


class CliAttachmentBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    ref: str = Field(pattern=r'^media-[0-9a-f]{32}$')
    field_key: str = Field(min_length=1, max_length=128)
    resource_type: Literal[15, 16] = 15
    filename: str = Field(default='', max_length=200)


class CliCommandBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    plugin: Literal['feishu', 'meego']
    node_id: str = Field(default='', max_length=128)
    command: list[str] = Field(min_length=1, max_length=8)
    options: dict[str, Any] = Field(default_factory=dict)
    attachment_ref: str = Field(default='', pattern=r'^(media-[0-9a-f]{32})?$')
    attachments: list[CliAttachmentBody] = Field(default_factory=list, max_length=4)


class CliCapabilitiesBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    plugin: Literal['feishu', 'meego']
    node_id: str = Field(default='', max_length=128)
    command: list[str] = Field(default_factory=lambda: ['help'], min_length=1, max_length=8)


class FigmaReadBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    node_id: str = Field(default='', max_length=128)
    operation: Literal['check', 'index', 'snapshot', 'images', 'comments', 'versions'] = 'index'
    url: str = Field(default='', max_length=2000)
    file_key: str = Field(default='', max_length=128)
    node_ids: list[str] = Field(default_factory=list, max_length=20)
    version: str = Field(default='', max_length=128)
    cursor: str = Field(default='', max_length=128)
    section: Literal['nodes', 'interactions', 'flow_starting_points', 'gaps'] = 'nodes'
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)


def _read_plugin(kind, plugin, capability, params, node_id, sess):
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources.node_plugin_call import call_plugin, PluginCallError
    try:
        with execution_user(str(sess.get('user_id') or '')):
            data = call_plugin(kind=kind, plugin_id=plugin, capability_id=capability,
                               params=params, node_id=node_id, timeout=100)
        if not isinstance(data, dict) or type(data.get('ok')) is not bool:
            raise HTTPException(502, detail={'reason_code': 'source_response_invalid', 'message': '资料插件返回的回执无效'})
        if data.get('ok') is False:
            status = data.get('status', 422)
            if type(status) is not int:
                status = 502
            data = {**data, 'message': data.get('summary') or data.get('reason_code') or '资料读取失败'}
            raise HTTPException(status if status in {401, 403, 404, 409, 422, 429, 502, 503, 504} else 502,
                                detail=data)
        return data
    except PluginCallError as exc:
        raise HTTPException(409, detail={'reason_code': 'source_plugin_unavailable', 'message': str(exc)}) from exc


@router.post('/cli/capabilities')
def cli_capabilities(body: CliCapabilitiesBody, sess: dict = Depends(current_session)):
    from mino_nexus.contract.native_integrations import retired
    raise HTTPException(status_code=410, detail=retired())


@router.post('/figma/read')
def read_figma(body: FigmaReadBody, sess: dict = Depends(current_session)):
    from mino_nexus.contract.native_integrations import retired
    raise HTTPException(status_code=410, detail=retired())


class CaseApiReadBody(BaseModel):
    """MCP 读取用例服务 API；配置里的密钥仍只留在节点上。"""
    model_config = ConfigDict(extra='forbid')
    project_id: str = Field(min_length=1, max_length=100)
    operation: Literal['projects', 'sessions', 'cases'] = 'cases'
    configuration: dict[str, Any] = Field(default_factory=dict)
    limit: int = Field(default=200, ge=1, le=500)


class ImSendBody(BaseModel):
    """向已上报的 IM 渠道发一条文本。渠道和机器人实例由服务端按节点配置校验。"""
    model_config = ConfigDict(extra='forbid')
    channel: str = Field(min_length=1, max_length=64)
    node_id: str = Field(default='', max_length=128)
    chat_id: str = Field(min_length=1, max_length=256)
    sender_id: str = Field(default='', max_length=256)
    text: str = Field(min_length=1, max_length=4000)
    chat_type: Literal['private', 'group'] = 'private'
    reply_ctx: dict[str, Any] = Field(default_factory=dict)
    client_request_id: str = Field(default='', max_length=160)


async def _cli_command(body: CliCommandBody, sess: dict, mode: str):
    from mino_nexus.contract.native_integrations import retired
    raise HTTPException(status_code=410, detail=retired())


@router.post('/cli/query')
async def query_cli(body: CliCommandBody, sess: dict = Depends(current_session)):
    return await _cli_command(body, sess, 'read')


@router.post('/cli/execute')
async def execute_cli(body: CliCommandBody, sess: dict = Depends(current_session)):
    return await _cli_command(body, sess, 'write')


@router.post('/case-api/read')
def read_case_api(body: CaseApiReadBody, sess: dict = Depends(current_session)):
    """读取用例服务 API 的项目/会话/用例。只读，不触发导入或写第三方。"""
    from mino_nexus.casework.case_import_sources import read as read_source

    operation = 'read' if body.operation == 'cases' else body.operation
    try:
        data = read_source(body.project_id, 'case_api', body.configuration, operation)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={'reason_code': str(exc)}) from exc
    import json

    def size(value: Any) -> int:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode('utf-8'))

    if body.operation == 'cases':
        rows = data.get('table') if isinstance(data.get('table'), list) else []
        total = max(0, len(rows) - 1)
        table = rows[:body.limit + 1]
        data = {**data, 'table': table, 'total_rows': total,
                'returned_rows': max(0, len(table) - 1), 'truncated': total > body.limit}
        # MCP 客户端对超大 JSON 很敏感；保留表头，按整行减半直到 240KB 以内。
        while len(table) > 2 and size(data) > 240_000:
            table = table[:max(2, len(table) // 2)]
            data = {**data, 'table': table, 'returned_rows': len(table) - 1, 'truncated': True}
        if len(table) > 1 and size(data) > 240_000:
            data = {**data, 'table': table[:1], 'returned_rows': 0, 'truncated': True}
    else:
        items = data.get('items') if isinstance(data.get('items'), list) else []
        data = {**data, 'items': items[:body.limit], 'total': len(items),
                'returned': min(len(items), body.limit), 'truncated': len(items) > body.limit}
        while len(items) > 1 and size(data) > 240_000:
            items = items[:max(1, len(items) // 2)]
            data = {**data, 'items': items, 'returned': len(items), 'truncated': True}
        if items and size(data) > 240_000:
            data = {**data, 'items': [], 'returned': 0, 'truncated': True}
    return ok(data)


def _im_route(channel: str) -> tuple[str, str, str, str]:
    """(kind, plugin_id, 节点渠道名, Scout 渠道名)。映射真源在 platform.im_channels。"""
    from mino_nexus.platform.im_channels import im_route

    try:
        return im_route(channel)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post('/im/send')
def send_im_message(body: ImSendBody, sess: dict = Depends(current_session)):
    del body, sess
    raise HTTPException(status_code=410, detail='对话发送已移除')


@router.get("/nodes")
def list_nodes(
    studio_id: str = Query(default=""),
    sess: dict = Depends(current_session),
):
    rows = ui_nodes()
    for row in rows:
        uid = str(row.get("owner_user_id") or "")
        pub = auth_store.public_user_by_id(uid) if uid else None
        if pub:
            row["owner_name"] = pub.get("name") or pub.get("username") or ""
    visible = filter_nodes(rows, sess, studio_id=studio_id)
    return ok({"nodes": visible, "count": len(visible)})


@router.get("/assets")
def list_runtime_assets(
    studio_id: str = Query(default=""),
    sess: dict = Depends(current_session),
    client: str = Depends(client_header),
):
    data = ui_assets()
    scouts = data.get("scouts") or []
    scouts = filter_nodes(scouts, sess, studio_id=studio_id)
    # studio 元信息也可能夹带其他账号设备；只根据本人 Scout 重建关联清单。
    owned_ids = {str(row.get("node_id") or "") for row in scouts}
    visible_studios = []
    for studio in data.get("studios") or []:
        devices = [d for d in studio.get("devices") or [] if str(d.get("node_id") or d.get("current_scout_id") or "") in owned_ids]
        if str(studio.get("owner_user_id") or "") != str(sess.get("user_id") or ""):
            continue
        visible_studios.append({**studio, "devices": devices, "device_count": len(devices)})
    data["studios"] = visible_studios
    data["scouts"] = scouts
    data["scout_count"] = len(scouts)
    data["studio_count"] = len(data.get("studios") or [])
    device_sns = set()
    for row in scouts:
        for dev in row.get("devices") or []:
            if dev.get("sn"):
                device_sns.add(dev["sn"])
    for studio in data.get("studios") or []:
        for dev in studio.get("devices") or []:
            if dev.get("sn"):
                device_sns.add(dev["sn"])
    data["device_count"] = len(device_sns)
    return ok(data)


@router.post("/nodes/install-token")
def create_install_token(request: Request, response: Response, sess: dict = Depends(current_session)):
    if is_development():
        from mino_nexus.api.scout_install import development_installation
        # Validate the source checkout before issuing any credential. No remote
        # release lookup, production bootstrap or copying production identities.
        development_installation("")
        tok = issue(user_id=str(sess.get("user_id") or ""))
        response.headers["Cache-Control"] = "no-store"
        return ok({**tok, **development_installation(tok["token"])})
    base = public_nexus_url(request)
    release = installation_release()
    tok = issue(user_id=str(sess.get("user_id") or ""))
    response.headers["Cache-Control"] = "no-store"
    return ok({**tok, "nexus_url": base, "targets": release["targets"],
               "commands": install_commands(release, token=tok["token"], nexus_url=base)})


@router.get("/nodes/installations/{install_id}")
def get_installation_status(install_id: str, sess: dict = Depends(current_session)):
    status = installation_status(install_id, user_id=str(sess.get("user_id") or ""))
    if status is None:
        raise HTTPException(status_code=404, detail="没有本次安装记录")
    node_id = status["node_id"]
    live = get_registry().get_node(node_id) if node_id else None
    status["online"] = bool(live and live.alive and not live.draining)
    status["hostname"] = live.hostname if live else str((stored_node(node_id) or {}).get("hostname") or "")
    return ok(status)


async def _close_node_connection(node_id: str, *, reason: str = "节点凭证已吊销", owner: str = "") -> None:
    live = get_registry().get_node(node_id)
    if owner and live and live.owner_user_id != owner:
        return
    connection = getattr(live.send, "__self__", None) if live else None
    if connection is not None and hasattr(connection, "close_transport"):
        await connection.close_transport(code=1008, reason=reason)


@router.post("/nodes/{node_id}/slot-token")
async def create_slot_node_token(
    node_id: str,
    response: Response,
    rotate: bool = Query(default=False),
    sess: dict = Depends(current_session),
):
    """为固定 16 位逻辑槽位预签发或轮换长期 NodeCredential（用于外部托管宿主，避免一次性安装码冲突）。"""
    from mino_nexus.resources.runtime_tokens import issue_slot_node_credential

    owner = str(sess.get("user_id") or "")
    try:
        issued = await asyncio.to_thread(issue_slot_node_credential, node_id, user_id=owner, rotate=rotate)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if issued.get("rotated"):
        await _close_node_connection(issued["node_id"], reason="托管槽位凭证已轮换", owner=owner)
    response.headers["Cache-Control"] = "no-store"
    return ok(issued)


@router.post("/nodes/{node_id}/revoke-token")
async def revoke_node_token(node_id: str, sess: dict = Depends(current_session)):
    nid = sanitize_id(node_id)
    owner = str(sess.get("user_id") or "")
    if not await asyncio.to_thread(revoke_node_credential, nid, owner):
        raise HTTPException(status_code=404, detail="没有这个节点")
    await _close_node_connection(nid, owner=owner)
    return ok({"node_id": nid, "revoked": True})


@router.delete("/nodes/{node_id}")
async def delete_node(node_id: str, sess: dict = Depends(current_session)):
    """解绑当前账号自己的 Scout；跨账号节点一律按不存在处理。"""
    nid = sanitize_id(node_id)
    row = await asyncio.to_thread(_delete_node, nid, sess)
    await _close_node_connection(nid, reason="Scout 已由账号解绑")
    await asyncio.to_thread(get_registry().disconnect, nid)
    return ok({
        "node_id": nid,
        "hostname": str(row.get("hostname") or ""),
        "unbound": True,
        "commands": uninstall_commands(),
    }, msg="deleted")


def _delete_node(nid, sess):
    from datetime import datetime, timezone
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.device import Device
    from mino_nexus.models.node import Node
    from mino_nexus.models.node_tool_task import NodeToolTask
    from mino_nexus.models.token import InstallToken, NodeCredential

    row = stored_node(nid) if nid else None
    if row is None or not node_visible(row, sess):
        raise HTTPException(status_code=404, detail="没有这个节点")
    uid = sanitize_id(str(sess.get("user_id") or ""))
    if not uid:
        raise HTTPException(status_code=401, detail="请先登录")

    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        node = db.get(Node, nid)
        if node is None or sanitize_id(str(node.owner_user_id or "")) != uid:
            raise HTTPException(status_code=404, detail="没有这个节点")
        credential = db.get(NodeCredential, nid)
        if credential is not None and sanitize_id(str(credential.user_id or "")) != uid:
            raise HTTPException(status_code=409, detail="节点凭证归属异常，请联系管理员处理")
        now = datetime.now(timezone.utc).astimezone().isoformat()
        for device in db.query(Device).filter(Device.node_id == nid).all():
            if sanitize_id(str(device.owner_user_id or "")) == uid:
                db.delete(device)
            else:
                # 不跨账号删除设备身份；只解除它与当前节点的关联。
                device.node_id = ""
                device.studio_id = ""
                extra = dict(device.extra or {})
                extra["current_scout_id"] = ""
                extra["current_studio_id"] = ""
                extra["updated_at"] = now
                device.extra = extra
                device.updated_at = now
        db.query(NodeToolTask).filter_by(node_id=nid, owner_user_id=uid).delete(synchronize_session=False)
        db.query(InstallToken).filter_by(node_id=nid, user_id=uid).delete(synchronize_session=False)
        if credential is not None:
            db.delete(credential)
        db.delete(node)

    return row


@router.patch("/nodes/{node_id}")
def patch_node(
    node_id: str,
    body: NodePatchBody,
    sess: dict = Depends(current_session),
):
    nid = sanitize_id(node_id)
    _node_row_for_session(nid, studio_id="", sess=sess)
    # 本轮没有节点转移/共享流程，不能通过 PATCH 继承旧账号本地社交凭据。
    if body.owner_user_id is not None and body.owner_user_id != str(sess.get("user_id") or ""):
        raise HTTPException(status_code=409, detail="本版本不支持节点转移账号")
    if body.studio_id is not None:
        raise HTTPException(status_code=409, detail="本版本不支持变更节点关联")
    return ok({"node": stored_node(nid)})


@router.post("/nodes/{node_id}/claim")
async def claim_legacy_node(node_id: str, sess: dict = Depends(current_session)):
    from mino_nexus.resources.node_claim import claim
    nid = sanitize_id(node_id)
    await asyncio.to_thread(claim, nid, sess)
    # Re-register with the persisted credential owner; previous plugin state is
    # not accepted as proof of an account identity.
    live = get_registry().get_node(nid)
    if live is not None:
        live.owner_user_id = str(sess["user_id"])
    await _close_node_connection(nid, reason="历史节点已认领，请重新注册")
    return ok({"node": await asyncio.to_thread(stored_node, nid)})



def _node_row_for_session(
    node_id: str,
    *,
    studio_id: str,
    sess: dict,
) -> dict[str, Any]:
    snap = stored_node(node_id) or {"node_id": node_id}
    live = get_registry().get_node(node_id)
    row = {**(snap or {}), "node_id": node_id}
    if live is not None:
        row["studio_id"] = live.studio_id or row.get("studio_id") or ""
        row["owner_user_id"] = live.owner_user_id or row.get("owner_user_id") or ""
    if not node_visible(row, sess, studio_id=studio_id):
        raise HTTPException(status_code=404, detail="没有这个节点")
    return row


@router.get("/nodes/{node_id}/workload")
def node_workload(
    node_id: str,
    studio_id: str = Query(default=""),
    sess: dict = Depends(current_session),
):
    nid = sanitize_id(node_id)
    if not nid:
        raise HTTPException(status_code=400, detail="node_id 无效")
    _node_row_for_session(nid, studio_id=studio_id, sess=sess)
    body = workload_for_node_id(nid)
    if body is None:
        raise HTTPException(status_code=404, detail="没有这个节点")
    return ok(body)


@router.get("/nodes/{node_id}/logs")
async def node_logs(
    node_id: str,
    lines: int = Query(default=200, ge=1, le=2000),
    studio_id: str = Query(default=""),
    sess: dict = Depends(current_session),
):
    nid = sanitize_id(node_id)
    if not nid:
        raise HTTPException(status_code=400, detail="node_id 无效")
    await asyncio.to_thread(_node_row_for_session, nid, studio_id=studio_id, sess=sess)
    live = get_registry().get_node(nid)
    if live is None or not live.alive or live.send is None:
        raise HTTPException(status_code=409, detail="节点离线，无法拉日志")

    payload = P.Execute(
        run_id="",
        step_idx=-1,
        sn="",
        capability_id="node.log_tail",
        params={"lines": int(lines)},
        timeout_sec=30.0,
    )
    result = live.send(P.MsgType.EXECUTE, payload, timeout=35.0)
    if inspect.isawaitable(result):
        result = await result
    if result is None:
        raise HTTPException(status_code=504, detail="节点未应答")
    raw = dict(getattr(result, "raw_response", None) or {})
    logs = raw.get("logs") or raw
    status = getattr(getattr(result, "status", None), "value", None) or getattr(result, "status", "")
    ok_flag = str(status).lower() in ("pass", "passed", "ok", "success")
    if not ok_flag:
        raise HTTPException(
            status_code=502,
            detail=getattr(result, "error", "") or getattr(result, "summary", "") or "拉日志失败",
        )
    return ok({"node_id": nid, "logs": logs, "summary": getattr(result, "summary", "") or ""})


def _require_live_node(node_id: str, sess: dict, studio_id: str):
    snap = stored_node(node_id) or {"node_id": node_id}
    live = get_registry().get_node(node_id)
    row = {**(snap or {}), "node_id": node_id}
    if live is not None:
        row["studio_id"] = live.studio_id or row.get("studio_id") or ""
        row["owner_user_id"] = live.owner_user_id or row.get("owner_user_id") or ""
    if not node_visible(row, sess, studio_id=studio_id):
        raise HTTPException(status_code=404, detail="没有这个节点")
    if live is None or not live.alive or live.send is None:
        raise HTTPException(status_code=409, detail="节点离线，无法下发")
    return live


async def _relay_plugin(
    node_id: str,
    live: Any,
    *,
    capability_id: str,
    params: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    _require_supported_capability(capability_id, params)
    payload = P.Execute(
        run_id="",
        step_idx=-1,
        sn="",
        capability_id=capability_id,
        params=params,
        timeout_sec=timeout,
    )
    result = live.send(P.MsgType.EXECUTE, payload, timeout=timeout + 30.0)
    if inspect.isawaitable(result):
        result = await result
    if result is None:
        raise HTTPException(status_code=504, detail="节点未应答")
    status = getattr(getattr(result, "status", None), "value", None) or getattr(result, "status", "")
    summary = str(getattr(result, "summary", "") or "")
    error = str(getattr(result, "error", "") or "")
    data = dict(getattr(result, "data", None) or {})
    extra = dict(getattr(result, "extra", None) or {})
    plugins = data.get("plugins") if isinstance(data.get("plugins"), list) else extra.get("plugins")
    if isinstance(plugins, list):
        await asyncio.to_thread(get_registry().note_plugins, node_id, plugins)
    if str(status).lower() not in ("pass", "passed", "ok", "success"):
        raise HTTPException(status_code=502, detail=error or summary or "节点拒绝了插件操作")
    configured = data.get("configured")
    if configured is None:
        configured = extra.get("configured")
    hidden = ("secret", "password", "webhook", "bot_token", "app_secret", "plugin_secret")
    public: dict[str, Any] = {}
    for key, value in {**extra, **data}.items():
        name = str(key)
        if name in ("plugins", "command") or any(flag in name for flag in hidden):
            continue
        public[name] = value
    return {
        "node_id": node_id,
        "kind": str(params.get("class") or params.get("kind") or ""),
        "plugin_id": str(params.get("id") or ""),
        "status": status,
        "summary": summary,
        "configured": bool(configured),
        "data": public,
    }


def _config_transfer_node(node_id: str, sess: dict):
    live = _require_live_node(node_id, sess, "")
    if not sess.get("user_id") or live.owner_user_id != sess["user_id"]:
        raise HTTPException(status_code=404, detail="没有这个节点")
    if live.plugins_ready is not True:
        raise HTTPException(status_code=409, detail="节点尚未就绪，无法迁移配置")
    return live


@router.post("/nodes/{node_id}/configuration/export")
async def export_node_configuration(node_id: str, response: Response, sess: dict = Depends(current_session)):
    live = await asyncio.to_thread(_config_transfer_node, node_id, sess)
    out = await _relay_plugin(node_id, live, capability_id="node.config_export", params={}, timeout=60.0)
    if not isinstance(out["data"].get("archive"), str):
        raise HTTPException(status_code=502, detail="Scout 未返回配置文件，请升级 Scout")
    response.headers["Cache-Control"] = "no-store"
    return ok(out["data"])


@router.post("/nodes/{node_id}/configuration/import")
async def import_node_configuration(node_id: str, body: NodeConfigImportBody, response: Response, sess: dict = Depends(current_session)):
    live = await asyncio.to_thread(_config_transfer_node, node_id, sess)
    if not body.overwrite:
        raise HTTPException(status_code=400, detail="请明确确认覆盖目标节点配置")
    out = await _relay_plugin(node_id, live, capability_id="node.config_import", params={"archive": body.archive}, timeout=60.0)
    response.headers["Cache-Control"] = "no-store"
    return ok(out["data"])


def _require_supported_provider(kind: str, plugin_id: str) -> None:
    if kind in {'cli', 'mcp'} and plugin_id in {'feishu', 'lark', 'meego', 'meegle', 'figma'}:
        from mino_nexus.contract.native_integrations import retired
        raise HTTPException(status_code=410, detail=retired())



def _require_supported_capability(capability_id: str, params: dict[str, Any]) -> None:
    if capability_id.startswith(('plugin.cli.', 'plugin.mcp.')):
        _require_supported_provider('cli', capability_id.rsplit('.', 1)[-1])
    if capability_id in {'node.plugin_config', 'node.plugin_install', 'node.plugin_remove'}:
        _require_supported_provider(str(params.get('class', '')), str(params.get('id', '')))
    if capability_id == 'node.tool_task_submit':
        kind, _, plugin_id = str(params.get('tool_id', '')).partition('.')
        _require_supported_provider(kind, plugin_id)


@router.post("/nodes/{node_id}/plugins/config")
async def config_node_plugin(
    node_id: str,
    body: NodePluginConfigBody,
    studio_id: str = Query(default=""),
    sess: dict = Depends(current_session),
):
    await asyncio.to_thread(_node_row_for_session, node_id, studio_id=studio_id, sess=sess)
    kind = str(body.kind or "").strip()
    plugin_id = str(body.plugin_id or "").strip()
    _require_supported_provider(kind, plugin_id)
    if not kind or not plugin_id:
        raise HTTPException(status_code=400, detail="缺少插件分类或 id")
    live = await asyncio.to_thread(_require_live_node, node_id, sess, studio_id)
    values = {str(k): str(v) for k, v in (body.values or {}).items() if str(k).strip()}
    cleared = [str(x).strip() for x in (body.clear or []) if str(x).strip()]
    out = await _relay_plugin(
        node_id,
        live,
        capability_id="node.plugin_config",
        params={"class": kind, "id": plugin_id, "values": values, "clear": cleared},
        timeout=30.0,
    )
    return ok(out)


_PLUGIN_STATUS_KEYS = (
    'state', 'enabled', 'connected', 'connection_verified', 'connection_source',
    'holding', 'last_message_at', 'error', 'version', 'healthy', 'restarts',
)
_COMPONENT_KEYS = (
    'tool_id', 'label', 'purpose', 'state', 'version', 'installable', 'updatable',
    'removable', 'configured', 'plugin_class', 'plugin_id', 'detail',
    'runtime_environment', 'running_version', 'source_version', 'source_changed',
    'restart_required', 'required_by_config', 'config_key',
)


def _compact_plugin_status(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out = {key: raw[key] for key in _PLUGIN_STATUS_KEYS if key in raw}
    if isinstance(raw.get('platforms'), dict):
        out['platforms'] = {
            str(platform): _compact_plugin_status(value)
            for platform, value in raw['platforms'].items()
            if isinstance(value, dict)
        }
    return out


def _compact_platforms(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return {
        str(platform): _compact_plugin_status(value)
        for platform, value in raw.items() if isinstance(value, dict)
    }


def _compact_component(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return {key: raw[key] for key in _COMPONENT_KEYS if key in raw}


def _compact_task(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    keys = ('task_id', 'operation_id', 'tool_id', 'action', 'state', 'active', 'stage',
            'label', 'percent', 'error', 'created_at', 'updated_at')
    return {key: raw[key] for key in keys if key in raw}


def _plugin_status_row(row: dict[str, Any], tools: dict[str, Any] | None, tools_error: str) -> dict[str, Any]:
    plugin_tool_ids = set()
    components = [
        _compact_component(item) for item in (tools or {}).get('items', [])
        if isinstance(item, dict) and item.get('tool_id') in plugin_tool_ids
    ]
    by_plugin = {
        (item.get('plugin_class'), item.get('plugin_id')): item
        for item in components if item.get('plugin_class') and item.get('plugin_id')
    }
    plugins = []
    raw_plugins = row.get('plugins') if isinstance(row.get('plugins'), list) else None
    for raw in raw_plugins or []:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get('class') or '')
        plugin_id = str(raw.get('id') or '')
        if plugin_id in {'feishu', 'meego', 'figma'}:
            continue
        if not kind or not plugin_id:
            continue
        component = by_plugin.get((kind, plugin_id), {})
        installed = bool(raw.get('installed'))
        entry = {
            'class': kind,
            'id': plugin_id,
            'label': str(raw.get('label') or plugin_id),
            'installed': installed,
            'configured': bool(raw.get('configured')),
            'import_blocked': bool(raw.get('import_blocked')),
            'installable': component.get('installable'),
            'updatable': component.get('updatable'),
            'removable': component.get('removable'),
            'install_state': component.get('state') or ('installed' if installed else 'missing'),
            'version': component.get('version'),
            'detail': component.get('detail') or ('' if installed else '需要安装后才能保存配置'),
            'status': _compact_plugin_status(raw.get('status')),
        }
        entry['capabilities_status'] = 'reported' if isinstance(raw.get('capabilities'), list) else 'not_reported'
        entry['capabilities'] = [{k: item[k] for k in ('id', 'input_schema', 'execution_required', 'permissions', 'result_fields', 'semantics', 'unsupported') if k in item}
                                 for item in (raw.get('capabilities') or [])[:16] if isinstance(item, dict)]
        platforms = _compact_platforms(raw.get('platforms'))
        if platforms:
            entry['platforms'] = platforms
        plugins.append(entry)
    return {
        'node_id': str(row.get('node_id') or ''),
        'hostname': str(row.get('hostname') or ''),
        'online': bool(row.get('online')),
        'plugins_known': raw_plugins is not None,
        'plugins_ready': row.get('plugins_ready'),
        'plugin_warning': str(row.get('plugin_warning') or ''),
        'plugin_job': dict(row.get('plugin_job') or {}) if isinstance(row.get('plugin_job'), dict) else {},
        'plugins': plugins,
        'components': components,
        'tasks': [_compact_task(task) for task in (tools or {}).get('tasks', [])
                  if isinstance(task, dict) and task.get('tool_id') in plugin_tool_ids],
        'tools_checked': tools is not None,
        'tools_supported': bool((tools or {}).get('supported')),
        'tools_contract_version': int((tools or {}).get('contract_version') or 0),
        'tools_stale': bool((tools or {}).get('stale')),
        'tools_error': tools_error,
    }


@router.get('/plugins/status')
async def plugin_status(node_id: str = Query(default=''), sess: dict = Depends(current_session)):
    """插件安装/配置状态；指定 node_id 时同时刷新下载中心的安装项。只读。"""
    from mino_nexus.resources import node_tools as service

    rows = filter_nodes(await asyncio.to_thread(ui_nodes), sess, studio_id='')
    if node_id:
        nid = sanitize_id(node_id)
        rows = [row for row in rows if str(row.get('node_id') or '') == nid] if nid else []
        if not rows:
            raise HTTPException(status_code=404, detail='没有这个节点')
    uid = str(sess.get('user_id') or '')
    items = []
    for row in rows:
        nid = str(row.get('node_id') or '')
        tools = None
        tools_error = ''
        # node_tools 只允许 owner 读取安装合同；管理员查看他人节点时只返回插件快照。
        if node_id and nid and str(row.get('owner_user_id') or '') == uid:
            try:
                tools = await service.tools(nid, uid)
            except HTTPException as exc:
                tools_error = str(exc.detail)
            except Exception:
                tools_error = '读取下载中心状态失败'
        items.append(_plugin_status_row(row, tools, tools_error))
    return ok({'items': items, 'count': len(items)})


@router.post('/channel-programs/install', status_code=202)
async def install_channel_program(body: ChannelProgramBody, sess: dict = Depends(current_session)):
    """安装或更新渠道程序。请求转给该节点下载中心，Nexus 不下载安装包。"""
    import re
    import uuid
    from mino_nexus.resources import node_tools as service

    if body.tool_id not in service.CHANNEL_PROGRAMS:
        raise HTTPException(status_code=422, detail='unsupported_tool_action')
    operation_id = str(body.operation_id or '').strip() or uuid.uuid4().hex
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,100}', operation_id):
        raise HTTPException(status_code=422, detail='operation_id 必须为 8-100 位字母、数字、下划线或短横线')
    task = await service.submit(str(body.node_id), str(sess.get('user_id') or ''), operation_id, body.tool_id, body.action)
    return ok({
        'task_id': str(task.get('task_id') or ''),
        'state': str(task.get('state') or ''),
        'active': bool(task.get('active')),
        'tool_id': body.tool_id,
        'action': body.action,
        'task': task,
    })


@router.post('/plugins/install', status_code=202)
async def install_plugin(body: PluginInstallBody, sess: dict = Depends(current_session)):
    from mino_nexus.contract.native_integrations import retired
    await asyncio.to_thread(_node_row_for_session, body.node_id, studio_id='', sess=sess)
    raise HTTPException(status_code=410, detail=retired())


@router.post("/nodes/{node_id}/plugins/install")
async def install_node_plugin(
    node_id: str,
    body: NodePluginActionBody,
    studio_id: str = Query(default=""),
    sess: dict = Depends(current_session),
):
    await asyncio.to_thread(_node_row_for_session, node_id, studio_id=studio_id, sess=sess)
    kind = str(body.kind or "").strip()
    plugin_id = str(body.plugin_id or "").strip()
    _require_supported_provider(kind, plugin_id)
    if kind not in ("cli", "mcp"):
        raise HTTPException(status_code=400, detail="只有 CLI、MCP 需要安装")
    live = await asyncio.to_thread(_require_live_node, node_id, sess, studio_id)
    out = await _relay_plugin(
        node_id,
        live,
        capability_id="node.plugin_install",
        params={"class": kind, "id": plugin_id},
        timeout=600.0,
    )
    return ok(out)


@router.post("/nodes/{node_id}/plugins/remove")
async def remove_node_plugin(
    node_id: str,
    body: NodePluginActionBody,
    studio_id: str = Query(default=""),
    sess: dict = Depends(current_session),
):
    await asyncio.to_thread(_node_row_for_session, node_id, studio_id=studio_id, sess=sess)
    kind = str(body.kind or "").strip()
    plugin_id = str(body.plugin_id or "").strip()
    _require_supported_provider(kind, plugin_id)
    live = await asyncio.to_thread(_require_live_node, node_id, sess, studio_id)
    out = await _relay_plugin(
        node_id,
        live,
        capability_id="node.plugin_remove",
        params={"class": kind, "id": plugin_id},
        timeout=120.0,
    )
    return ok(out)


@router.post("/nodes/{node_id}/plugins/call")
async def call_node_plugin(
    node_id: str,
    body: NodePluginCallBody,
    studio_id: str = Query(default=""),
    sess: dict = Depends(current_session),
):
    """把插件调用原样转给节点。不做能力白名单：Scout 不认识会自己回 FAIL。"""
    await asyncio.to_thread(_node_row_for_session, node_id, studio_id=studio_id, sess=sess)
    cap = str(body.capability_id or "").strip()
    if not cap:
        raise HTTPException(status_code=400, detail="capability_id 不能为空")
    _require_supported_capability(cap, body.params or {})
    kind = 'mcp' if cap == 'plugin.mcp.figma' else "cli" if cap.startswith("plugin.cli.") else "bot"
    plugin_id = cap.rsplit(".", 1)[-1]
    if plugin_id in {'feishu', 'meego', 'figma'}:
        from mino_nexus.contract.native_integrations import retired
        raise HTTPException(status_code=410, detail=retired())
    if cap == "plugin.bot.send":
        plugin_id = str((body.params or {}).get("kind") or "")
    if cap == "plugin.bot.wechat" or cap.startswith("plugin.im."):
        raise HTTPException(status_code=410, detail="对话渠道能力已移除")
    live = await asyncio.to_thread(_require_live_node, node_id, sess, studio_id)
    params = dict(body.params or {})
    timeout = 90.0 if cap == "plugin.cli.feishu" else 50.0
    out = await _relay_plugin(
        node_id,
        live,
        capability_id=cap,
        params=params,
        timeout=timeout,
    )
    data = dict(out)
    return ok(data)


@router.post("/nodes/{node_id}/command")
async def command_node(
    node_id: str,
    body: NodeCommandBody,
    studio_id: str = Query(default=""),
    sess: dict = Depends(current_session),
):
    await asyncio.to_thread(_node_row_for_session, node_id, studio_id=studio_id, sess=sess)
    cmd = str(body.command or "").strip().lower()
    if cmd == "update":
        raise HTTPException(409, "请使用固定版本更新接口，并提供 operation_id 和 build_id")
    if cmd == "start":
        raise HTTPException(status_code=400, detail="离线专机无法远程启动")
    if cmd not in _REMOTE_COMMANDS:
        raise HTTPException(status_code=400, detail="不支持的节点指令")

    snap = await asyncio.to_thread(stored_node, node_id) or {"node_id": node_id}
    live = get_registry().get_node(node_id)
    row = {**(snap or {}), "node_id": node_id}
    if live is not None:
        row["studio_id"] = live.studio_id or row.get("studio_id") or ""
        row["owner_user_id"] = live.owner_user_id or row.get("owner_user_id") or ""
    if not node_visible(row, sess, studio_id=studio_id):
        raise HTTPException(status_code=404, detail="没有这个节点")

    if live is None or not live.alive or live.send is None:
        raise HTTPException(status_code=409, detail="节点离线，无法下发")

    if cmd == "update":
        update_timeout = 600.0
    else:
        update_timeout = 20.0
    payload = P.Execute(
        run_id="",
        step_idx=-1,
        sn="",
        capability_id=f"node.{cmd}",
        params={"command": cmd, "reason": str(body.reason or "studio")},
        timeout_sec=update_timeout,
    )
    result = live.send(P.MsgType.EXECUTE, payload, timeout=update_timeout + 30.0)
    if inspect.isawaitable(result):
        result = await result
    if result is None:
        hint = "节点未应答"
        if cmd == "update":
            hint = (
                "节点未应答（更新可能仍在下载/安装，或进程已退出未重连）。"
                "请到执行机查看 Scout 日志并执行 mino-scout start 或 launchctl kickstart；"
                "勿用 PATH 里旧的 pip mino-scout（无 update）。"
                "升级请用 ~/.mino/scout/bin/mino-scout update，或在 Workbench 里远程安装。"
            )
        raise HTTPException(status_code=504, detail=hint)
    extra: dict[str, Any] = dict(getattr(result, "extra", None) or {})
    status = getattr(getattr(result, "status", None), "value", None) or getattr(result, "status", "")
    if str(status).lower() in ("pass", "passed", "ok", "success") and cmd in ("sleep", "wake"):
        await asyncio.to_thread(get_registry().note_host_mode, node_id, "asleep" if cmd == "sleep" else "running")
    return ok({
        "node_id": node_id,
        "command": cmd,
        "status": status,
        "summary": getattr(result, "summary", "") or "",
        "error": getattr(result, "error", "") or "",
        "extra": extra,
    })


@router.get("/nodes/{node_id}/update-status")
def scout_update_status(node_id: str, operation_id: str = "", sess: dict = Depends(current_session)):
    _node_row_for_session(node_id, studio_id="", sess=sess)
    from mino_nexus.resources.scout_updates import get, reconcile_operator_receipt
    from mino_nexus.core.async_util import run_sync
    owner = str(sess["user_id"])
    operation = get(node_id, operation_id, owner_user_id=owner)
    if operation_id and operation and operation["state"] == "needs_operator":
        run_sync(reconcile_operator_receipt(node_id, operation_id, owner), timeout=30)
        operation = get(node_id, operation_id, owner_user_id=owner)
    live = get_registry().get_node(node_id)
    return ok({"node_id": node_id, "online": bool(live and live.alive),
        "running_version": live.scout_version if live and live.alive else None,
        "operation": operation})


@router.post("/nodes/{node_id}/update")
def update_scout(node_id: str, body: ScoutUpdateBody, sess: dict = Depends(current_session)):
    _node_row_for_session(node_id, studio_id="", sess=sess)
    from mino_nexus.resources.scout_updates import request
    if body.build_id.lower() == "latest" or body.release_tag.lower() == "latest":
        raise HTTPException(422, "必须指定固定 release tag/build_id")
    if (body.action == "rollback") != bool(body.rollback_of):
        raise HTTPException(422, "rollback 动作必须指定原成功 operation_id")
    params = body.model_dump(exclude={"operation_id", "resume_expired_deadline"})
    return ok(request(node_id, str(sess["user_id"]), body.operation_id, params,
                      resume_expired_deadline=body.resume_expired_deadline))


@router.get("/nodes/{node_id}/update-diagnostics")
def scout_update_diagnostics(node_id: str, operation_id: str = "", sess: dict = Depends(current_session)):
    from mino_nexus.resources.scout_update_diagnostics import diagnose
    return ok(diagnose(node_id, sess, operation_id))


@router.post("/nodes/{node_id}/updates/{operation_id}/cancel")
def cancel_scout_update(node_id: str, operation_id: str, sess: dict = Depends(current_session)):
    _node_row_for_session(node_id, studio_id="", sess=sess)
    from mino_nexus.resources.scout_updates import cancel
    return ok(cancel(node_id, operation_id, owner=str(sess["user_id"])))


@router.post("/nodes/{node_id}/updates/{operation_id}/reconcile-unstarted")
def reconcile_unstarted_scout_update(node_id: str, operation_id: str, sess: dict = Depends(current_session)):
    _node_row_for_session(node_id, studio_id="", sess=sess)
    from mino_nexus.resources.scout_updates import reconcile_unstarted
    from mino_nexus.core.async_util import run_sync
    return ok(run_sync(reconcile_unstarted(node_id, operation_id, str(sess["user_id"])), timeout=30))


class NodeToolTaskBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,100}$")
    tool_id: str = Field(pattern=r"^(chromium|adb\.keyboard|appium)$")
    action: str = Field(pattern=r"^(install|update)$")


class NodeRepoAppsSyncBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(default="", max_length=120)
    repo_url: str = Field(default="", max_length=500)
    revision: str = Field(min_length=7, max_length=64)
    branch: str = Field(default="", max_length=200)
    apps: dict[str, Any]
    replace_all: bool = True


@router.put("/node/repo-apps")
def sync_node_repo_apps(
    body: NodeRepoAppsSyncBody,
    x_mino_node_id: str = Header(default="", alias="X-Mino-Node-Id"),
    x_mino_node_token: str = Header(default="", alias="X-Mino-Node-Token"),
):
    """由已认证本机 Scout 同步已提交的 config.yaml 应用清单，免除 Agent 手工调用 repo_apps_sync。"""
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import repo_apps
    from mino_nexus.resources.runtime_tokens import authenticate_node_credential

    try:
        identity = authenticate_node_credential(x_mino_node_token, x_mino_node_id)
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail={"reason_code": "node_auth_failed", "message": str(exc)}) from exc
    try:
        with execution_user(identity["user_id"]):
            doc = repo_apps.sync_from_node(
                identity["node_id"],
                identity["user_id"],
                project_id=body.project_id,
                repo_url=body.repo_url,
                revision=body.revision,
                branch=body.branch,
                apps=body.apps,
                replace_all=body.replace_all,
            )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail={"reason_code": "node_permission_denied", "message": str(exc)}) from exc
    except KeyError as exc:
        code = str(exc.args[0]) if exc.args else "project_not_found"
        raise HTTPException(status_code=404, detail={"reason_code": code, "message": "未找到对应项目或未绑定脚本仓库"}) from exc
    except ValueError as exc:
        msg = str(exc)
        code = "repo_apps_invalid"
        for prefix in ("repo_url_mismatch", "project_repo_ambiguous"):
            if msg.startswith(prefix):
                code = prefix
                break
        raise HTTPException(status_code=422, detail={"reason_code": code, "message": msg}) from exc
    return ok(doc, msg="已由 Scout 同步仓库应用清单")


@router.get("/nodes/{node_id}/tools")
async def node_tools(node_id: str, sess: dict = Depends(current_session)):
    from mino_nexus.resources import node_tools as service
    return ok(await service.tools(node_id, str(sess.get("user_id") or "")))


@router.post("/nodes/{node_id}/tool-tasks", status_code=202)
async def create_node_tool_task(node_id: str, body: NodeToolTaskBody, sess: dict = Depends(current_session)):
    from mino_nexus.resources import node_tools as service
    return ok(await service.submit(node_id, str(sess.get("user_id") or ""), body.operation_id, body.tool_id, body.action))


@router.get("/nodes/{node_id}/tool-tasks/{task_id}")
async def read_node_tool_task(node_id: str, task_id: str, sess: dict = Depends(current_session)):
    from mino_nexus.resources import node_tools as service
    return ok(await service.refresh_task(node_id, str(sess.get("user_id") or ""), task_id))
