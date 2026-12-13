"""MCP 端点（Streamable HTTP，JSON-RPC over POST）。工具来源是助手工具表，不是全量 OpenAPI。

鉴权：OAuth 2.1 访问令牌，或 Workbench 生成的手动 MCP token。工具以令牌主人的身份经 run_tool 执行，
走的是和 IM 助手同一条路径，所以同样受门禁约束。
"""
from __future__ import annotations

import asyncio
import json
import logging
import hashlib
import os
import math
import re
from typing import Any

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse, Response

from mino_nexus.core.http_util import bearer
from mino_nexus.core import mcp_sessions
from mino_nexus.contract.retry import retry_hint
from mino_nexus.core.bounded_workers import BoundedWorkers, WorkerDeadline, WorkerOverloaded
from mino_nexus.core.wait_signals import WaitCapacity, WaitSignals
from mino_nexus.api.observation_transport import ObservationDisconnected, until_disconnected
from mino_nexus.assistant import store as assistant_store
from mino_nexus.assistant.assistant_tools import all_tools, run_tool, tool_by_function_name


def function_name(tool_id: str) -> str:
    return str(tool_id).replace(".", "_")

router = APIRouter(tags=["MCP"])

PROTOCOL = "2025-03-26"
_IDEMPOTENCY_META = "io.mino/idempotency-key"
_IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9_.:-]{16,128}")

_AUTH_WORKERS = BoundedWorkers("mcp-auth", max(4, int(os.environ.get("MINO_MCP_AUTH_WORKERS", "32") or 32)))
_CONTROL_WORKERS = BoundedWorkers("mcp-control", max(4, int(os.environ.get("MINO_MCP_CONTROL_WORKERS", "32") or 32)))
_TASK_CANCEL_WORKERS = BoundedWorkers("mcp-task-cancel", 4)
_EVIDENCE_WORKERS = BoundedWorkers("mcp-evidence", 4)
_CANCEL_WORKERS = BoundedWorkers("mcp-cancel", 2)
_TOOL_WORKERS = BoundedWorkers("mcp-tools", 8)
_CONTROL_TOOLS = frozenset({
    "agent_guide", "tool_search", "agent_task_get", "agent_task_list", "agent_task_inbox",
    "task_get", "task_list", "task_snapshot", "task_admission", "session_list",
    "fabric_devices", "fabric_run_status", "fabric_runs_list",
})
_DURABLE_CANCEL_TOOLS = frozenset({"task_cancel", "fabric_run_cancel"})
_EVIDENCE_TOOLS = frozenset({
    "debug_case_status", "session_record", "session_events", "session_artifact", "session_screenshot",
})
_CANCEL_TOOLS = frozenset({"debug_case_cancel", "debug_case_close"})
_ASYNC_WAIT_TOOLS = frozenset({"task_wait", "debug_case_wait"})
_WAIT_ADMISSION = WaitSignals()


def request_pools():
    return (_AUTH_WORKERS, _CONTROL_WORKERS, _TASK_CANCEL_WORKERS, _EVIDENCE_WORKERS, _CANCEL_WORKERS, _TOOL_WORKERS)


def _dispatch_budget(msg):
    method = msg.get("method")
    params = msg.get("params")
    params = params if isinstance(params, dict) else {}
    name = params.get("name")
    args = params.get("arguments")
    args = args if isinstance(args, dict) else {}
    if name == "tool_invoke":
        name = args.get("name")
        args = args.get("arguments")
        args = args if isinstance(args, dict) else {}
    if isinstance(name, str):
        name = function_name(name)
    if isinstance(name, str) and name in _DURABLE_CANCEL_TOOLS:
        return _TASK_CANCEL_WORKERS, 15.0
    control = method != "tools/call" or (isinstance(name, str) and name in _CONTROL_TOOLS)
    if control:
        return _CONTROL_WORKERS, 15.0
    # Remote evidence/stop waits cannot consume local index or durable cancel admission.
    if isinstance(name, str) and name in _EVIDENCE_TOOLS:
        return _EVIDENCE_WORKERS, 30.0
    if isinstance(name, str) and name in _CANCEL_TOOLS:
        return _CANCEL_WORKERS, 45.0
    requested = args.get("timeout_sec")
    try:
        requested = float(requested)
    except (TypeError, ValueError, OverflowError):
        requested = 0.0
    timeout = max(120.0, min(requested, 3600.0) + 15.0) if math.isfinite(requested) else 120.0
    return _TOOL_WORKERS, timeout


