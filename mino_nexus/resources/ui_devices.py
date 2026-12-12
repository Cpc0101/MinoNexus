"""把 NodeRegistry 缓存转成 UI 认的设备 / 节点行。连通性只来自 Scout 心跳。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from mino_nexus.platform import auth_store
from mino_nexus.resources.device_secrets import lock_password_public
from mino_nexus.resources.device_store import get_device, list_devices as stored_devices, public_device
from mino_nexus.resources.node_registry import NodeRegistry, NodeSession, get_registry
from mino_nexus.resources.node_store import list_nodes as stored_nodes
from mino_nexus.resources.node_store import list_studios as stored_studios
from mino_nexus.core.slots import web_lane_snapshot
from mino_nexus.contract.execution.device import is_physical_platform, is_web_slot
from mino_nexus.contract import runs as run_store

_ONLINE_CHANNEL = frozenset({"connected", "online", "available"})


def _type_of(platform: str) -> str:
    p = str(platform or "").lower()
    if p in ("android", "adb"):
        return "android"
    if p in ("ios", "wda"):
        return "ios"
    if p in ("web", "playwright"):
        return "web"
    return p or "unknown"


_CHANNEL_ALIASES = (
    ("adb", "adb_state"),
    ("playwright", "playwright_state"),
    ("remote", "remote_state"),
    ("ios", "ios_state"),
)


def _channel_value(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("state") or value.get("status") or "").strip().lower()
    return str(value or "").strip().lower()


def device_channels_online(channels: Any) -> bool:
    from mino_nexus.core.platform_contract import channel_connected
    return isinstance(channels, dict) and any(channel_connected(value) for value in channels.values())


def device_ui_online(node_alive: bool, channels: Any) -> bool:
    """Device row is online only if the node is alive *and* a channel is up.

    Node-alive alone used to keep unplugged phones `status=online` forever.
    """
    return bool(node_alive) and device_channels_online(channels)


def _ui_channels(channels: dict[str, Any]) -> dict[str, Any]:
    """协议通道名 + 旧 UI 的 *_state 别名。不探测，只转译 Scout 已上报的缓存。"""
    out = dict(channels)
    for proto, legacy in _CHANNEL_ALIASES:
        if proto in out and legacy not in out:
            out[legacy] = out[proto]
    return out


def _last_online(ts: Any) -> str:
    try:
        value = float(ts or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()


def _resolve_owner(owner_id: str, stored_name: str) -> str:
    name = str(stored_name or "").strip()
    if owner_id and not name:
        pub = auth_store.public_user_by_id(owner_id)
        if pub:
            name = str(pub.get("name") or pub.get("username") or "")
    return name


def ui_devices(
    registry: Optional[NodeRegistry] = None, *, account_scoped: bool = True,
    include_history: bool = True,
) -> list[dict[str, Any]]:
    from mino_nexus.platform.identity import current_user_id
    from mino_nexus.resources.access_scope import device_owner_id
    out: list[dict[str, Any]] = []
    node_snapshots = stored_nodes()
    reg = registry or get_registry()
    live_nodes = {node.node_id: node for node in reg.nodes()}
    uid = current_user_id() if account_scoped else ""
    for row in reg.devices():
        raw = row.get("channels") if isinstance(row.get("channels"), dict) else {}
        channels = _ui_channels(raw)
        online = device_ui_online(bool(row.get("node_alive")), channels)
        sn = row.get("sn") or ""
        secrets = lock_password_public(sn)
        persisted = get_device(sn) or {}
        platform = str(row.get("platform") or persisted.get("platform") or "")
        physical = is_physical_platform(platform, row.get("device_kind") or persisted.get("device_kind"))
        # 实体手机插在电脑上就对所有登录用户可见，不按账号归属过滤。
        owner_id = "" if physical else device_owner_id(
            sn, str(row.get("node_id") or persisted.get("current_scout_id") or ""))
        if uid and not physical and owner_id != uid:
            continue
        owner_name = "" if physical else _resolve_owner(owner_id, persisted.get("owner_name") or "")
        out.append({
            "sn": sn,
            "node_id": row.get("node_id") or persisted.get("current_scout_id") or "",
            "type": _type_of(str(row.get("platform") or persisted.get("platform") or "")),
            "model": row.get("model") or persisted.get("model") or "",
            "ip": "",
            "status": "online" if online else "offline",
            "role": "node",
            "channels": channels,
            "platform": platform,
            "last_online": _last_online(row.get("last_seen")),
            "password_configured": bool(secrets.get("password_configured")),
            "owner_user_id": owner_id,
            "owner_name": owner_name,
            "first_scout_id": persisted.get("first_scout_id") or "",
            "current_scout_id": row.get("node_id") or persisted.get("current_scout_id") or "",
            "node_alive": bool(row.get("node_alive")),
            "node_draining": bool(row.get("node_draining")),
            "admission_blocker": row.get("admission_blocker") or "",
            "slot_managed": bool(row.get("slot_managed")),
            "slot_generation": int(row.get("slot_generation") or 0),
            "host_instance_id": str(row.get("host_instance_id") or ""),
            "image_digest": str(row.get("image_digest") or ""),
            "session_invalidation_pending": bool(row.get("session_invalidation_pending")),
            "node_name": str((node_snapshots.get(str(row.get("node_id") or "")) or {}).get("hostname") or row.get("node_id") or ""),
            **{k: row.get(k, persisted.get(k)) for k in ("os", "session_key", "session_generation", "desktop_state", "blocked_reason", "capabilities", "readiness", "device_kind", "pool_tags")},
        })
    seen = {row["sn"] for row in out}
    for persisted in (stored_devices().values() if include_history else []):
        sn = str(persisted.get("sn") or "")
        if not sn or sn in seen:
            continue
        physical = is_physical_platform(str(persisted.get("platform") or persisted.get("type") or ""), persisted.get("device_kind"))
        if uid and not physical and device_owner_id(sn) != uid:
            continue
        node_id = str(persisted.get("current_scout_id") or "")
        node = live_nodes.get(node_id)
        offline = _offline_device_row(
            persisted,
            node_alive=bool(node and node.alive),
            node_name=str((node_snapshots.get(node_id) or {}).get("hostname") or node_id),
        )
        out.append(offline)
    isolated = _isolation_index()
    for row in out:
        row["isolation"] = isolated.get(str(row.get("sn") or "")) or {"state": ""}
    from mino_nexus.resources.device_targets import evaluate
    rows = [evaluate(row) for row in out]
    for row in rows:
        row["online"] = str(row.get("status") or "").lower() == "online"
        row["ready"] = row["online"] and bool(row.get("executable"))
    return rows


def _isolation_index() -> dict[str, dict[str, str]]:
    """在线列表仍保留隔离中的设备，并标出可以做 baseline 的任务。"""
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.execution_resource import ExecutionResource

    found: dict[str, dict[str, str]] = {}
    with session_scope() as db:
        rows = db.query(ExecutionResource).filter(ExecutionResource.state == "isolated").all()
        for row in rows:
            sn = str(row.sn or "")
            if not sn or sn in found:
                continue
            found[sn] = {
                "state": "isolated",
                "run_id": str(row.run_id or ""),
                "resource_key": str(row.resource_key or ""),
            }
    return found


def _offline_device_row(persisted: dict[str, Any], *, node_alive: bool = False, node_name: str = "") -> dict[str, Any]:
    row = public_device(persisted)
    from mino_nexus.resources.access_scope import device_owner_id
    physical = is_physical_platform(str(row.get("platform") or row.get("type") or ""), row.get("device_kind"))
    owner_id = "" if physical else device_owner_id(
        str(row.get("sn") or ""), str(row.get("current_scout_id") or ""))
    owner_name = "" if physical else _resolve_owner(owner_id, row.get("owner_name") or "")
    from mino_nexus.resources.device_targets import evaluate
    return evaluate({
        "sn": row.get("sn") or "",
        "node_id": row.get("current_scout_id") or "",
        "node_name": node_name or str(row.get("current_scout_id") or ""),
        "type": _type_of(str(row.get("platform") or "")),
        "model": row.get("model") or "",
        "ip": "",
        "status": "offline",
        "role": "node",
        "channels": row.get("channels") if isinstance(row.get("channels"), dict) else {},
        "platform": row.get("platform") or "",
        "last_online": row.get("updated_at") or "",
        "password_configured": bool(lock_password_public(row.get("sn") or "").get("password_configured")),
        "owner_user_id": owner_id,
        "owner_name": owner_name,
        "first_scout_id": row.get("first_scout_id") or "",
        "current_scout_id": row.get("current_scout_id") or "",
        "node_alive": node_alive,
        "node_draining": False,
        "session_invalidation_pending": False,
        **{k: row.get(k) for k in ("os", "session_key", "session_generation", "desktop_state", "blocked_reason", "capabilities", "readiness", "device_kind", "pool_tags")},
    })


def _iso(ts: Any) -> str:
    if isinstance(ts, (int, float)) and ts > 0:
        return datetime.fromtimestamp(float(ts), timezone.utc).astimezone().isoformat()
    text = str(ts or "").strip()
    return text


def _offline_row(snap: dict[str, Any]) -> dict[str, Any]:
    nid = str(snap.get("node_id") or "")
    return {
        "node_id": nid,
        "scout_id": nid,
        "host": snap.get("host") or {},
        "hostname": snap.get("hostname") or "",
        "platform": snap.get("platform") or "",
        "arch": snap.get("arch") or "",
        "studio_id": snap.get("studio_id") or "",
        "owner_user_id": snap.get("owner_user_id") or "",
        "scout_version": snap.get("scout_version") or "",
        "alive": False,
        "busy": False,
        "draining": False,
        "slot_managed": bool(snap.get("slot_managed")),
        "slot_generation": int(snap.get("slot_generation") or 0),
        "host_instance_id": str(snap.get("host_instance_id") or ""),
        "image_digest": str(snap.get("image_digest") or ""),
        "session_invalidation_pending": bool(snap.get("pending_stale_sns")),
        "active_runs": [],
        "executors": {},
        "devices": [],
        "device_count": 0,
        "last_seen": snap.get("last_seen") or 0,
        "last_heartbeat": _iso(snap.get("last_seen") or snap.get("updated_at") or ""),
        "last_seen_ago_sec": None,
        "status": "offline",
        "online": False,
        "plugins": None,
        "plugin_job": {},
    }


def _web_parallel_snapshot(session: NodeSession) -> dict[str, Any]:
    web_sn = ""
    for sn, dev in (session.devices or {}).items():
        if is_web_slot(str(sn), str(getattr(dev, "platform", "") or "web")):
            web_sn = str(sn)
            break
    run_ids = run_store.running_run_ids_for_sn(web_sn) if web_sn else []
    workload = next((item for item in (session.device_workload or [])
                     if item.sn == web_sn and item.lanes_total is not None), None)
    pool = web_lane_snapshot(workload, fallback_active=len(run_ids))
    return {
        "sn": web_sn,
        "active": pool["active"],
        "max": pool["usable"],
        "free": pool["free"],
        "quarantined": pool["quarantined"],
        "reported": pool["reported"],
        "full": bool(web_sn) and pool["full"],
    }


def ui_nodes(registry: Optional[NodeRegistry] = None) -> list[dict[str, Any]]:
    from mino_nexus.platform.im_channels import normalize_im_channels

    reg = registry or get_registry()
    live = {n.node_id: n for n in reg.nodes()}
    stored = stored_nodes()
    ids = sorted(set(live) | set(stored))
    out: list[dict[str, Any]] = []
    for nid in ids:
        session = live.get(nid)
        snap = stored.get(nid) or {}
        if session is None:
            row = _offline_row(snap)
            row["im_channels"] = normalize_im_channels(snap.get("plugins"))
            out.append(row)
            continue
        devices = ui_devices_for_node(session, registry=reg)
        mode = str((session.host or {}).get("mode") or "")
        asleep = bool(session.alive and mode == "asleep")
        status_text = (
            "draining" if (session.alive and session.draining)
            else "asleep" if asleep
            else "online" if session.alive
            else "offline"
        )
        out.append({
            **session.brief(),
            "studio_id": session.studio_id or snap.get("studio_id") or "",
            "owner_user_id": session.owner_user_id or snap.get("owner_user_id") or "",
            "hostname": session.hostname or snap.get("hostname") or "",
            "status": status_text,
            "online": session.alive,
            "device_count": len(devices),
            "last_heartbeat": _iso(session.last_seen),
            "devices": devices,
            "im_channels": normalize_im_channels(session.plugins),
            "web_playwright_parallel": _web_parallel_snapshot(session),
        })
    return out


def ui_devices_for_node(node: NodeSession, registry: Optional[NodeRegistry] = None) -> list[dict[str, Any]]:
    if not node.alive:
        return []
    # 当前 Registry 路由是唯一实时归属；first_scout_id 和历史落盘不授权。
    # 宿主 Desktop/Web 槽仍显示阻塞原因，移动设备仅显示当前连接的设备。
    return [
        d for d in ui_devices(registry, account_scoped=False, include_history=False)
        if d.get("node_id") == node.node_id
        and (
            d.get("platform") in ("desktop", "mac", "win", "web")
            or d.get("device_kind") == "virtual_slot"
            or device_channels_online(d.get("channels"))
        )
    ]


def _append_unique_devices(bucket: dict[str, Any], incoming: list[dict[str, Any]]) -> None:
    devices = list(bucket.get("devices") or [])
    seen = {str(d.get("sn") or "") for d in devices}
    for dev in incoming:
        sn = str(dev.get("sn") or "")
        if not sn or sn in seen:
            continue
        devices.append(dev)
        seen.add(sn)
    bucket["devices"] = devices
    bucket["device_count"] = len(devices)


def _empty_studio_row(
    sid: str,
    *,
    owner_user_id: str = "",
    owner_name: str = "",
    first_seen: str = "",
    updated_at: str = "",
) -> dict[str, Any]:
    uid = str(owner_user_id or "")
    pub = auth_store.public_user_by_id(uid) if uid else None
    return {
        "studio_id": sid,
        "owner_user_id": uid,
        "owner_name": owner_name or (pub or {}).get("name") or (pub or {}).get("username") or "",
        "scout_count": 0,
        "device_count": 0,
        "devices": [],
        "first_seen": first_seen,
        "updated_at": updated_at,
    }


def ui_assets(registry: Optional[NodeRegistry] = None) -> dict[str, Any]:
    nodes = ui_nodes(registry)
    for row in nodes:
        uid = str(row.get("owner_user_id") or "")
        pub = auth_store.public_user_by_id(uid) if uid else None
        if pub:
            row["owner_name"] = pub.get("name") or pub.get("username") or ""
        row["device_count"] = len(row.get("devices") or [])

    studio_rows: dict[str, dict[str, Any]] = {}
    for sid, snap in stored_studios().items():
        studio_rows[sid] = _empty_studio_row(
            sid,
            owner_user_id=str(snap.get("owner_user_id") or ""),
            owner_name=str(snap.get("owner_name") or ""),
            first_seen=str(snap.get("first_seen") or ""),
            updated_at=str(snap.get("updated_at") or ""),
        )

    live_by_sn: dict[str, dict[str, Any]] = {}
    for row in nodes:
        sid = str(row.get("studio_id") or "").strip()
        if sid:
            bucket = studio_rows.setdefault(sid, _empty_studio_row(
                sid,
                owner_user_id=str(row.get("owner_user_id") or ""),
                owner_name=str(row.get("owner_name") or ""),
            ))
            bucket["scout_count"] += 1
            if row.get("owner_name") and not bucket.get("owner_name"):
                bucket["owner_name"] = row.get("owner_name")
        for dev in row.get("devices") or []:
            sn = str(dev.get("sn") or "")
            if sn:
                live_by_sn[sn] = dev

    claimed: set[str] = set()
    for persisted in stored_devices().values():
        sn = str(persisted.get("sn") or "").strip()
        if not sn or sn in claimed:
            continue
        sid = str(persisted.get("current_studio_id") or "").strip()
        if not sid:
            for row in nodes:
                if any(str(d.get("sn") or "") == sn for d in (row.get("devices") or [])):
                    sid = str(row.get("studio_id") or "").strip()
                    if sid:
                        break
        if not sid:
            continue
        bucket = studio_rows.setdefault(sid, _empty_studio_row(
            sid,
            owner_user_id=str(persisted.get("owner_user_id") or ""),
            owner_name=str(persisted.get("owner_name") or ""),
        ))
        _append_unique_devices(bucket, [live_by_sn.get(sn) or _offline_device_row(persisted)])
        claimed.add(sn)

    for row in nodes:
        sid = str(row.get("studio_id") or "").strip()
        if not sid:
            continue
        leftover = [d for d in (row.get("devices") or []) if str(d.get("sn") or "") not in claimed]
        if leftover:
            _append_unique_devices(studio_rows[sid], leftover)
            claimed.update(str(d.get("sn") or "") for d in leftover if d.get("sn"))

    studios = sorted(studio_rows.values(), key=lambda x: str(x.get("studio_id") or ""))
    device_sns = set()
    for row in nodes:
        for dev in row.get("devices") or []:
            if dev.get("sn"):
                device_sns.add(dev["sn"])
    for persisted in stored_devices().values():
        if persisted.get("sn"):
            device_sns.add(persisted["sn"])
    return {
        "scout_count": len(nodes),
        "studio_count": len(studios),
        "device_count": len(device_sns),
        "scouts": nodes,
        "studios": studios,
    }
