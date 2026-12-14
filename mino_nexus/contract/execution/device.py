from __future__ import annotations


def is_web_slot(sn: str = "", platform: str = "") -> bool:
    s = str(sn or "")
    valid = s.startswith("web") and len(s) > 3 and s[3:].isascii() and s[3:].isalnum() and s == s.lower()
    return valid and (not platform or platform == "web")


def is_node_web_slot(sn: str, platform: str, node_id: str) -> bool:
    return platform == "web" and bool(node_id) and is_web_slot(sn, platform) and sn == f"web{node_id}"


def is_per_node_web_sn(sn: str = "") -> bool:
    s = str(sn or "").strip().lower()
    return s.startswith("web") and len(s) > 3 and s[3:].isalnum()


PHYSICAL_PLATFORMS = frozenset({"android", "ios", "adb", "wda"})


def is_physical_platform(platform: str, device_kind: str = "") -> bool:
    return device_kind != "virtual_slot" and str(platform or "").strip().lower() in PHYSICAL_PLATFORMS