def _worker_error(rid, exc):
    unknown = isinstance(exc, WorkerDeadline)
    result = _rpc_error(rid, -32002 if unknown else -32001,
                        "MCP worker deadline exceeded" if unknown else "MCP worker capacity exhausted")
    result["error"]["data"] = {
        "reason_code": "mcp_outcome_unknown" if unknown else "mcp_overloaded",
        "pool": str(exc), "operation_started": unknown, "retryable": not unknown,
        "required_action": "读取原任务回执；禁止自动重放写操作" if unknown else "稍后重试；本次未派发",
    }
    if not unknown:
        result['error']['data'].update(status=429, retry_after=2,
            wait_hint={'seconds': 2, 'action': 'wait_then_retry_if_safe'}, automatic_replay_allowed=False)
    return result


async def _dispatch_message(uid, msg, token_scope, *, probe=False, receive=None):
    if not probe and _is_async_wait(msg):
        try:
            with _WAIT_ADMISSION.subscribe(uid):
                operation = _handle_wait(uid, msg, token_scope)
                return await until_disconnected(receive, operation) if receive is not None else await operation
        except WaitCapacity:
            return _worker_error(msg.get("id"), WorkerOverloaded("mcp-wait"))
    pool, timeout = _dispatch_budget(msg)
    # Labels are fixed categories, never caller-supplied arguments or tokens.
    label = pool.name.removeprefix("mcp-")
    try:
        if probe:
            return await pool.run(_handle, uid, msg, timeout=timeout, label=label)
        return await pool.run(_handle_owned, uid, msg, token_scope, timeout=timeout, label=label)
    except (WorkerDeadline, WorkerOverloaded) as exc:
        return _worker_error(msg.get("id"), exc)

# 有界工具响应减少上下文占用；超出部分改用引用分页读取。
RESPONSE_BYTES = 65536
SESSION_EVENTS_BYTES = 49152
# 跑批主路径必须能一次拿到逐条回执，否则要重查；这些工具保留更大的预算。
_RESULT_BYTES = {
    "case.run": 131072,
    "task.get": 131072,
    "task.snapshot": 65536,
    "task.wait": 65536,
    "fabric.run.status": 131072,
}


def _result_budget(spec_id: str) -> int:
    return _RESULT_BYTES.get(str(spec_id or ""), RESPONSE_BYTES)


def _context_usage(args, body):
    return {"scope": "mcp_transport_only", "arguments_bytes": len(json.dumps(args, ensure_ascii=False, default=str).encode()),
            "payload_bytes": len(json.dumps(body, ensure_ascii=False, default=str).encode()),
            "external_agent_tokens": None}


def _rpc_error(rid: Any, code: int, message: str, *, rejected: str = "") -> dict[str, Any]:
    error = {"code": code, "message": message}
    if rejected:
        error["data"] = {"reason_code": rejected, "operation_started": False}
    return {"jsonrpc": "2.0", "id": rid, "error": error}


def _annotations(spec: dict[str, Any]) -> dict[str, Any]:
    """MCP 2025-03-26 tool annotations。只做客户端提示，不替代服务端校验。"""
    write = str(spec.get("risk") or "") == "write"
    return {
        "title": str(spec.get("title") or spec.get("id") or ""),
        "readOnlyHint": not write,
        "destructiveHint": False,
        "idempotentHint": not write or str(spec.get("id") or "").startswith("agent.workflow."),
        "openWorldHint": False,
    }


# Bounds are part of the caller contract, not optional server-only metadata.
_SCHEMA_VALIDATION_ONLY = frozenset({
    "$schema", "title",
})
# 这些键下面是「名字 -> 子 schema」的映射，名字不是 schema 关键字，不能当关键字裁掉。
_SCHEMA_KEY_MAPS = frozenset({"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"})
_SCHEMA_CHILDREN = frozenset({"items", "additionalItems", "additionalProperties", "unevaluatedItems",
                              "unevaluatedProperties", "contains", "propertyNames", "not", "if", "then", "else"})
_SCHEMA_ARRAYS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})


def _compact_schema(node: Any) -> Any:
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key in _SCHEMA_VALIDATION_ONLY:
                continue
            if key in _SCHEMA_KEY_MAPS and isinstance(value, dict):
                out[key] = {name: _compact_schema(sub) for name, sub in value.items()}
            elif key in _SCHEMA_CHILDREN:
                out[key] = ([_compact_schema(item) for item in value] if isinstance(value, list)
                            else _compact_schema(value))
            elif key in _SCHEMA_ARRAYS and isinstance(value, list):
                out[key] = [_compact_schema(item) for item in value]
            else:
                # enum/default/const/examples are instance data, not child schemas.
                out[key] = value
        return out
    return node


