from __future__ import annotations

from typing import Any

from mino_nexus.contract.executors import executors_for_platform

_CHANNEL_EXEC = (("api", "api"), ("mac", "mac"), ("win", "win"), ("desktop", "desktop"),
                 ("playwright", "playwright"), ("adb", "adb"), ("remote", "remote"), ("ios", "ios_wda"))
_ONLINE = frozenset({"connected", "online", "available", "authenticated"})


def device_platform(sn: str, node) -> str:
    from mino_nexus.contract.execution.device import is_web_slot

    if is_web_slot(sn):
        return "web"
    dev = node.devices.get(sn) if node is not None else None
    plat = str(getattr(dev, "platform", "") or "").strip().lower()
    if plat:
        return plat
    return "unknown"


def channel_state(raw: Any) -> str:
    if isinstance(raw, dict):
        return str(raw.get("state") or raw.get("status") or "").strip().lower()
    return str(raw or "").strip().lower()


def executors_for_device(sn: str, node) -> list[str]:
    plat = device_platform(sn, node)
    family = list(executors_for_platform(plat))
    avail = set(node.available_executors())
    ordered = [ex for ex in family if ex in avail]
    dev = node.devices.get(sn)
    connected: list[str] = []
    if dev is not None and isinstance(dev.channels, dict):
        for ch, ex in _CHANNEL_EXEC:
            if ex not in family:
                continue
            if channel_state((dev.channels or {}).get(ch)) in _ONLINE:
                connected.append(ex)
    if plat in {"desktop", "mac", "win"}:
        return [ex for ex in ordered if ex in connected] if dev and dev.desktop_state == "ready" else []
    if connected:
        return [ex for ex in ordered if ex in set(connected)]
    return ordered
