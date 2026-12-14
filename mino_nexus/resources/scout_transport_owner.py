from __future__ import annotations

from typing import Any

from mino_nexus.contract.execution.device import is_physical_platform


def _text(value: Any) -> str:
    return str(value or "")


def node_owner(node: Any) -> str:
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        return _text(node.get("owner_user_id"))
    return _text(getattr(node, "owner_user_id", ""))


def record_platform(record: dict[str, Any]) -> str:
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    summary = record.get("summary") if isinstance(record.get("summary"), dict) else {}
    for value in (payload.get("platform"), summary.get("platform"), record.get("platform")):
        text = _text(value).strip().lower()
        if text:
            return text
    return ""


def is_physical_record(record: dict[str, Any], node: Any = None) -> bool:
    platform = record_platform(record)
    if platform and not is_physical_platform(platform):
        return False
    if (record.get("context") or {}).get("device_kind") == "virtual_slot":
        return False
    device = (getattr(node, "devices", {}) or {}).get(record.get("sn"))
    if device is not None:
        return is_physical_platform(getattr(device, "platform", ""), getattr(device, "device_kind", ""))
    sn = _text(record.get("sn")).strip()
    if not sn:
        return False
    from mino_nexus.resources.access_scope import is_physical_device
    try:
        return is_physical_device(sn)
    except Exception:
        return False


def wire_owner(record: dict[str, Any], node: Any) -> str:
    local = _text(record.get("owner_user_id"))
    remote = node_owner(node)
    if remote and remote != local and is_physical_record(record, node):
        return remote
    return local


def normalize_incoming(record: dict[str, Any], incoming: Any, node: Any) -> Any:
    if not isinstance(incoming, dict):
        return incoming
    local = _text(record.get("owner_user_id"))
    remote = node_owner(node)
    if (local and remote and local != remote and is_physical_record(record, node)
            and _text(incoming.get("owner_user_id")) == remote):
        return {**incoming, "owner_user_id": local}
    return incoming


def target_owner(sn: str, platform: str, owner: str, node: Any) -> str:
    record = {"owner_user_id": _text(owner), "sn": _text(sn), "platform": _text(platform)}
    return wire_owner(record, node)
