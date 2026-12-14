from __future__ import annotations

import re

DEVICE_SESSIONS = frozenset({"logged_in", "logged_out", "guest"})
UNSIGNED_DEVICE_SESSIONS = frozenset({"logged_out", "guest"})
_UNSIGNED_TEXT_RE = re.compile(r"未登录|已登出|已退出")
_GUEST_TEXT_RE = re.compile(r"游客")
_LOGGED_IN_TEXT_RE = re.compile(r"已登录")


def precondition_device_session(value: str) -> str:
    v = str(value or "").strip()
    if _UNSIGNED_TEXT_RE.search(v) or _GUEST_TEXT_RE.search(v):
        return "guest"
    if _LOGGED_IN_TEXT_RE.search(v):
        return "logged_in"
    return "any"


def precondition_account_session(value: str) -> str:
    v = str(value or "").strip()
    if _GUEST_TEXT_RE.search(v) and not _UNSIGNED_TEXT_RE.search(v):
        return "guest"
    if _UNSIGNED_TEXT_RE.search(v) or _GUEST_TEXT_RE.search(v):
        return "logged_out"
    if _LOGGED_IN_TEXT_RE.search(v):
        return "logged_in"
    return "any"


def normalize_device_session(value: str) -> str:
    sess = str(value or "").strip().lower()
    if sess in DEVICE_SESSIONS or sess in {"unknown", "stale", "dirty"}:
        return sess
    return "unknown"


def device_session_meets(required: str, current: str, allow: list[str] | None = None) -> bool:
    req = str(required or "").strip().lower()
    cur = normalize_device_session(current)
    if not req or req == "any":
        return True
    if cur == req:
        return True
    allowed = [str(x).strip().lower() for x in (allow or []) if str(x).strip()]
    allowed = [normalize_device_session(x) if x == "unknown" else x for x in allowed]
    if cur in allowed:
        return True
    if req in UNSIGNED_DEVICE_SESSIONS and cur in UNSIGNED_DEVICE_SESSIONS:
        return True
    return False
