"""设备身份落盘：一条 SN 一行。

实体手机（Android / iOS）**不记录账号归属**：插在哪台 Scout 电脑上就在哪展示和
执行，任何已登录用户都能看到并使用。落盘只保存当前位置与硬件事实；历史账
号归属在下次心跳时清空。Web 槽位是 `web`+scout_id，归属仍跟随已认证节点。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from mino_nexus.contract.execution.device import is_physical_platform
from mino_nexus.resources.node_store import sanitize_id


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


def _row_from_model(row) -> dict[str, Any]:
    extra = dict(row.extra or {}) if isinstance(row.extra, dict) else {}
    extra["sn"] = row.sn
    extra["platform"] = row.platform or extra.get("platform") or ""
    extra["model"] = row.model or extra.get("model") or ""
    extra["status"] = row.status or extra.get("status") or ""
    extra["channels"] = row.channels if isinstance(row.channels, dict) else extra.get("channels") or {}
    is_virtual = str(extra.get("device_kind") or "").strip().lower() == "virtual_slot"
    physical = is_physical_platform(str(extra["platform"])) and not is_virtual
    extra["owner_user_id"] = "" if physical else (row.owner_user_id or extra.get("owner_user_id") or "")
    extra["owner_name"] = "" if physical else (row.owner_name or extra.get("owner_name") or "")
    extra["current_scout_id"] = row.node_id or extra.get("current_scout_id") or ""
    extra["current_studio_id"] = row.studio_id or extra.get("current_studio_id") or ""
    extra["updated_at"] = row.updated_at or extra.get("updated_at") or ""
    return extra


def _root() -> dict[str, Any]:
    from mino_nexus.core.database import SessionLocal, ensure_db
    from mino_nexus.models.device import Device

    ensure_db()
    db = SessionLocal()
    try:
        devices: dict[str, dict[str, Any]] = {}
        for row in db.query(Device).all():
            devices[row.sn] = _row_from_model(row)
        return {"devices": devices}
    finally:
        db.close()


def _device_row(sn: str, row: dict, secrets: dict) -> Any:
    from mino_nexus.models.device import Device

    pw = ""
    sec = secrets.get(sn) if isinstance(secrets, dict) else None
    if isinstance(sec, dict):
        pw = str(sec.get("password") or sec.get("lock_password") or "")
    elif isinstance(sec, str):
        pw = sec
    extra = dict(row)
    return Device(
        sn=sn,
        platform=str(row.get("platform") or row.get("type") or ""),
        model=str(row.get("model") or ""),
        node_id=str(row.get("current_scout_id") or row.get("node_id") or row.get("scout_id") or ""),
        studio_id=str(row.get("current_studio_id") or row.get("studio_id") or ""),
        owner_user_id=str(row.get("owner_user_id") or ""),
        owner_name=str(row.get("owner_name") or ""),
        password=pw,
        status=str(row.get("status") or ""),
        channels=row.get("channels") if isinstance(row.get("channels"), dict) else {},
        extra=extra,
        updated_at=str(row.get("updated_at") or ""),
    )


def _kind_of(sn: str, platform: str = "") -> str:
    from mino_nexus.core.platform_contract import target_platform
    return {"android": "adb", "ios": "ios", "web": "web", "mac": "mac", "win": "win", "api": "api"}[target_platform(platform)]


def list_devices() -> dict[str, dict[str, Any]]:
    root = _root()
    out: dict[str, dict[str, Any]] = {}
    for key, row in (root.get("devices") or {}).items():
        if not isinstance(row, dict):
            continue
        sn = str(row.get("sn") or key or "").strip()
        if not sn:
            continue
        out[sn] = dict(row)
        out[sn]["sn"] = sn
    return out


def sns_for_node(node_id: str) -> set[str]:
    from mino_nexus.core.database import SessionLocal, ensure_db
    from mino_nexus.models.device import Device

    ensure_db()
    with SessionLocal() as db:
        return {sn for (sn,) in db.query(Device.sn).filter(Device.node_id == node_id)}


def get_device(sn: str) -> dict[str, Any] | None:
    sid = str(sn or "").strip()
    if not sid:
        return None
    from mino_nexus.core.database import SessionLocal, ensure_db
    from mino_nexus.models.device import Device
    ensure_db()
    with SessionLocal() as db:
        row = db.get(Device, sid)
        return _row_from_model(row) if row is not None else None


def remember(
    sn: str,
    *,
    platform: str = "",
    model: str = "",
    scout_id: str = "",
    studio_id: str = "",
    owner_user_id: str = "",
    owner_name: str = "",
    channels: dict[str, Any] | None = None,
    status: str = "",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按 SN upsert；实体设备只记位置，Web/桌面槽按节点认证账号归属。"""
    sid = str(sn or "").strip()
    if not sid:
        return {}
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.device import Device

    with session_scope(immediate=True) as db:
        existing = db.get(Device, sid)
        prev = _row_from_model(existing) if existing is not None else {}
        row = dict(prev)
        row["sn"] = sid
        if isinstance(metadata, dict):
            row.update({
                k: metadata[k]
                for k in (
                    "os", "session_key", "session_generation", "desktop_state",
                    "blocked_reason", "capabilities", "readiness", "device_kind", "pool_tags",
                )
                if k in metadata
            })
        if platform:
            row["platform"] = str(platform)
        if model:
            row["model"] = str(model)
        row["kind"] = _kind_of(sid, str(row.get("platform") or platform))
        nid = sanitize_id(scout_id)
        if nid:
            row["current_scout_id"] = nid
            if not sanitize_id(str(row.get("first_scout_id") or "")):
                row["first_scout_id"] = nid
        studio = sanitize_id(studio_id)
        if studio:
            row["current_studio_id"] = studio
        is_virtual = str(row.get("device_kind") or "").strip().lower() == "virtual_slot"
        if is_physical_platform(str(row.get("platform") or platform)) and not is_virtual:
            # 实体手机不归属账号；顺手清掉历史版本留下的归属与显示名。托管虚拟槽位保留节点归属。
            row["owner_user_id"] = ""
            row["owner_name"] = ""
        else:
            owner = sanitize_id(owner_user_id)
            if owner:
                row["owner_user_id"] = owner
                if owner_name:
                    row["owner_name"] = str(owner_name).strip()
                elif str(prev.get("owner_user_id") or "") != owner:
                    row["owner_name"] = ""
            elif owner_name and not str(row.get("owner_name") or "").strip():
                row["owner_name"] = str(owner_name).strip()
        if isinstance(channels, dict):
            row["channels"] = dict(channels)
        if status:
            row["status"] = str(status)
        if not row.get("first_seen"):
            row["first_seen"] = prev.get("first_seen") or _now_iso()
        row["updated_at"] = _now_iso()
        record = _device_row(sid, row, {})
        record.password = existing.password if existing is not None else ""
        db.merge(record)
    return row


def public_device(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    item["sn"] = str(item.get("sn") or "")
    if is_physical_platform(str(item.get("platform") or item.get("type") or ""), item.get("device_kind")):
        item["owner_user_id"] = ""
        item["owner_name"] = ""
    else:
        item["owner_user_id"] = sanitize_id(str(item.get("owner_user_id") or ""))
        item["owner_name"] = str(item.get("owner_name") or "").strip()
    item["first_scout_id"] = sanitize_id(str(item.get("first_scout_id") or ""))
    item["current_scout_id"] = sanitize_id(str(item.get("current_scout_id") or ""))
    item["current_studio_id"] = sanitize_id(str(item.get("current_studio_id") or ""))
    return item
