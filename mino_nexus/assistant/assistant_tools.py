"""助手工具：从 prompts/assistant/tools 读取，进程内调用现有路由。"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from mino_nexus.platform.llm.repo import list_assistant_tools

_APP: Any = None
_PARAM = re.compile(r"\{([^{}]+)\}")


def bind_app(app: Any) -> None:
    global _APP
    _APP = app


def _app() -> Any:
    if _APP is not None:
        return _APP
    from mino_nexus.app import create_app

    return create_app()


def assert_no_delete(spec: dict[str, Any]) -> None:
    route = str(spec.get("route") or "")
    method, _, path = route.partition(" ")
    if method.upper() != "DELETE" and "/delete" not in path.lower():
        return
    # 对话助手不暴露删除。仅 MCP 的删除工具留给外部 agent，并要求调用前向用户确认。
    if list(spec.get("surfaces") or []) == ["mcp"]:
        return
    raise ValueError(f"删除类接口不能进助手工具表：{route}")


def _tool_routes(spec: dict[str, Any]) -> list[tuple[str, str]]:
    """工具可以实际访问的全部路由。

    少量工具会根据参数选择后端路由；授权与写白名单必须按同一份路由表判断，
    不能只登记默认路由，否则合法调用会被助手 token 拦截。
    """
    route = str(spec.get("route") or "")
    method, _, path = route.partition(" ")
    routes = [(method.upper(), path)]
    if spec.get("id") == "resource.account.import":
        routes.append(("POST", "/project/{project_id}/accounts/import/preview"))
    return routes


def all_tools() -> list[dict[str, Any]]:
    rows = []
    for spec in list_assistant_tools():
        if spec.get("workspace_only") or spec.get("enabled") is False or str(spec.get("id") or "").startswith(("nexus.update", "workbench.update")):
            continue
        assert_no_delete(spec)
        if spec.get("risk") not in ("read", "write"):
            raise ValueError(f"工具档位只有 read / write：{spec.get('id')}")
        rows.append(spec)
    return rows


def get_tool(tool_id: str) -> dict[str, Any] | None:
    for spec in all_tools():
        if spec.get("id") == tool_id:
            return spec
    return None


def list_tools_public() -> list[dict[str, Any]]:
    out = []
    for spec in all_tools():
        out.append({
            "id": spec.get("id"),
            "title": spec.get("title") or spec.get("id"),
            "description": spec.get("description") or "",
            "risk": spec.get("risk"),
            "permissions": list(spec.get("permissions") or ["account_bound", "resource_visible"]),
            "needs_clarification": bool((spec.get("params_schema") or {}).get("required")),
            "write": spec.get("risk") == "write",
            "render_template": spec.get("card") or "answer",
            "error_source": "business_route",
            "surfaces": list(spec.get("surfaces") or ["im", "mcp"]),
            "route": spec.get("route"),
            "async": bool(spec.get("async")),
            "params_schema": spec.get("params_schema") or {"type": "object", "properties": {}},
            "source_path": spec.get("source_path") or "",
            "version": spec.get("version"),
            "sha": spec.get("sha256") or "",
        })
    return out


def openai_tools() -> list[dict[str, Any]]:
    tools = []
    for spec in all_tools():
        name = str(spec.get("id") or "").replace(".", "_")
        tools.append({
            "type": "function",
            "function": {
                "name": name,
                "description": str(spec.get("description") or spec.get("title") or name),
                "parameters": spec.get("params_schema") or {"type": "object", "properties": {}},
            },
        })
    tools.append({
        "type": "function",
        "function": {
            "name": "reply",
            "description": "Reply directly to the user with this text when no business API call is needed.",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        },
    })
    return tools


def tool_by_function_name(name: str) -> dict[str, Any] | None:
    raw = str(name or "")
    if raw == "reply":
        return None
    for spec in all_tools():
        if str(spec.get("id") or "").replace(".", "_") == raw or spec.get("id") == raw:
            return spec
    return None


def route_allowed(method: str, path: str) -> bool:
    """助手 token 和 MCP token 只能打工具表里的路由，以及 MCP 端点本身。

    转给 Scout 的统一入口 `/forward/*` 也放行：它不新增能力，只是把
    `capability_id` 原样交给节点，能力判定在 Scout 侧。删除路由同样必须
    在工具表中精确登记；业务路由继续按当前登录用户做资源权限校验。
    """
    method = method.upper()
    path = path.split("?", 1)[0]
    if method == "POST" and path == "/mcp":
        return True
    if path in _FORWARD_PATHS:
        return True
    for spec in all_tools():
        for rmethod, rpath in _tool_routes(spec):
            if rmethod != method:
                continue
            pattern = "^" + _PARAM.sub(r"[^/]+", rpath) + "$"
            if re.match(pattern, path):
                return True
    return False


def write_allowed(method: str, path: str) -> bool:
    method = method.upper()
    path = path.split("?", 1)[0]
    if method in ("GET", "HEAD", "OPTIONS"):
        return True
    for spec in all_tools():
        for rmethod, rpath in _tool_routes(spec):
            if rmethod != method:
                continue
            pattern = "^" + _PARAM.sub(r"[^/]+", rpath) + "$"
            if re.match(pattern, path):
                return True
    return False


@dataclass
class ToolOutcome:
    ok: bool
    status: int = 0
    data: Any = None
    summary: str = ""
    ask: str = ""
    options: list[str] = field(default_factory=list)
    elapsed_ms: int = 0
    tool_id: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    field: str = ""
    operation_started: bool | None = None


def _pick(data: Any, paths: list[str]) -> Any:
    if not paths:
        return data
    for path in paths:
        cur: Any = data
        for part in str(path).split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                cur = None
                break
        if cur not in (None, "", [], {}):
            return cur
    return data


def _match_name(rows: list[dict[str, Any]], text: str, *keys: str) -> list[dict[str, Any]]:
    needle = str(text or "").strip().lower()
    if not needle:
        return []
    exact, partial = [], []
    for row in rows:
        values = [str(row.get(key) or "").strip().lower() for key in keys if row.get(key)]
        if needle in values:
            exact.append(row)
        elif any(needle in low or (len(low) >= 2 and low in needle) for low in values):
            partial.append(row)
    return exact or partial


def _visible_devices(user_id: str) -> list[dict[str, Any]]:
    from mino_nexus.platform import auth_store
    from mino_nexus.contract.execution.device import is_physical_platform
    from mino_nexus.resources.node_registry import get_registry
    from mino_nexus.resources.node_store import get_node, node_visible
    from mino_nexus.resources.ui_devices import ui_devices

    sess = auth_store.api_session_for(user_id) or {}
    rows = []
    for device in ui_devices():
        node_id = str(device.get("node_id") or device.get("current_scout_id") or "")
        node = get_registry().get_node(node_id)
        snapshot = node.brief() if node else (get_node(node_id) or {})
        # 实体手机不归节点账号所有：插在哪台 Scout 上就对该用户可见。
        if is_physical_platform(device.get("platform"), device.get("device_kind")) or node_visible(snapshot, sess):
            rows.append(device)
    return rows


def _resolve_one(resolver: str, value: str, *, user_id: str = "", scope: dict[str, Any] | None = None) -> tuple[str, str, list[str], bool]:
    """返回 (id, label, 候选名)。多个候选时 id 为空。"""
    text = str(value or "").strip()
    scope = scope or {}
    if not text or resolver == "":
        return text, text, [], False
    if resolver == "project.by_name":
        from mino_nexus.resources.project_store import list_projects

        rows = [{"id": p.get("id"), "name": p.get("name")} for p in list_projects()]
    elif resolver == "app.by_name":
        from mino_nexus.resources.project_store import list_projects

        rows = []
        for project in list_projects():
            if scope.get("project_id") and str(project.get("id")) != str(scope["project_id"]):
                continue
            for app in project.get("apps") or []:
                rows.append({"id": app.get("id"), "name": app.get("name"), "project_id": project.get("id")})
    elif resolver == "channel.by_name":
        from mino_nexus.resources import project_store as ps

        pid = str(scope.get("project_id") or "")
        if scope.get("app_id"):
            pid = str(ps.require_app(str(scope["app_id"])).get("project_id") or "")
        if not pid:
            return "", "", [], False
        from mino_nexus.assistant.assistant_targets import channel_candidates
        definitions = [{"id": channel.get("id"), "name": channel.get("alias") or channel.get("label") or channel.get("id"),
                        "alias": channel.get("alias"), "label": channel.get("label"), "app_identifier": channel.get("app_identifier")}
                       for channel in ps.project_env(pid).get("channels") or []]
        if scope.get("app_id"):
            # 应用上下文下先限定到该应用自己的渠道，再匹配名称。
            # 否则通用名称 web 会先命中项目全局 channel，但它不是可执行的
            # web.app_<APP> 渠道，后续 device_list/debug_case 会把设备全部过滤掉。
            valid = {row["id"] for row in channel_candidates(scope, user_id, require_available=False)["items"]}
            definitions = [row for row in definitions if row["id"] in valid]
        explicit = _match_name(definitions, text, "id", "name", "alias", "label", "app_identifier")
        if len(explicit) == 1:
            return str(explicit[0]["id"]), str(explicit[0]["name"]), [], False
        rows = definitions
    elif resolver == "device.by_alias":
        from mino_nexus.assistant.assistant_targets import compatible_devices, device_brief

        rows = []
        devices = compatible_devices(scope, _visible_devices(user_id))
        exact = [
            device for device in devices
            if text in {str(device.get("sn") or ""), str(device.get("physical_sn") or "")}
        ]
        if len(exact) == 1:
            device = exact[0]
            return str(device.get("sn") or ""), device_brief(device)["display_label"], [], False
        if len(exact) > 1:
            rows = [{
                "id": device.get("sn"),
                "name": device_brief(device)["display_label"],
                "alias": device.get("alias") or device.get("model") or device.get("name"),
                "sn": device.get("sn"),
                "physical_sn": device.get("physical_sn"),
            } for device in exact]
        for device in devices:
            if not device.get("executable"):
                continue
            candidate = {
                "id": device.get("sn"),
                "name": device_brief(device)["display_label"],
                "alias": device.get("alias") or device.get("model") or device.get("name"),
                "sn": device.get("sn"),
                "physical_sn": device.get("physical_sn"),
            }
            if candidate not in rows:
                rows.append(candidate)
    else:
        return text, text, [], False
    hits = _match_name(rows, text, "id", "name", "sn", "physical_sn", "alias", "label", "app_identifier")
    if len(hits) == 1:
        return str(hits[0].get("id") or ""), str(hits[0].get("name") or hits[0].get("id") or ""), [], False
    if not hits:
        names = [str(r.get("name") or r.get("id") or "") for r in rows[:8] if r.get("name") or r.get("id")]
        return "", "", names, False
    options = [str(r.get("name") or r.get("id") or "") for r in hits[:6]]
    return "", "", options, True


_GENERIC_DEVICE = frozenset({"默认设备", "默认", "设备", "那台", "这台", "我的设备", "default", "默认手机", "手机"})


def resolve_args(spec: dict[str, Any], args: dict[str, Any], *, user_id: str = "") -> tuple[dict[str, Any], str, list[str], list[str]]:
    """解析本次调用参数。返回 args, ask, options, 名称解析说明。"""
    notes: list[str] = []
    out = dict(args or {})
    pooled = spec.get("id") == "case.run" and bool(out.get("pool_tags"))
    if pooled and (out.get("sn") or out.get("sns")):
        raise ValueError("sn/sns 与 pool_tags 互斥，不能同时指定")
    from mino_nexus.resources.project_store import list_projects
    projects = list_projects() if out.get("project_id") or out.get("app_id") else []
    apps = [(p, a) for p in projects for a in p.get("apps") or []]
    # Exact typed references are repaired before name matching, never fuzzy-selected.
    raw_project = str(out.get("project_id") or "")
    misplaced = [(p, a) for p, a in apps if str(a.get("id")) == raw_project]
    if len(misplaced) == 1 and not any(str(p.get("id")) == raw_project for p in projects):
        p, a = misplaced[0]
        if not out.get("app_id") or str(out["app_id"]) in {str(a["id"]), str(a.get("name"))}:
            out["project_id"], out["app_id"] = str(p["id"]), str(a["id"])
            notes.append("应用标识已归一化到所属项目")
    app_hits = [(p, a) for p, a in apps if str(out.get("app_id") or "") in {str(a.get("id")), str(a.get("name"))}]
    if len(app_hits) == 1 and raw_project.lower() in {"", "default", "默认"}:
        out["project_id"] = str(app_hits[0][0]["id"])
        notes.append("项目取已确认应用的所属项目")
    if raw_project.lower() in {"default", "默认"} and not app_hits:
        out.pop("project_id", None)
        if len(projects) == 1:
            out["project_id"] = str(projects[0]["id"])
            notes.append("默认占位值已替换为唯一可访问项目")
    raw_channel = str(out.get("env_surface") or "")
    if raw_channel and out.get("app_id") and not pooled:
        devices = [d for d in _visible_devices(user_id) if raw_channel in {str(d.get("sn") or ""), str(d.get("physical_sn") or "")}]
        if len(devices) == 1 and str(out.get("sn") or raw_channel) in {raw_channel, str(devices[0].get("sn"))}:
            out["sn"] = str(devices[0]["sn"])
            out.pop("env_surface", None)
            notes.append("设备 SN 已从渠道参数移到设备参数")
    resolvers = spec.get("param_resolvers") if isinstance(spec.get("param_resolvers"), dict) else {}
    for key in ("project_id", "app_id", "env_surface", "env_profile"):
        resolver = resolvers.get(key)
        if not resolver:
            continue
        if key == "env_surface" and not out.get("app_id") and out.get("project_id"):
            from mino_nexus.resources.project_store import list_apps

            apps = list_apps(str(out["project_id"]))
            if len(apps) == 1:
                out["app_id"] = str(apps[0]["id"])
            elif "app_id" in ((spec.get("params_schema") or {}).get("properties") or {}):
                options = [str(a.get("name") or a["id"]) for a in apps]
                return {**out, "_clarification_field": "app_id"}, "这个项目有多个应用，请明确本次应用：" + "、".join(options), options, notes
        raw = out.get(key)
        if raw in (None, ""):
            continue
        if isinstance(raw, list):
            continue
        ident, label, options, ambiguous = _resolve_one(str(resolver), str(raw), user_id=user_id, scope=out)
        if not ident:
            title = spec.get("title") or spec.get("id")
            if ambiguous:
                return {**out, "_clarification_field": key}, f"{title}：这个名称「{raw}」匹配多个目标，请选择：{'、'.join(options)}", options, notes
            hint = f"，可选：{'、'.join(options)}" if options else ""
            label = {"project_id": "项目", "app_id": "应用", "env_surface": "应用渠道"}.get(key, "目标")
            return {**out, "_clarification_field": key}, f"没有找到{label}「{raw}」{hint}", options, notes
        if ident != str(raw):
            notes.append(f"{key} 用的是 {label}")
        out[key] = ident
    if out.get("app_id") and "env_surface" in ((spec.get("params_schema") or {}).get("properties") or {}) and (spec.get("risk") == "write" or spec.get("id") == "device.list"):
        from mino_nexus.resources import project_store as ps

        app = ps.require_app(str(out["app_id"]))
        pid = str(app.get("project_id") or "")
        if out.get("project_id") and str(out["project_id"]) != pid:
            return out, "所选应用不属于本次项目，请重新选择。", [], notes
        from mino_nexus.assistant.assistant_targets import channel_candidates
        selection = channel_candidates(out, user_id)
        channels = [{"id": row["id"], "label": row["label"]} for row in selection["items"]]
        out["env_profile"] = selection["env_profile"]
        if out.get("env_surface"):
            blocked = next((row for row in selection["unavailable"] if row["id"] == out["env_surface"]), None)
            if blocked:
                return out, f"{blocked['label']}暂不可执行：{blocked['reason']}。", [], notes
        if not out.get("env_surface"):
            options = [f"{c.get('alias') or c.get('label') or c['id']}（{c['id']}）" for c in channels]
            if len(channels) == 1:
                out["env_surface"] = channels[0]["id"]
            elif channels:
                return {**out, "_clarification_field": "env_surface"}, "本次使用哪个应用渠道？" + "、".join(options), options, notes
            else:
                reasons = "\n".join(dict.fromkeys(f"- {row['label']}：{row['reason']}" for row in selection["unavailable"]))
                return out, "当前没有可立即执行的应用渠道。\n" + reasons, [], notes
    raw = out.get("sn")
    resolver = resolvers.get("sn")
    if resolver and raw not in (None, ""):
        if str(raw).strip().lower() in _GENERIC_DEVICE:
            out.pop("sn", None)
        else:
            ident, label, options, ambiguous = _resolve_one(str(resolver), str(raw), user_id=user_id, scope=out)
            if not ident:
                msg = ("设备名称有歧义，请选择：" if ambiguous else "没有找到与本次渠道兼容的设备：") + "、".join(options)
                return {**out, "_clarification_field": "sn"}, msg, options, notes
            if ident != str(raw):
                notes.append(f"sn 用的是 {label}")
            out["sn"] = ident
    return out, "", [], notes


async def _asgi_request_async(method: str, url: str, rest: dict[str, Any], headers: dict[str, str],
                              timeout: float = 60) -> "httpx.Response":
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://nexus", timeout=timeout) as client:
        if method == "GET":
            return await client.request(method, url, params=rest, headers=headers)
        return await client.request(method, url, json=rest, headers=headers)


def _asgi_request(method: str, url: str, rest: dict[str, Any], headers: dict[str, str], timeout: float = 60) -> "httpx.Response":
    """In-process transport always uses Nexus's event loop, including for Scout sockets."""
    from mino_nexus.core.async_util import run_sync

    return run_sync(_asgi_request_async(method, url, rest, headers, timeout), timeout=timeout)


