"""把具名插件调用发到持有密钥的那台 Scout。这里不保存密钥。

**没有能力白名单。** 只要节点在线且归属正确，`capability_id` 与 `params` 原样下发；
Scout 不认识就自己回 FAIL，本模块原样抛出。唯一保留的是密钥字段的出口脱敏。
"""
from __future__ import annotations

import inspect
from typing import Any

from mino_nexus.core import protocol as P
from mino_nexus.core.wire_identity import assign_execute_identity
from mino_nexus.core.async_util import run_sync as _run_sync
from mino_nexus.resources.node_registry import get_registry

_HIDDEN = ("secret", "password", "webhook", "bot_token", "app_secret", "plugin_secret")


class PluginCallError(Exception):
    pass


class PluginCapabilityError(PluginCallError):
    pass


def node_for_plugin(kind: str, plugin_id: str, node_id: str = ""):
    from mino_nexus.platform.identity import require_user_id
    uid = require_user_id()
    reg = get_registry()
    from mino_nexus.resources.execution_dependencies import plugin_fact
    spec = {"kind": "plugin", "class": kind, "plugin_id": plugin_id}
    if node_id:
        spec["node_id"] = str(node_id).strip()
    result = plugin_fact(reg.nodes(), spec, uid)
    if result["status"] != "ready":
        messages = {
            "plugin_node_unavailable": "没有这个节点",
            "plugin_node_offline": "节点离线，无法调用插件",
            "plugin_node_ambiguous": "有多台节点配了这个插件，请指定 node_id",
            "plugin_manifest_unreported": "节点未上报插件配置，请等待上报或升级 Scout",
            "plugin_not_configured": "指定插件尚未配置完成",
        }
        raise PluginCallError(messages.get(result["reason_code"], "插件依赖不可用"))
    node = reg.get_node(result["node_id"])
    if (node is None or node.owner_user_id != uid or not node.alive or node.send is None
            or node.node_connection_generation != result["node_connection_generation"]
            or node.scout_process_generation != result["scout_process_generation"]):
        raise PluginCallError("节点连接已变化，请重试")
    return node


def _plugin_result(
    *,
    kind: str,
    plugin_id: str,
    capability_id: str,
    params: dict[str, Any],
    node_id: str = "",
    timeout: float = 60,
):
    if kind in {'cli', 'mcp'} and (plugin_id in {'feishu', 'lark', 'meego', 'meegle', 'figma'}
            or capability_id.rsplit('.', 1)[-1] in {'feishu', 'lark', 'meego', 'meegle', 'figma'}):
        raise PluginCallError('integration_agent_native: use official agent skill and deliver snapshots/receipts')
    node = node_for_plugin(kind, plugin_id, node_id)
    payload = P.Execute(
        run_id="",
        step_idx=-1,
        sn="",
        capability_id=capability_id,
        params=dict(params or {}),
        timeout_sec=float(timeout),
    )

    assign_execute_identity(payload)

    async def _once():
        result = node.send(P.MsgType.EXECUTE, payload, timeout=float(timeout) + 5)
        if inspect.isawaitable(result):
            result = await result
        return result

    result = _run_sync(_once(), timeout=float(timeout) + 6.0)
    if result is None:
        raise PluginCallError("节点未应答")
    status = getattr(getattr(result, "status", None), "value", None) or getattr(result, "status", "")
    summary = str(getattr(result, "summary", "") or "")
    error = str(getattr(result, "error", "") or "")
    if str(status).lower() not in ("pass", "passed", "ok", "success"):
        raise PluginCallError(error or summary or "插件调用失败")
    return result, node, summary


def call_plugin(
    *,
    kind: str,
    plugin_id: str,
    capability_id: str,
    params: dict[str, Any],
    node_id: str = "",
    timeout: float = 60,
) -> dict[str, Any]:
    if plugin_id in {'feishu', 'meego', 'figma'}:
        raise PluginCallError('integration_agent_native: use official agent skill and deliver snapshots/receipts')
    result, _node, _summary = _plugin_result(
        kind=kind, plugin_id=plugin_id, capability_id=capability_id, params=params,
        node_id=node_id, timeout=timeout,
    )
    return _safe(dict(getattr(result, "data", None) or {}))


def call_plugin_with_raw(
    *,
    kind: str,
    plugin_id: str,
    capability_id: str,
    params: dict[str, Any],
    node_id: str = "",
    timeout: float = 60,
) -> tuple[dict[str, Any], dict[str, Any], str, Any]:
    """返回公开 data、原始回执、摘要和节点；原始回执只给明确需要结构字段的调用方。"""
    result, node, summary = _plugin_result(
        kind=kind, plugin_id=plugin_id, capability_id=capability_id, params=params,
        node_id=node_id, timeout=timeout,
    )
    raw = dict(getattr(result, "raw_response", None) or {})
    return _safe(dict(getattr(result, "data", None) or {})), raw, summary, node


def _safe(data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in data.items():
        name = str(key)
        if any(flag in name for flag in _HIDDEN):
            continue
        out[name] = value
    return out