def _task_schema(spec):
    from copy import deepcopy
    schema = deepcopy(spec.get("params_schema") or {"type": "object", "properties": {}})
    if not str(spec.get("id") or "").startswith("agent.task."):
        schema.setdefault("properties", {})["agent_task_id"] = {
            "type": "string",
            "description": "Required for explicit testing/QA workflows: use task_id from agent_task_start. Optional for ordinary development, operations, and read-only diagnostics."}
        from mino_nexus.contract.agent_task_policy import requires_task
        if requires_task(str(spec.get("id") or "")):
            required = schema.setdefault("required", [])
            if "agent_task_id" not in required:
                required.append("agent_task_id")
    return _compact_schema(schema)


def _catalog_payload() -> list[dict[str, Any]]:
    """工具表里的 Nexus 自有能力 + 两个转给 Scout 的转发入口。"""
    from mino_nexus.assistant.assistant_tools import forward_tool_specs

    rows = [
        {
            "name": function_name(t["id"]),
            "title": str(t.get("title") or t["id"]),
            "description": t.get("description", ""),
            "inputSchema": _task_schema(t),
            "annotations": _annotations(t),
        }
        for t in all_tools()
        if "mcp" in (t.get("surfaces") or ["mcp"])
    ]
    forwarded = forward_tool_specs()
    for item in forwarded:
        item["inputSchema"] = _task_schema({"params_schema": item.get("inputSchema", {})})

    return rows + forwarded


def _tools_payload() -> list[dict[str, Any]]:
    from mino_nexus.assistant.tool_discovery import CORE_TOOLS, entry_tools
    rows = _catalog_payload()
    if os.environ.get("MINO_MCP_TOOL_MODE", "progressive") == "full":
        return rows + entry_tools()
    return [row for row in rows if row["name"] in CORE_TOOLS] + entry_tools()