def run_tool(spec: dict[str, Any], args: dict[str, Any], *, user_id: str, profile: dict[str, Any] | None = None, surface: str = "im", target: dict[str, Any] | None = None) -> ToolOutcome:
    from mino_nexus.platform.identity import execution_user

    if str(spec.get('id') or '').startswith('scout.update') and surface != 'mcp':
        return ToolOutcome(ok=False, status=403, summary='Scout maintenance uses the authenticated MCP surface only.',
                           tool_id=str(spec.get('id') or ''))

    if str(spec.get("id") or "").startswith(("nexus.update", "workbench.update")):
        return ToolOutcome(ok=False, status=410, summary="升级与回退功能已取消", tool_id=str(spec.get("id") or ""))

    if spec.get('id') in {'cli.query', 'cli.execute', 'cli.capabilities', 'figma.read', 'quality.document.figma', 'plugin.install', 'case.sheet.writeback', 'case.sheet.reconcile'}:
        from mino_nexus.contract.native_integrations import retired
        return ToolOutcome(ok=False, status=410, summary='Use the official native Agent skill; Mino keeps delivery contracts only.',
                           tool_id=str(spec['id']), data=retired())

    if (spec.get("id") == "agent.workflow.execution" and isinstance(args, dict)
            and isinstance(args.get("execution"), dict) and args["execution"].get("action") == "query"):
        # Queries always return a fresh snapshot, including on paused boards;
        # they must not consume or replay a mutation receipt.
        spec = {**spec, "risk": "read"}
    if isinstance(args, dict) and "agent_task_id" in args:
        # The binding is a Nexus-side context flag. Never forward it to Scout or
        # to tool routes that declare extra="forbid".
        args = {key: value for key, value in args.items() if key != "agent_task_id"}
    with execution_user(user_id):
        from mino_nexus.assistant.agent_task_runtime import tracked_tool
        return tracked_tool(lambda: _run_tool_owned(spec, args, user_id=user_id, profile=profile, surface=surface, target=target),
                            spec, args, owner=user_id)


