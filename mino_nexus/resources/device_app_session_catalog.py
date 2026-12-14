from __future__ import annotations

from typing import Any

from mino_nexus.resources.case_resource_claim import project_package_ids
from mino_nexus.resources.device_app_session_store import list_sessions
from mino_nexus.resources.ui_devices import ui_devices
from mino_nexus.core.slots import version_string_looks_invalid


def _enrich_session_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    registered = bool(out.get("registered"))
    from mino_nexus.resources.accounts.session_match import normalize_device_session

    sess = normalize_device_session(out.get("session") or "")
    if not registered:
        out["session_display"] = "未观测"
    elif sess == "logged_in":
        out["session_display"] = "已登录"
    elif sess in ("logged_out", "guest"):
        out["session_display"] = "未登录/游客"
    else:
        out["session_display"] = sess

    ver = str(out.get("app_version") or "").strip()
    if ver and version_string_looks_invalid(ver):
        out["app_version_display"] = "无效（误写入，可重跑用例刷新）"
        out["app_version_bad"] = True
    else:
        out["app_version_display"] = ver or "—"

    hint = str(out.get("identity_hint") or "").strip()
    bound = str(out.get("bound_account_id") or "").strip()
    if hint:
        out["identity_display"] = hint
    elif bound:
        out["identity_display"] = f"已绑定 {bound[:20]}"
    elif registered:
        out["identity_display"] = "未核对"
    else:
        out["identity_display"] = "—"

    stale_reason = str(out.get("stale_reason") or "").strip()
    if stale_reason:
        out["stale_note"] = stale_reason
    elif out.get("stale"):
        out["stale_note"] = "机态可能过期"
    else:
        out["stale_note"] = ""
    return out


def _device_sns(*, online_only: bool = True) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for d in ui_devices() or []:
        sn = str(d.get("sn") or d.get("id") or "").strip()
        if not sn:
            continue
        online = bool(d.get("online"))
        if online_only and not online:
            continue
        rows.append(
            {
                "sn": sn,
                "platform": str(d.get("platform") or d.get("type") or "").strip().lower(),
                "label": str(d.get("label") or d.get("name") or sn)[:80],
                "online": online,
            }
        )
    return rows


def list_project_device_app_matrix(
    project_id: str,
    *,
    app_id: str = "",
    sn: str = "",
    package_id: str = "",
    limit: int = 500,
    include_offline_devices: bool = True,
) -> dict[str, Any]:
    pid = str(project_id or "").strip()
    pkgs = project_package_ids(pid, app_id=app_id) if pid else []
    p_filter = str(package_id or "").strip()
    if p_filter:
        if pkgs and p_filter not in pkgs:
            return {
                "sessions": [],
                "count": 0,
                "project_packages": pkgs,
                "devices": [],
                "hint": "筛选包名不属于当前项目",
            }
        pkgs = [p_filter]
    sn_filter = str(sn or "").strip()

    if not pkgs:
        devices = _device_sns(online_only=not include_offline_devices)
        if not devices and include_offline_devices:
            devices = _device_sns(online_only=False)
        if sn_filter:
            devices = [d for d in devices if d["sn"] == sn_filter]
        return {
            "sessions": [],
            "count": 0,
            "project_packages": [],
            "devices": [d["sn"] for d in devices],
            "hint": "请先在「配置 → 环境配置」添加应用并填写 Android/iOS 包名",
        }

    db_rows = list_sessions(
        sn=sn_filter,
        package_id=p_filter if p_filter else "",
        package_ids=pkgs if pkgs and not p_filter else None,
        limit=limit,
    )
    pkg_set = set(pkgs)
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for row in db_rows:
        pkg = str(row.get("package_id") or "")
        if pkg not in pkg_set:
            continue
        key = (str(row.get("sn") or ""), pkg)
        if key[0] and key[1] and key not in by_key:
            by_key[key] = {**row, "registered": True}

    devices = _device_sns(online_only=not include_offline_devices)
    if not devices and include_offline_devices:
        devices = _device_sns(online_only=False)
    if sn_filter:
        devices = [d for d in devices if d["sn"] == sn_filter]

    def _placeholder(sn_val: str, pkg: str, dev: dict[str, Any] | None) -> None:
        if pkg not in pkg_set:
            return
        key = (sn_val, pkg)
        if key in by_key:
            if dev:
                by_key[key].setdefault("device_label", dev.get("label") or "")
                by_key[key].setdefault("device_platform", dev.get("platform") or "")
                by_key[key].setdefault("device_online", dev.get("online"))
            return
        by_key[key] = {
            "sn": sn_val,
            "package_id": pkg,
            "app_version": "",
            "session": "guest",
            "bound_account_id": "",
            "identity_hint": "",
            "stale": False,
            "stale_reason": "",
            "lease_run_id": "",
            "observed_at": "",
            "updated_at": "",
            "registered": False,
            "device_label": (dev or {}).get("label") or ("" if sn_val else "无在线设备"),
            "device_platform": (dev or {}).get("platform") or "",
            "device_online": (dev or {}).get("online") if dev else False,
        }

    if devices:
        for dev in devices:
            for pkg in pkgs:
                _placeholder(dev["sn"], pkg, dev)
    else:
        for pkg in pkgs:
            _placeholder("", pkg, None)

    out = list(by_key.values())
    out = [_enrich_session_row(r) for r in out]
    out.sort(key=lambda r: (str(r.get("sn") or ""), str(r.get("package_id") or "")))
    if len(out) > limit:
        out = out[:limit]
    return {
        "sessions": out,
        "count": len(out),
        "project_packages": pkgs,
        "devices": [d["sn"] for d in devices],
        "hint": "",
    }