def _discovery_call(uid: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    from mino_nexus.assistant.tool_discovery import invocation, search
    try:
        catalog = _catalog_payload()
        if name == "tool_search":
            import time
            started = time.monotonic()
            data = search(catalog, args)
            data["context_usage"] = _context_usage(args, data)
            try:
                assistant_store.save_turn({
                    "turn_id": assistant_store.new_turn_id(), "user_id": uid, "surface": "mcp", "channel": "mcp",
                    "status": "error" if "code" in data else "ok", "intent": "tool_search",
                    "steps": [{"tool": "tool_search", "label": "工具目录", "status": "error" if "code" in data else "ok",
                               "args_brief": "bounded catalog search", "context_usage": data["context_usage"]}],
                    "elapsed_ms": int((time.monotonic() - started) * 1000)})
            except Exception:
                logging.getLogger(__name__).exception("MCP catalog history recording failed")
            return {"isError": "code" in data, "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]}
        target, arguments = invocation(catalog, args)
    except ValueError as exc:
        return _discovery_error(name, args, exc)
    # Resolve before tracked_mcp so the target's original binding and write gates apply.
    return _call(uid, target, arguments)


def _discovery_error(name, args, exc):
    from mino_nexus.assistant.tool_discovery import entry_tools

    code = str(exc)
    err_body: dict[str, Any] = {
        "code": code, "retryable": False,
        "operation_executed": False,
        "legal_arguments": entry_tools()[0]["inputSchema"] if name == "tool_search" else entry_tools()[1]["inputSchema"],
        "example": {"name": "debug_case_wait"} if name == "tool_search" else {"name": "task_snapshot", "arguments": {"task_id": "<original-task-id>"}},
        "hint": "按返回的合法范围修正参数；本次未执行，不是产品 FAIL 或永久 BLOCKED。",
    }
    if code == "tool_schema_changed" and isinstance(args.get("name"), str):
        from mino_nexus.assistant.tool_discovery import SEARCH_BYTES, schema_hash
        wanted = args["name"].replace(".", "_")
        row = next((r for r in _catalog_payload() if r["name"] == wanted), None)
        if row is not None:
            refreshed = {"name": row["name"], "schema_hash": schema_hash(row), "inputSchema": row["inputSchema"]}
            if len(json.dumps(refreshed, ensure_ascii=False).encode()) <= SEARCH_BYTES:
                err_body["refreshed_schema_hash"] = refreshed["schema_hash"]
                err_body["refreshed_input_schema"] = refreshed["inputSchema"]
                err_body["hint"] = "工具 schema 已更新，已附最新 schema_hash 与 inputSchema；核对参数后直接用新 schema_hash 重试，无需重搜。"
    return {"isError": True, "content": [{"type": "text", "text": json.dumps(err_body, ensure_ascii=False)}]}

def _call_forward(uid: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """转发工具的执行与回包。错误码与工具表那批保持一致，方便客户端统一处理。"""
    import time

    from mino_nexus.assistant.assistant_tools import call_forward_tool

    started = time.time()
    from mino_nexus.assistant.agent_task_runtime import tracked_tool
    out = tracked_tool(lambda: call_forward_tool(name, args, user_id=uid),
                       {"id": name, "title": name}, args, owner=uid)
    code = "" if out.ok else _error_code(out.status)
    body = {"ok": out.ok, "summary": out.summary, "data": out.data}
    if code:
        body["code"] = code
        body["retryable"] = code in {"conflict", "rate_limited"} or (code == "result_uncertain" and name == "nexus_resolve")
        body["hint"] = _error_hint(code)
    if code == 'rate_limited':
        _rate_hint(body, out.data)
    # 离线/拒绝时 Scout 给的原始 code 优先透出，别被通用 code 盖掉。
    if not out.ok and isinstance(out.data, dict) and out.data.get("code"):
        body["code"] = str(out.data["code"])
    body["context_usage"] = _context_usage(args, body)
    try:
        assistant_store.save_turn({
            "turn_id": assistant_store.new_turn_id(), "user_id": uid, "surface": "mcp", "channel": "mcp",
            "status": "ok" if out.ok else "error",
            "intent": str(args.get("capability_id") or name),
            "steps": [{"tool": name, "label": str(args.get("capability_id") or name),
                       "status": "ok" if out.ok else "error",
                       "ms": int((time.time() - started) * 1000),
                       "context_usage": body["context_usage"],
                       "args_brief": json.dumps({k: v for k, v in args.items() if k != "params"},
                                                 ensure_ascii=False)[:180]}],
            "elapsed_ms": int((time.time() - started) * 1000),
        })
    except Exception:
        logging.getLogger(__name__).exception("MCP history recording failed: %s", name)
    payload = json.dumps(body, ensure_ascii=False, default=str)
    budget = _result_budget(name)
    if len(payload.encode("utf-8")) > budget:
        return _oversized_result(body, write=name != "nexus_resolve", budget=budget)
    return {"isError": not out.ok, "content": [{"type": "text", "text": payload}]}


def _oversized_result(body: dict[str, Any], *, write: bool, budget: int = RESPONSE_BYTES) -> dict[str, Any]:
    data = body.get("data")
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    refs = {}
    if isinstance(data, dict):
        for key in ("task_id", "run_id", "session_id", "attempt_id", "client_request_id",
                    "operation_id", "workflow_id", "artifact_id", "request_id", "report_id"):
            value = data.get(key)
            if isinstance(value, str) and 0 < len(value) <= 256:
                refs[key] = value
    succeeded = write and bool(body.get("ok"))
    payload = {"ok": succeeded, "code": "response_truncated" if succeeded else "response_too_large", "retryable": not write,
               "truncated": True,
               "operation_ok": bool(body.get("ok")), "response_omitted": True, "data": refs,
               "summary": f"响应超过 {budget // 1024}KB；操作回执引用已保留，正文未返回。",
               "hint": ("先按原任务/原请求引用查询结果，不要重复执行写操作" if write
                        else "缩小查询范围或分页读取（session_events 用 from_seq，agent_workflow_get 用 section/cursor，agent_task_list 用 detail=summary/limit=10/offset），不要重复相同大查询")}
    return {"isError": not succeeded, "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}


def _error_code(status: int | None) -> str:
    return {
        401: "auth_required",
        403: "forbidden",
        404: "not_found",
        400: "invalid_argument",
        409: "conflict",
        422: "invalid_argument",
        429: "rate_limited",
        503: "result_uncertain",
    }.get(int(status or 0), "tool_failed")


def _error_hint(code: str) -> str:
    return {
        "auth_required": "重新连接 MCP，在浏览器里完成授权",
        "forbidden": "当前账号没有该项目的写权限，或该工具不允许经 MCP 调用",
        "not_found": "检查 project_id/app_id/state_id/account_id/control_id/block_id 是否来自同一项目的最新列表",
        "conflict": "先重新读取最新状态（revision/租约）再决定是否重试，不要盲改",
        "invalid_argument": "按 inputSchema 修正参数；不要用手机号、页面标题猜 id",
        "rate_limited": "按服务端等待提示退避；不要立即重试、重复全量查询或重放写操作。连续限流则保留原任务并报告阻塞",
        "result_uncertain": "结果不确定；先查询原对象/原任务，不要重复执行写操作",
    }.get(code, "先读取最新状态，再决定是否重试")


def _rate_hint(body, data):
    delay = retry_hint(data)
    body.update(status=429, retry_after=delay, automatic_replay_allowed=False,
                wait_hint={'seconds': delay, 'action': 'wait_then_retry_if_safe'})


from mino_nexus.assistant.agent_task_runtime import tracked_mcp, tracked_mcp_wait


@tracked_mcp
def _call(uid: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    import time

    # 两个转发入口先接：它们不在工具表里，走的是「原样交给 Scout」这条路。
    if name in {"nexus_forward", "nexus_resolve"}:
        return _call_forward(uid, name, args if isinstance(args, dict) else {})
    spec = tool_by_function_name(name)
    if spec is None or "mcp" not in (spec.get("surfaces") or ["mcp"]):
        return {"isError": True, "content": [{"type": "text", "text": f"没有这个工具：{name}"}]}
    if spec['id'] == 'agent.task.list':
        args = {**(args if isinstance(args, dict) else {}), 'detail': (args or {}).get('detail', 'summary')}
    if spec["id"] == "session.events":
        # Scout moves a larger event payload into an artifact that session_artifact
        # can page, so keep each page well inside the MCP response budget.
        args = {**(args if isinstance(args, dict) else {}), "max_bytes": SESSION_EVENTS_BYTES}
    profile = assistant_store.get_profile(uid)
    started = time.time()
    out = run_tool(spec, args if isinstance(args, dict) else {}, user_id=uid, profile=profile, surface="mcp")
    return _format_call(uid, name, args, spec, out, started)


@tracked_mcp_wait
async def _call_wait(uid, name, args):
    import time
    from mino_nexus.assistant.assistant_tools import run_wait_tool

    spec = await asyncio.to_thread(tool_by_function_name, name)
    if (spec is None or str(spec.get("id", "")).replace(".", "_") not in _ASYNC_WAIT_TOOLS
            or spec.get("risk") != "read" or "mcp" not in (spec.get("surfaces") or ["mcp"])):
        return {"isError": True, "content": [{"type": "text", "text": f"没有这个工具：{name}"}]}
    started = time.time()
    out = await run_wait_tool(spec, args, user_id=uid)
    return await asyncio.to_thread(_format_call, uid, name, args, spec, out, started)


def _format_call(uid, name, args, spec, out, started):
    import time

    code = "" if out.ok else _error_code(out.status)
    body = {"ok": out.ok, "summary": out.summary, "data": out.data}
    if getattr(out, "operation_started", None) is not None:
        body["operation_started"] = out.operation_started
    if code:
        body["code"] = code
        body["retryable"] = code in {"conflict", "rate_limited"} or (code == "result_uncertain" and spec.get("risk") == "read")
        body["hint"] = _error_hint(code)
    if isinstance(out.data, dict) and out.data.get("reason_code") == "mcp_request_identity_conflict":
        body.update(code="mcp_request_identity_conflict", retryable=False, operation_started=False,
                    hint="此标识已绑定原参数；核对原操作回执，不要改参数后重试")
    if out.status == 422:
        body['parameter_contract'] = _compact_schema(spec.get('params_schema') or {})
        body['business_verdict'] = 'not_evaluated'
    if code == 'rate_limited':
        _rate_hint(body, out.data)
    if code == 'not_found' and spec['id'] in {'task.snapshot', 'task.wait'}:
        body['hint'] = ('task_id 是 Scout 执行任务 ID。Agent 看板 ID 请用 agent_task_get(task_id=<原 agent_task_id>)；'
                        'agent_task_id 字段只绑定所属看板，不替代 task_id。先查原派发回执，不猜 ID 或重派。')
    if code == 'not_found' and spec['id'] == 'agent.task.get':
        body['hint'] = ('该候选任务未找到：无关旧候选只记录/淘汰，不阻断已成功登记的新任务；'
                        '若缺的是当前必需task_id，按原登记回执核验绑定，不猜ID、重启旧任务或重复相同查询。')
    if out.ask:
        body["ask"] = out.ask
        body["options"] = out.options
    # Configuration may contain a rejected plaintext credential. Never copy the
    # raw binding/connection payload into chat history, including failed calls.
    if spec["id"] == "im.send":
        brief = {key: value for key, value in args.items() if key not in {"reply_ctx", "text"}}
        brief["text_length"] = len(str(args.get("text") or ""))
        brief["reply_ctx_keys"] = sorted((args.get("reply_ctx") or {}).keys()) if isinstance(args.get("reply_ctx"), dict) else []
        args_brief = json.dumps(brief, ensure_ascii=False)[:180]
    elif spec["id"] == "logic.page.review.propose":
        brief = {key: value for key, value in args.items() if key not in {"examples", "reason"}}
        brief["examples_count"] = len(args.get("examples") or [])
        brief["reason_length"] = len(str(args.get("reason") or ""))
        args_brief = json.dumps(brief, ensure_ascii=False)[:180]
    elif str(spec["id"]).startswith(("resource.account", "resource.log")):
        brief = {key: value for key, value in args.items() if key not in {"q", "account_ident"}}
        if any(key in args for key in ("q", "account_ident")):
            brief["ident_query"] = "已省略"
        args_brief = json.dumps(brief, ensure_ascii=False)[:180]
    else:
        args_brief = json.dumps(args, ensure_ascii=False)[:180]
    body["context_usage"] = _context_usage(args, body)
    try:
        assistant_store.save_turn({
            "turn_id": assistant_store.new_turn_id(), "user_id": uid, "surface": "mcp", "channel": "mcp",
            "status": "ok" if out.ok else "error", "intent": spec.get("title") or spec["id"],
            "steps": [{"tool": spec["id"], "label": spec.get("title") or spec["id"], "status": "ok" if out.ok else "error",
                       "ms": out.elapsed_ms, "args_brief": args_brief, "context_usage": body["context_usage"]}],
            "elapsed_ms": int((time.time() - started) * 1000),
        })
    except Exception:
        logging.getLogger(__name__).exception("MCP history recording failed: %s", name)
    if spec["id"] == "session.screenshot" and out.ok:
        data = out.data.get("data", out.data) if isinstance(out.data, dict) else {}
        if isinstance(data, dict) and data.get("image_base64"):
            metadata = {key: value for key, value in data.items() if key != "image_base64"}
            return {"isError": False, "content": [
                {"type": "text", "text": json.dumps(metadata, ensure_ascii=False)},
                {"type": "image", "data": data["image_base64"], "mimeType": data["mimeType"]}]}
    payload = json.dumps(body, ensure_ascii=False, default=str)
    budget = _result_budget(str(spec["id"]))
    if len(payload.encode("utf-8")) > budget:
        return _oversized_result(body, write=spec.get("risk") != "read", budget=budget)
    return {
        "isError": not out.ok,
        "content": [{"type": "text", "text": payload}],
    }


def _handle(uid: str, msg: dict[str, Any]) -> dict[str, Any] | None:
    method = str(msg.get("method") or "")
    rid = msg.get("id")
    if msg.get("jsonrpc") != "2.0" or not method or ("params" in msg and not isinstance(msg["params"], dict)) or isinstance(rid, bool) or (rid is not None and not isinstance(rid, (str, int))):
        return _rpc_error(None, -32600, "无效的 JSON-RPC 2.0 请求")
    if rid is None and method.startswith("notifications/"):
        return None
    if rid is None:
        return _rpc_error(None, -32600, "工具请求必须包含稳定的 id")
    if method == "initialize":
        from mino_nexus.assistant.agent_contract import AGENT_INSTRUCTIONS

        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": PROTOCOL,
            "capabilities": {"tools": {"listChanged": os.environ.get("MINO_PROMPTS_RELOAD") == "1"}},
            "serverInfo": {"name": "mino-nexus", "version": "1"},
            "instructions": AGENT_INSTRUCTIONS,
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": _tools_payload()}}
    if method == "tools/call":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        name, arguments = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or not name.strip() or not isinstance(arguments, dict):
            return _rpc_error(rid, -32602, "工具 name 必须是非空字符串，arguments 必须是对象")
        return {"jsonrpc": "2.0", "id": rid, "result": (_discovery_call(uid, name, arguments) if name in {"tool_search", "tool_invoke"} else _call(uid, name, arguments))}
    return _rpc_error(rid, -32601, f"不支持的方法 {method}")


def _owned_call_scope(msg, token_scope):
    strict = token_scope.startswith("session:")
    rid = msg.get("id")
    mutation_scope = f"mcp:{token_scope}:{rid}"
    if strict:
        # JSON-RPC string and numeric identifiers are distinct.
        mutation_scope = f"mcp:{token_scope}:{hashlib.sha256(json.dumps(rid).encode()).hexdigest()}"
    params = msg.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    if (msg.get("method") == "tools/call" and type(rid) in (str, int)
            and isinstance(meta, dict) and _IDEMPOTENCY_META in meta):
        key = meta[_IDEMPOTENCY_META]
        if not isinstance(key, str) or not _IDEMPOTENCY_KEY.fullmatch(key):
            return _rpc_error(rid, -32602, "MCP 写入幂等标识格式无效", rejected="mcp_idempotency_key_invalid")
        mutation_scope = "mcp:request:" + hashlib.sha256(key.encode()).hexdigest()
        strict = True
    return mutation_scope, strict


def _handle_owned(uid: str, msg: dict, token_scope: str):
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.platform.llm import dispatch_log

    scope = _owned_call_scope(msg, token_scope)
    if isinstance(scope, dict):
        return scope
    mutation_scope, strict = scope
    with execution_user(uid):
        token = dispatch_log.bind(assistant_mutation_scope=mutation_scope, assistant_mcp_bound_write=strict)
        try:
            return _handle(uid, msg)
        finally:
            dispatch_log.reset(token)


def _is_async_wait(msg):
    if msg.get("jsonrpc") != "2.0" or msg.get("method") != "tools/call" or type(msg.get("id")) not in (str, int):
        return False
    params = msg.get("params")
    if not isinstance(params, dict):
        return False
    name, arguments = params.get("name"), params.get("arguments", {})
    if not isinstance(name, str) or not isinstance(arguments, dict):
        return False
    candidate = arguments.get("name") if name == "tool_invoke" else name
    return isinstance(candidate, str) and function_name(candidate) in _ASYNC_WAIT_TOOLS


def _resolve_wait_invocation(args):
    from mino_nexus.assistant.tool_discovery import invocation

    try:
        return invocation(_catalog_payload(), args)
    except ValueError as exc:
        return _discovery_error("tool_invoke", args, exc)


async def _handle_wait(uid, msg, token_scope):
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.platform.llm import dispatch_log

    scope = _owned_call_scope(msg, token_scope)
    if isinstance(scope, dict):
        return scope
    mutation_scope, strict = scope
    params = msg["params"]
    name, arguments = params["name"], params.get("arguments", {})
    rid = msg["id"]
    with execution_user(uid):
        token = dispatch_log.bind(assistant_mutation_scope=mutation_scope, assistant_mcp_bound_write=strict)
        try:
            if name == "tool_invoke":
                resolved = await asyncio.to_thread(_resolve_wait_invocation, arguments)
                if isinstance(resolved, dict):
                    return {"jsonrpc": "2.0", "id": rid, "result": resolved}
                name, arguments = resolved
            return {"jsonrpc": "2.0", "id": rid, "result": await _call_wait(uid, name, arguments)}
        finally:
            dispatch_log.reset(token)


def _unauthorized(request: Request, invalid: bool) -> JSONResponse:
    from mino_nexus.platform import mcp_oauth

    metadata = mcp_oauth.client_origin(
        str(request.base_url), request.headers.get("x-forwarded-port", ""),
    ) + "/.well-known/oauth-protected-resource/mcp"
    challenge = f'Bearer resource_metadata="{metadata}", scope="mcp"'
    detail = "需要授权"
    if invalid:
        challenge += ', error="invalid_token", error_description="The access token is invalid or expired"'
        detail = "令牌无效或已过期"
    return JSONResponse(
        {"detail": detail, "reason_code": "auth_required", "operation_started": False},
        status_code=401,
        headers={"WWW-Authenticate": challenge, "Cache-Control": "no-store"},
    )


def _session_unavailable() -> JSONResponse:
    return JSONResponse({"detail": "MCP 会话服务暂不可用", "reason_code": "mcp_session_unavailable",
                         "operation_started": False, "retryable": True}, status_code=503,
                        headers={"Retry-After": "2", "Cache-Control": "no-store"})


async def _authenticate(request: Request, authorization: str) -> tuple[str, bool, str] | JSONResponse:
    try:
        return await _authenticate_token(request, authorization)
    except (WorkerDeadline, WorkerOverloaded) as exc:
        # Authentication failure never dispatches an operation.
        return JSONResponse({"detail": "MCP authentication temporarily unavailable",
                             "reason_code": "mcp_auth_unavailable", "retryable": True,
                             "operation_started": False}, status_code=503,
                            headers={"Retry-After": "2", "Cache-Control": "no-store"})


async def _authenticate_token(request: Request, authorization: str) -> tuple[str, bool, str] | JSONResponse:
    from mino_nexus.platform import mcp_oauth

    raw = bearer(authorization)
    if not raw:
        return _unauthorized(request, False)
    if raw.startswith("mino_probe_") and await _AUTH_WORKERS.run(assistant_store.resolve_probe_token, raw, timeout=10, label="probe-auth"):
        return "system:probe", True, ""
    if raw.startswith("mino_oat_"):
        try:
            uid, family = await _AUTH_WORKERS.run(
                mcp_oauth.resolve_access_token_identity, raw, mcp_oauth.canonical_resource(str(request.base_url)),
                timeout=10, label="oauth-auth",
            )
        except mcp_oauth.OAuthPage:
            return _unauthorized(request, True)
        return (uid, False, "oauth:" + family) if uid and family else _unauthorized(request, True)
    if raw.startswith("mino_mcp_"):
        uid = await _AUTH_WORKERS.run(assistant_store.resolve_mcp_token, raw, timeout=10, label="token-auth")
        return (uid, False, "manual:" + hashlib.sha256(raw.encode()).hexdigest()) if uid else _unauthorized(request, True)
    return _unauthorized(request, True)


@router.post("/mcp")
async def mcp_post(request: Request, authorization: str = Header(default="")):
    origin = request.headers.get("origin", "")
    allowed = {value.strip().rstrip("/") for value in os.environ.get("MINO_MCP_ALLOWED_ORIGINS", "").split(",") if value.strip()}
    allowed.add(str(request.base_url).rstrip("/"))
    if origin and origin.rstrip("/") not in allowed:
        return JSONResponse({"detail": "MCP Origin 未获允许"}, status_code=403)
    auth = await _authenticate(request, authorization)
    if isinstance(auth, JSONResponse):
        return auth
    uid, probe, grant = auth
    requested_version = request.headers.get("mcp-protocol-version")
    if requested_version and requested_version != PROTOCOL:
        return JSONResponse({"detail": f"仅支持 MCP {PROTOCOL}",
                             "reason_code": "mcp_protocol_version_unsupported",
                             "operation_started": False}, status_code=400)
    session = request.headers.get(mcp_sessions.HEADER)
    if session is not None:
        try:
            valid_session = not probe and await _AUTH_WORKERS.run(
                mcp_sessions.matches, session, uid, grant, timeout=10, label="session-check")
        except (OSError, RuntimeError, ValueError):
            return _session_unavailable()
        if not valid_session:
            return JSONResponse({"detail": "MCP 会话已失效，请重新 initialize",
                                 "reason_code": "mcp_session_invalid", "operation_started": False}, status_code=404)
    scope = ("session:" + hashlib.sha256(session.encode()).hexdigest()) if session else (
        hashlib.sha256(bearer(authorization).encode()).hexdigest())
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(_rpc_error(None, -32700, "不是合法 JSON", rejected="mcp_parse_error"), status_code=400)
    if isinstance(body, list) and not body:
        return JSONResponse(_rpc_error(None, -32600, "请求批次不能为空", rejected="mcp_invalid_request"), status_code=400)
    items = body if isinstance(body, list) else [body]
    out = []
    initialized = False
    for msg in items:
        if not isinstance(msg, dict):
            out.append(_rpc_error(None, -32600, "无效请求"))
            continue
        if probe:
            if msg.get("method") not in {"initialize", "ping", "tools/list"}:
                out.append(_rpc_error(msg.get("id"), -32601, "probe token 仅允许 initialize/ping/tools/list"))
            else:
                out.append(await _dispatch_message(uid, msg, "", probe=True))
            continue
        try:
            res = await _dispatch_message(uid, msg, scope, receive=request.receive)
        except ObservationDisconnected:
            return Response(status_code=499)
        if res is not None:
            out.append(res)
            initialized |= msg.get("method") == "initialize" and "result" in res
    if not out:
        return Response(status_code=202)
    headers = {}
    if initialized:
        try:
            headers[mcp_sessions.HEADER] = session or await _AUTH_WORKERS.run(
                mcp_sessions.issue, uid, grant, timeout=10, label="session-issue")
        except (OSError, RuntimeError, ValueError):
            # Only a purely initializing response can truthfully say no operation
            # started; batched calls may already have returned their own receipts.
            if len(items) == 1:
                return _session_unavailable()
        headers["Cache-Control"] = "no-store"
    return JSONResponse(out if isinstance(body, list) else out[0], headers=headers)


@router.get("/mcp")
async def mcp_get(request: Request, authorization: str = Header(default="")) -> Response:
    # 未授权时先给出 OAuth 发现信息。授权后仍不提供服务端推送流。
    auth = await _authenticate(request, authorization)
    if isinstance(auth, JSONResponse):
        return auth
    return Response(status_code=405, headers={"Allow": "POST"})