def _begin_tool(exchange):
    try:
        return next(exchange)
    except StopIteration as completed:
        return completed.value


def _finish_tool(exchange, response=None, *, error=None):
    try:
        if error is not None:
            exchange.throw(error)
        else:
            exchange.send(response)
    except StopIteration as completed:
        return completed.value
    raise RuntimeError("tool_exchange_multiple_requests")


def _run_tool_owned(spec: dict[str, Any], args: dict[str, Any], *, user_id: str, profile: dict[str, Any] | None = None,
                    surface: str = "im", target: dict[str, Any] | None = None) -> ToolOutcome:
    exchange = _tool_exchange(spec, args, user_id=user_id, profile=profile, surface=surface, target=target)
    prepared = _begin_tool(exchange)
    if isinstance(prepared, ToolOutcome):
        # A previous uncertain mutation is deliberately surfaced as 503, never
        # certify it as unstarted simply because this invocation did not send.
        if not prepared.ok and prepared.status < 500:
            prepared.operation_started = False
        return prepared
    try:
        response = _asgi_request(*prepared[:4], timeout=prepared[4])
    except Exception as exc:
        return _finish_tool(exchange, error=exc)
    return _finish_tool(exchange, response)


async def run_wait_tool(spec, args, *, user_id):
    """Suspend only the read transport; reuse the ordinary tool preparation and result."""
    import asyncio
    from mino_nexus.assistant.agent_task_runtime import tracked_tool_async
    from mino_nexus.platform.identity import execution_user

    routes = {"task.wait": "GET /case-runner/tasks/{task_id}/wait",
              "debug.case.wait": "POST /case-runner/debug/{session_id}/wait"}
    tool_id = spec.get("id")
    if tool_id not in routes or spec.get("risk") != "read" or spec.get("route") != routes[tool_id]:
        raise ValueError("async_wait_tool_invalid")
    ident = args.get("task_id" if tool_id == "task.wait" else "session_id")
    if ident is not None and (not isinstance(ident, str) or ident in {".", ".."} or re.search(r"[\\/?#%\x00-\x1f\x7f]", ident)):
        return ToolOutcome(ok=False, status=422, summary="wait_identifier_invalid", tool_id=tool_id, args=args)

    async def invoke():
        exchange = _tool_exchange(spec, args, user_id=user_id, surface="mcp")
        prepared = await asyncio.to_thread(_begin_tool, exchange)
        if isinstance(prepared, ToolOutcome):
            return prepared
        try:
            async with asyncio.timeout(prepared[4]):
                response = await _asgi_request_async(*prepared[:4], timeout=prepared[4])
        except Exception as exc:
            return await asyncio.to_thread(_finish_tool, exchange, error=exc)
        return await asyncio.to_thread(_finish_tool, exchange, response)

    with execution_user(user_id):
        return await tracked_tool_async(invoke, spec, args, owner=user_id)


