from __future__ import annotations

from fastapi import HTTPException
from mino_nexus.contract.execution.device import is_physical_platform
from mino_nexus.platform.identity import current_user_id


def node_owner_id(node_id: str) -> str:
    from mino_nexus.resources.node_registry import get_registry
    from mino_nexus.resources.node_store import get_node
    live = get_registry().get_node(node_id)
    if live is not None:
        return str(live.owner_user_id or "")
    return str((get_node(node_id) or {}).get("owner_user_id") or "")


def require_owned_node(node_id: str) -> str:
    uid = current_user_id()
    if not uid:
        raise HTTPException(status_code=401, detail="请先登录")
    if node_owner_id(node_id) != uid:
        raise HTTPException(status_code=404, detail="没有这个节点")
    return uid


def _device_facts(sn: str, node_id: str = "") -> tuple[str, str, str, str]:
    from mino_nexus.resources.node_registry import get_registry
    from mino_nexus.resources.device_store import get_device
    stored = get_device(sn) or {}
    reg = get_registry()
    live, _reason = getattr(reg, "resolve_inflight", reg.resolve)(sn)
    live_device = live.devices.get(sn) if live is not None else None
    nid = str(
        node_id
        or (live.node_id if live is not None else "")
        or stored.get("current_scout_id")
        or ""
    ).strip()
    platform = str(
        (getattr(live_device, "platform", "") if live_device is not None else "")
        or stored.get("platform")
        or stored.get("type")
        or ""
    ).strip().lower()
    device_kind = str(
        (getattr(live_device, "device_kind", "") if live_device is not None else "")
        or stored.get("device_kind")
        or ""
    ).strip().lower()
    return platform, nid, str(stored.get("owner_user_id") or ""), device_kind


def device_platform(sn: str, node_id: str = "") -> str:
    return _device_facts(sn, node_id)[0]


def is_physical_device(sn: str, node_id: str = "") -> bool:
    if not str(sn or "").strip():
        return False
    platform, _nid, _owner, device_kind = _device_facts(sn, node_id)
    if device_kind == "virtual_slot":
        return False
    return is_physical_platform(platform)


def device_owner_id(sn: str, node_id: str = "") -> str:
    platform, nid, recorded_owner, device_kind = _device_facts(sn, node_id)
    if device_kind != "virtual_slot" and is_physical_platform(platform):
        return ""
    owner = node_owner_id(nid) if nid else ""
    return owner if owner and (not recorded_owner or recorded_owner == owner) else ""


def require_owned_device(sn: str) -> str:
    uid = current_user_id()
    if not uid:
        raise HTTPException(status_code=401, detail="请先登录")
    if is_physical_device(sn):
        return uid
    if device_owner_id(sn) != uid:
        raise HTTPException(status_code=404, detail="没有这个设备")
    return uid