def _tool_exchange(spec: dict[str, Any], args: dict[str, Any], *, user_id: str, profile: dict[str, Any] | None = None,
                   surface: str = "im", target: dict[str, Any] | None = None):
    from mino_nexus.assistant import assistant_receipts as receipts
    from mino_nexus.assistant.assistant_targets import channel_candidates, compatible_devices, device_brief
    from mino_nexus.resources.project_store import require_app
    from mino_nexus.assistant.assistant_conversation import require_generation
    from mino_nexus.assistant.store import ensure_assistant_token
    from mino_nexus.platform.llm.dispatch_log import ctx
    context = ctx()
    if context.get("assistant_origin") and context.get("assistant_generation"):
        from mino_nexus.assistant.assistant_conversation import require_generation
        require_generation(context["assistant_origin"], context["assistant_generation"])
    group = context.get("assistant_group_policy")
    if isinstance(group, dict):
        if not group.get("enabled") or (spec.get("risk") == "write" and not group.get("allow_execute")):
            return ToolOutcome(ok=False, summary="当前群没有执行权限，请在 Workbench 的群策略中设置或转到私聊。", tool_id=str(spec.get("id") or ""))

    route = str(spec.get("route") or "")
    method, _, path = route.partition(" ")
    method = method.upper()
    if (method == "DELETE" or "/delete" in path.lower()) and surface != "mcp":
        return ToolOutcome(ok=False, summary="删除只允许经 MCP 调用。", tool_id=str(spec.get("id") or ""), status=403)
    assert_no_delete(spec)
    props = (spec.get("params_schema") or {}).get("properties") or {}
    args = dict(args or {})
    if str(spec.get("id") or "").startswith("agent.task.") and set(args) - set(props):
        return ToolOutcome(ok=False, status=422, summary="Agent task arguments contain unsupported fields",
                           tool_id=str(spec["id"]), args=args,
                           data={"reason_code": "agent_tool_arguments_invalid", "unknown_fields": sorted(set(args) - set(props))})
    if spec.get("id") == "resource.account.import" and args.get("preview") is True:
        path = "/project/{project_id}/accounts/import/preview"
    if spec.get("id") == "plugin.install" and surface != "mcp":
        return ToolOutcome(ok=False, summary="插件安装/更新仅支持 MCP 入口；请在 Workbench 下载中心操作。", tool_id=str(spec.get("id") or ""))
    if spec.get("id") == "im.send" and surface == "mcp" and not args.get("client_request_id"):
        # Carry the same MCP request namespace into the delivery ledger.
        scope = str(context.get("assistant_mutation_scope") or "")
        if scope:
            args["client_request_id"] = scope[:160]
    if spec.get("id") == "plugin.install" and surface == "mcp" and not args.get("operation_id"):
        # 安装任务在 Scout 侧也按 operation_id 幂等；用稳定 scope 派生，避免超时重试重复安装。
        import hashlib
        scope = str(context.get("assistant_mutation_scope") or "")
        if scope:
            args["operation_id"] = hashlib.sha256(scope.encode()).hexdigest()[:32]
    if spec.get("id") == "fabric.run" and not str(args.get("client_request_id") or "").strip():
        import hashlib
        import uuid
        scope = str(context.get("assistant_mutation_scope") or "")
        args["client_request_id"] = (
            "mcp-" + hashlib.sha256(scope.encode()).hexdigest()[:32]
            if scope
            else f"mcp-{uuid.uuid4().hex}"
        )
    if spec.get("id") in {"fabric.run.status", "fabric.run.cancel"} and args.get("run_id") is not None:
        rid = str(args.get("run_id") or "")
        if rid in {".", ".."} or re.search(r"[\\/?#%\x00-\x1f\x7f]", rid):
            return ToolOutcome(ok=False, status=422, summary="run_id 格式无效", tool_id=str(spec.get("id") or ""), args=args)
    if spec.get("id") in {"scout.list", "scout.update", "scout.update_status", "scout.update_cancel", "scout.update_reconcile_unstarted", "scout.update_diagnostics"}:
        if set(args) - set(props):
            return ToolOutcome(ok=False, status=400, summary="Scout 工具含不支持的参数；更新须指定固定 release_tag/build_id，仅使用节点配置的发布源，不接受任意下载地址。", tool_id=str(spec["id"]))
        node_id = args.get("node_id")
        if node_id is not None and (not isinstance(node_id, str) or not re.fullmatch(r"[a-z0-9]+", node_id)):
            return ToolOutcome(ok=False, status=400, summary="请使用 scout_list 返回的准确 node_id，不是设备 SN 或路径。", tool_id=str(spec["id"]))
    if target:
        try:
            canonical_target, target_problem, _, _ = resolve_args(spec, target, user_id=user_id)
            if not target_problem:
                target = canonical_target
        except (KeyError, ValueError):
            pass  # Normal argument resolution returns the concrete target failure.
    for key in ("project_id", "app_id", "env_surface", "env_profile", "module", "modules", "ordinal", "topic_id"):
        if key in props and target and target.get(key):
            args[key] = target[key]
    try:
        args, ask, options, notes = resolve_args(spec, args, user_id=user_id)
    except (ValueError, KeyError) as exc:
        return ToolOutcome(ok=False, summary=str(exc) if isinstance(exc, ValueError) else "目标不存在或已经变化，请重新选择。", tool_id=str(spec.get("id") or ""), args=args)
    # CLI 属于本人节点的外部服务，不引入不相关的 Mino 项目选择；群启用/写权限已在上方检查。
    if isinstance(group, dict) and spec.get('id') not in {'cli.query', 'cli.execute'}:
        pid = args.get("project_id")
        if args.get("app_id"):
            from mino_nexus.resources.project_store import require_app
            pid = require_app(args["app_id"]).get("project_id")
        if not pid or pid not in group.get("project_ids", []):
            return ToolOutcome(ok=False, summary="当前群没有这个项目的访问授权，请转到私聊处理。", tool_id=str(spec.get("id") or ""))
    preflight_data: dict[str, Any] = {}
    if spec.get("id") == "case.run" and args.get("app_id") and not args.get("script_targets") and args.get("_clarification_field") not in ("project_id", "app_id"):
        from mino_nexus.assistant.assistant_scope import resolve
        args, scope_problem, scope_candidates = resolve(args)
        if scope_problem:
            return ToolOutcome(ok=False, summary=scope_problem, ask=scope_problem if scope_candidates else "",
                tool_id="case.run", args=args, field="module" if scope_candidates else "", candidates=scope_candidates)
        from mino_nexus.casework.case_preflight import preflight, rejection_message
        from mino_nexus.resources.project_store import require_app

        preflight_data = preflight(require_app(str(args["app_id"])), args["case_ids"], recompile_stale=True)
        if not preflight_data["runnable"]:
            return ToolOutcome(ok=False, status=409 if preflight_data.get("compilation_jobs") else 400,
                summary=rejection_message(preflight_data),
                tool_id="case.run", args=args, data={"preflight": preflight_data})
    question_field = str(args.pop("_clarification_field", ""))
    if ask:
        if question_field == "env_surface" and spec.get("id") == "case.run" and not args.get("pool_tags"):
            from mino_nexus.assistant.assistant_targets import channel_candidates, compatible_devices, device_brief

            choices = []
            devices = _visible_devices(user_id)
            for channel in channel_candidates(args, user_id)["items"]:
                scoped = {**args, "env_surface": channel["id"]}
                selected_sn = ""
                if args.get("sn") and str(args["sn"]).lower() not in _GENERIC_DEVICE:
                    selected_sn, _, _, _ = _resolve_one("device.by_alias", str(args["sn"]), user_id=user_id, scope=scoped)
                    if not selected_sn:
                        continue
                for device in compatible_devices(scoped, devices):
                    if not device.get("executable") or (selected_sn and str(device.get("sn")) != selected_sn):
                        continue
                    value = {"env_surface": channel["id"], "env_profile": str(args.get("env_profile") or ""), "sn": str(device["sn"])}
                    choices.append({"label": channel["label"] + " · " + device_brief(device)["display_label"],
                                    "value": json.dumps(value, ensure_ascii=False, sort_keys=True)})
            message = "请选择本次应用渠道和设备，回复一个序号即可。" if choices else "当前没有与本次要求匹配的应用渠道和可执行设备。"
            return ToolOutcome(ok=False, ask=message if choices else "", summary=message, tool_id="case.run", args=args,
                field="execution_target" if choices else "", candidates=choices,
                data={"preflight": preflight_data} if preflight_data else None)
        candidates = []
        resolver = (spec.get("param_resolvers") or {}).get(question_field)
        for label in options:
            value = label
            if resolver:
                candidate_id = re.search(r"[（(]([^（）()]+)[）)]$", label)
                value, _, _, _ = _resolve_one(resolver, candidate_id.group(1) if candidate_id else label, user_id=user_id, scope=args)
            if value:
                candidates.append({"label": label, "value": value})
        return ToolOutcome(ok=False, ask=ask if question_field else "", options=options,
            tool_id=str(spec.get("id") or ""), summary=ask, args=args, field=question_field, candidates=candidates,
            data={"preflight": preflight_data} if preflight_data else None)
    for key in ("project_id", "app_id", "env_surface", "env_profile"):
        if key in props and target and target.get(key) and args.get(key) != target[key]:
            msg = "工具选择的项目、应用或渠道与本次用户明确指定的目标不一致，请按本次目标重新选择。"
            return ToolOutcome(ok=False, ask=msg, summary=msg, tool_id=str(spec.get("id") or ""))
    if ("sn" in props and spec.get("risk") == "write"
            and not (spec.get("id") == "case.run" and args.get("pool_tags"))):
        from mino_nexus.assistant.assistant_targets import compatible_devices, device_brief

        device_args = dict(args)
        devices = compatible_devices(device_args, _visible_devices(user_id))
        if args.get("sn"):
            device = next((row for row in devices if str(row.get("sn") or "") == str(args["sn"])), None)
            if device is None or not device.get("executable"):
                msg = str((device or {}).get("blocked_reason") or "这台设备不可执行本次应用渠道，或你没有访问权限，请选择兼容且就绪的设备。")
                return ToolOutcome(ok=False, summary=msg, tool_id=str(spec.get("id") or ""))
        else:
            available = [d for d in devices if d.get("executable") and d.get("sn")]
            names = [device_brief(d)["display_label"] for d in available]
            if not names:
                reasons = list(dict.fromkeys(str(d.get("blocked_reason") or "设备未就绪") for d in devices))
                msg = "当前应用渠道没有可执行设备。" + ("；".join(reasons) if reasons else "请连接同系统、兼容且属于当前账号的设备。")
                return ToolOutcome(ok=False, summary=msg, tool_id=str(spec.get("id") or ""))
            if len(available) == 1:
                args["sn"] = str(available[0]["sn"])
            else:
                msg = f"本次用哪台设备？当前应用渠道兼容且可执行的设备：{'、'.join(names)}。"
                return ToolOutcome(ok=False, ask=msg, options=names, tool_id=str(spec.get("id") or ""), summary=msg,
                    args=args, field="sn", candidates=[{"value": str(device["sn"]), "label": device_brief(device)["display_label"]}
                    for device in available], data={"preflight": preflight_data} if preflight_data else None)
    names = _PARAM.findall(path)
    required = list((spec.get("params_schema") or {}).get("required") or [])
    missing = [name for name in dict.fromkeys(names + required) if args.get(name) in (None, "", [])]
    from mino_nexus.contract.agent_question_policy import INTERNAL_FIELDS
    if missing and any(key in INTERNAL_FIELDS for key in missing):
        msg = "工具调用缺少内部参数（" + "、".join(missing) + "）。Agent 应查询工具 schema、已有任务和节点配置后修正；无需用户填写。"
        return ToolOutcome(ok=False, summary=msg, status=422, tool_id=str(spec.get("id") or ""), args=args,
            data={"reason_code": "agent_tool_arguments_required", "missing": missing, "required_action": "inspect_schema_and_repair"})
    if missing:
        labels = {"app_id": "应用", "project_id": "项目", "sn": "设备", "env_surface": "应用渠道"}
        msg = "请补充本次的" + "、".join(labels.get(key, key) for key in missing) + "。"
        return ToolOutcome(ok=False, ask=msg, summary=msg, tool_id=str(spec.get("id") or ""), args=args, field=missing[0])
    url = path
    for name in names:
        url = url.replace("{" + name + "}", str(args.get(name)))
    rest = {k: v for k, v in args.items() if k not in names and k not in ("project_id", "module", "modules", "ordinal", "scope", "scope_revision", "all_cases", "intent") and v not in (None, "")}
    if str(spec.get("id") or "").startswith(("agent.workflow.", "agent.task.")):
        # These schemas own project/scope fields; legacy case selection must not remove them.
        rest = {key: value for key, value in args.items() if key in props and key not in names and value not in (None, "")}
    if spec.get('id') in {'cli.query', 'cli.execute'}:
        rest = {key: value for key, value in rest.items() if key in props}
    if spec.get('id') == 'case.api':
        # 这个工具把 project_id 放在 body 里，而不是路径参数。
        rest = {key: value for key, value in args.items() if key in props and value not in (None, '')}
    if str(spec.get("id") or "").startswith("fabric."):
        rest = {key: value for key, value in args.items() if key in props and key not in names and value not in (None, "")}
    if spec.get("id") == "task.resource_recovery_commit":
        rest = {key: rest[key] for key in ("request_id", "expected_digest", "reason", "proofs") if key in rest}
    if spec.get("id") == "case.list":
        rest["limit"] = min(200, max(1, int(args.get("limit") or 50)))
        if args.get("module"):
            rest["module"] = args["module"]
    if spec.get("id") == "device.list":
        rest.setdefault("only_online", False)
        rest["compatible_only"] = bool(args.get("app_id"))
    if spec.get("id") == "resource.env.set":
        env = args.get("env")
        if not isinstance(env, dict):
            return ToolOutcome(ok=False, status=422, summary="env 必须是对象", tool_id=str(spec.get("id") or ""), args=args)
        rest = dict(env)
    if spec.get("id") == "resource.account.import":
        rest.pop("preview", None)
    token = ensure_assistant_token(user_id)
    started = time.time()
    headers = {"Authorization": f"Bearer {token}", "X-Mino-Client": "assistant"}
    receipt_key, receipt_token, request_digest = "", "", ""
    if spec.get("risk") == "write":
        import hashlib
        from mino_nexus.platform.llm.dispatch_log import ctx
        from mino_nexus.assistant import assistant_receipts as receipts
        scope = str(ctx().get("assistant_mutation_scope") or "")
        if not scope:
            return ToolOutcome(ok=False, summary="写操作缺少稳定请求标识，已拒绝执行", tool_id=str(spec.get("id") or ""))
        identity = {"owner": user_id, "scope": scope, "tool": spec.get("id")}
        invocation_digest = hashlib.sha256(json.dumps({**identity, "args": args}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if context.get("assistant_mcp_bound_write"):
            request_digest = invocation_digest
            digest = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        else:
            digest = invocation_digest  # Preserve receipts created by legacy/stateless clients.
        receipt_key = "tool:" + digest
        receipt_token = receipts.acquire(receipt_key, kind="tool", lease_seconds=3600, request_digest=request_digest)
        if not receipt_token:
            previous = receipts.get(receipt_key) or {}
            if request_digest and previous and previous.get("request_digest") != request_digest:
                return ToolOutcome(ok=False, status=409, summary="这个 MCP 请求标识已绑定另一组参数，未执行",
                    tool_id=str(spec.get("id") or ""), args=args,
                    data={"reason_code": "mcp_request_identity_conflict", "operation_started": False})
            if previous.get("state") == "done":
                saved = previous.get('data') or {}
                summary = '已处理该写操作，返回原任务标识'
                if spec.get('id') == 'cli.execute':
                    if saved.get('dry_run'):
                        summary = '参数已经预览，尚未提交'
                    elif saved.get('id'):
                        summary = '已处理该写操作，原业务标识：' + str(saved['id'])
                elif spec.get('id') == 'im.send':
                    summary = '已处理该发送请求，原投递标识：' + str(saved.get('id') or saved.get('delivery_id') or '')
                elif spec.get('id') == 'plugin.install':
                    summary = '已提交插件任务，原任务标识：' + str(saved.get('task_id') or '')
                return ToolOutcome(ok=True, summary=summary, data=saved, tool_id=str(spec.get("id") or ""))
            return ToolOutcome(ok=False, status=503, summary="该操作正在处理或结果未知，请先查询任务状态；不会重复创建", tool_id=str(spec.get("id") or ""), args=args)
        if context.get("assistant_origin") and context.get("assistant_generation"):
            from mino_nexus.assistant.assistant_conversation import require_generation
            require_generation(context["assistant_origin"], context["assistant_generation"])
            from mino_nexus.assistant.store import require_im_binding
            origin = context["assistant_origin"]
            if origin.get("channel"):
                require_im_binding(user_id, origin["channel"], origin["node_id"], origin)
        receipts.mark_side_effect(str(ctx().get("assistant_inbound_key") or ""), str(ctx().get("assistant_inbound_token") or ""))
        receipts.mark_side_effect(receipt_key, receipt_token)
    try:
        response = yield (method, url, rest, headers, float(spec.get("timeout_sec") or 60))
    except Exception as exc:
        if receipt_key:
            receipts.finish(receipt_key, receipt_token, "uncertain", request_digest=request_digest)
        return ToolOutcome(ok=False, status=503, summary="操作结果暂时无法确认，请先查询任务状态。", tool_id=str(spec.get("id") or ""), args=args)
    elapsed = int((time.time() - started) * 1000)
    try:
        payload = response.json()
    except Exception:
        payload = {"detail": response.text[:500]}
    if response.status_code == 429:
        from mino_nexus.contract.retry import retry_hint, retry_seconds
        delay = retry_seconds(response.headers.get('Retry-After'), retry_hint(payload))
        if isinstance(payload, dict):
            detail = payload.get('detail')
            detail = detail if isinstance(detail, dict) else {'message': str(detail or '')}
            payload = {**payload, 'detail': {**detail, 'retry_after': delay, 'status': 429}}
    picked = _pick(payload, [str(x) for x in (spec.get("result_pick") or [])])
    ok = 200 <= response.status_code < 300 and not (isinstance(payload, dict) and (payload.get("ok") is False or payload.get("code", 200) != 200))
    if ok and spec.get("id") == "case.run" and isinstance(payload.get("data"), dict):
        run = payload["data"]
        picked = {key: run[key] for key in ("task_id", "run_id", "requested_total", "total", "skipped_cases") if key in run}
        preflight_data = {"runnable": [str(case.get("case_id") or "") for case in run.get("cases") or []],
                          "blocked": run.get("skipped_cases") or [], "requested_total": run.get("requested_total", run.get("total", 0))}
        picked["preflight"] = preflight_data
    if ok and spec.get("id") == "device.list" and isinstance(picked, dict):
        from mino_nexus.assistant.assistant_targets import device_result

        rows = picked.get("items") or []
        if not args.get("app_id") and args.get("only_online", True):
            rows = [row for row in rows if row.get("status") == "online"]
        picked = device_result(rows, targeted=bool(args.get("app_id")))
    summary = ""
    if isinstance(payload, dict):
        summary = str(payload.get("msg") or payload.get("message") or "")
        data = payload.get("data")
        if isinstance(data, dict) and data.get("task_id"):
            summary = summary or f"任务 {data.get('task_id')}"
    if notes:
        summary = (summary + "；" if summary else "") + "；".join(notes)
    if not ok and not summary:
        detail = payload.get("detail") if isinstance(payload, dict) else ""
        if isinstance(detail, dict):
            summary = str(detail.get("message") or detail.get("user_message") or "当前操作无法完成")
            if isinstance(picked, dict):
                picked = {**picked, "user_message": summary, "blocking_code": "business_rejected"}
        elif isinstance(detail, list):
            summary = "请求参数不完整或格式不正确，请检查本次应用、范围和设备。"
        else:
            summary = str(detail or "服务没有返回可确认的结果")
    text = json.dumps(picked, ensure_ascii=False, default=str)
    if surface != "mcp" and len(text) > 4000 and spec.get("id") != "case.run":
        picked = {"preview": text[:4000]}
    if receipt_key:
        receipt_data = picked if isinstance(picked, dict) else {}
        if not any(k in receipt_data for k in ("task_id", "run_id", "id")) and isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            receipt_data = payload["data"]
        identifiers = {k: receipt_data[k] for k in ("task_id", "run_id", "id", "status") if isinstance(receipt_data.get(k), (str, int))}
        if spec.get('id') == 'case.source.save' and ok:
            identifiers.update({key: receipt_data[key] for key in ('source_id', 'project_id', 'requirement_id')
                                if isinstance(receipt_data.get(key), str)})
            if type(receipt_data.get('generation')) is int:
                identifiers['generation'] = receipt_data['generation']
        if spec.get('id') in {'quality.document.save', 'quality.document.figma'} and ok:
            identifiers.update({key: receipt_data[key] for key in ('document_id', 'revision', 'content_hash', 'completeness')
                                if type(receipt_data.get(key)) in (str, int)})
        if spec.get('id') == 'cli.execute' and ok:
            identifiers['dry_run'] = bool(receipt_data.get('dry_run'))
            identifiers.update({key: receipt_data[key] for key in ('file_token', 'file_url', 'name', 'mime_type', 'size', 'attachment_count')
                                if isinstance(receipt_data.get(key), (str, int))})
        if spec.get("id", "").startswith(("workbench.update", "nexus.update")):
            identifiers.update({k: receipt_data[k] for k in (
                "installation_id", "operation_id", "build_id", "state", "observation", "helper_started", "recovery"
            ) if isinstance(receipt_data.get(k), (str, bool))})
        if spec.get("id") == "scout.update":
            identifiers.update({k: receipt_data[k] for k in (
                "node_id", "operation_id", "state", "command", "previous_version", "running_version_verified", "next_tool"
            ) if isinstance(receipt_data.get(k), (str, bool))})
        if isinstance(picked, str) and re.fullmatch(r"[\w.:-]{1,160}", picked):
            identifiers = {"task_id": picked}
        receipts.finish(receipt_key, receipt_token, "done" if ok else "rejected" if response.status_code < 500 else "uncertain",
                        identifiers, request_digest=request_digest)
    rejected = not ok and isinstance(payload, dict) and isinstance(payload.get("detail"), dict) and (
        payload["detail"].get("operation_started") is False)
    return ToolOutcome(
        operation_started=False if rejected else None,
        ok=ok,
        status=response.status_code,
        data=picked,
        summary=summary or ("完成" if ok else "失败"),
        elapsed_ms=elapsed,
        tool_id=str(spec.get("id") or ""),
        args=args,
    )


# ---------------- 转给 Scout 的统一入口 ----------------
# 这一节只管「把一次 capability 调用交给节点执行」。它不替代工具表：
# 工具表里那些 Nexus 自己的业务能力（case./task./project./session./resource./
# logic./scout./app./repo.）仍然照原样走 run_tool。
#
# 为什么单独一处：这些调用 Nexus 不解释参数、不做能力白名单——Scout 不认识
# 就自己回 FAIL，Nexus 原样透出。以前散在 node_plugin_call / rRuntime /
# 各个调用方里，每个地方各自维护一份允许列表，加一条 Scout 能力要改三处。

_FORWARD_PATH_CALL = "/forward/call"
_FORWARD_PATH_RESOLVE = "/forward/resolve"
_FORWARD_PATHS = frozenset({_FORWARD_PATH_CALL, _FORWARD_PATH_RESOLVE})


def forward_call(
    *,
    capability_id: str,
    params: dict[str, Any] | None = None,
    sn: str = "",
    node_id: str = "",
    platform: str = "",
    timeout_sec: float = 60.0,
    executor_order: list[str] | None = None,
    selected_impl: dict[str, Any] | None = None,
    user_id: str = "",
) -> ToolOutcome:
    """把一次 capability 调用交给节点执行，取回 Scout 的原始结果。

    不校验 `capability_id`：Scout 不认识就自己回 FAIL，这里原样透出它的 error。
    """
    from mino_nexus.resources import node_forward

    cap = str(capability_id or "").strip()
    if not cap:
        return ToolOutcome(ok=False, status=400, summary="capability_id 不能为空", tool_id="")
    started = time.time()
    body = {
        "capability_id": cap,
        "params": dict(params or {}),
        "sn": str(sn or ""),
        "node_id": str(node_id or ""),
        "platform": str(platform or ""),
        "timeout_sec": float(timeout_sec),
        "executor_order": list(executor_order or []),
        "selected_impl": dict(selected_impl or {}),
    }
    try:
        # 直接走转发核心，不再进程内互调 `/forward/call`：
        # Nest 一个 ASGI 请求会在新的事件循环里等 Scout 回执，而回执只唤醒主循环，
        # 于是每次都要空等到 timeout 才拿到（实测 5ms 的结果等 50s~150s）。
        data = node_forward.forward_sync(
            capability_id=cap,
            params=dict(params or {}),
            sn=str(sn or ""),
            node_id=str(node_id or ""),
            platform=str(platform or ""),
            timeout_sec=float(timeout_sec),
            executor_order=list(executor_order or []),
            selected_impl=dict(selected_impl or {}),
            user_id=user_id,
        )
    except node_forward.ForwardError as exc:
        detail = {"code": exc.code, "message": exc.message, **exc.detail}
        return ToolOutcome(ok=False, status=exc.status, summary=exc.message,
                           data=detail, elapsed_ms=int((time.time() - started) * 1000),
                           tool_id=cap, args=body)
    elapsed = int((time.time() - started) * 1000)
    merged = dict(data if isinstance(data, dict) else {"data": data})
    merged.setdefault("capability_id", cap)
    return ToolOutcome(ok=True, status=200, data=merged,
                       summary=str(merged.get("summary") or ""), elapsed_ms=elapsed,
                       tool_id=cap, args=body)


def forward_resolve(*, sn: str = "", node_id: str = "", user_id: str = "") -> ToolOutcome:
    """只查目标落在哪个节点、是否在线，不执行。"""
    from mino_nexus.resources import node_forward

    started = time.time()
    try:
        data = node_forward.resolve_sync(sn=str(sn or ""), node_id=str(node_id or ""), user_id=user_id)
    except node_forward.ForwardError as exc:
        return ToolOutcome(ok=False, status=exc.status, summary=exc.message,
                           data={"code": exc.code, "message": exc.message},
                           elapsed_ms=int((time.time() - started) * 1000), tool_id="forward.resolve")
    return ToolOutcome(ok=True, status=200, data=data, summary="",
                       elapsed_ms=int((time.time() - started) * 1000), tool_id="forward.resolve")


def forward_tool_specs() -> list[dict[str, Any]]:
    """两个转发工具的 MCP 规格。与工具表合并后一起出现在 tools/list。"""
    return [
        {
            "name": "nexus_forward",
            "title": "Forward a capability call to Scout",
            "description": (
                "Forward one capability call unchanged to the Scout holding the target and return its result. "
                "Nexus has no capability allowlist: use a Scout protocol capability_id, such as "
                "hierarchy / screenshot / sample / tap_element / input_text / launch_app / "
                "plugin.gmail.fetch_otp / node.plugin_config / node.tools / node.log_tail / "
                "node.sleep / node.wake / script.run. "
                "IM messaging, history, and conversation attachments have been removed; do not call or retry them. "
                "Device actions require sn; node-only operations require node_id. "
                "Offline targets return 409 with device_offline / node_offline / target_unresolved. "
                "Scout rejection returns 502 with code=scout_rejected; read its message instead of treating it as a Nexus failure."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "capability_id": {"type": "string", "minLength": 1, "maxLength": 128},
                    "params": {"type": "object", "default": {}},
                    "sn": {"type": "string", "description": "Physical SN or application-level logical SN from device.list; required for device actions."},
                    "node_id": {"type": "string", "description": "Target node; resolve from sn if omitted."},
                    "platform": {"type": "string", "enum": ["android", "ios", "web", "mac", "win", "api", ""]},
                    "timeout_sec": {"type": "number", "minimum": 1, "maximum": 1800, "default": 60},
                    "executor_order": {"type": "array", "items": {"type": "string"},
                                       "description": "Device actions require exactly one executor; Scout selects by platform if omitted."},
                    "selected_impl": {"type": "object", "default": {}},
                },
                "required": ["capability_id"],
            },
            "annotations": {"title": "Forward capability", "readOnlyHint": False, "destructiveHint": False,
                            "idempotentHint": False, "openWorldHint": True},
        },
        {
            "name": "nexus_resolve",
            "title": "Resolve a target node",
            "description": (
                "Resolve without execution: provide sn or node_id to read the current node and online status. "
                "Use before forwarding to check target availability."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "sn": {"type": "string", "description": "Physical SN or application-level logical SN from device.list."},
                    "node_id": {"type": "string"},
                },
            },
            "annotations": {"title": "Resolve target", "readOnlyHint": True, "destructiveHint": False,
                            "idempotentHint": True, "openWorldHint": False},
        },
    ]


def call_forward_tool(name: str, args: dict[str, Any], *, user_id: str) -> ToolOutcome:
    """MCP tools/call 落到转发工具时的执行入口。"""
    if name == "nexus_resolve":
        return forward_resolve(sn=str(args.get("sn") or ""), node_id=str(args.get("node_id") or ""),
                               user_id=user_id)
    try:
        timeout = float(args.get("timeout_sec") or 60.0)
    except (TypeError, ValueError):
        timeout = 60.0
    return forward_call(
        capability_id=str(args.get("capability_id") or ""),
        params=args.get("params") if isinstance(args.get("params"), dict) else {},
        sn=str(args.get("sn") or ""),
        node_id=str(args.get("node_id") or ""),
        platform=str(args.get("platform") or ""),
        timeout_sec=max(1.0, min(timeout, 1800.0)),
        executor_order=args.get("executor_order") if isinstance(args.get("executor_order"), list) else [],
        selected_impl=args.get("selected_impl") if isinstance(args.get("selected_impl"), dict) else {},
        user_id=user_id,
    )
