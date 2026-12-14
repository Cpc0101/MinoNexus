from __future__ import annotations

LOGOUT_CAPABILITY_IDS: frozenset[str] = frozenset()


def is_logout_capability(cap_id: str) -> bool:
    cid = str(cap_id or "").strip()
    if not cid:
        return False
    if cid in LOGOUT_CAPABILITY_IDS:
        return True
    low = cid.lower()
    if low.endswith("_logout") or low.startswith("logout_"):
        return True
    if low.endswith("_log_out") or low.startswith("log_out_"):
        return True
    if low.endswith("_sign_out") or low.startswith("sign_out_"):
        return True
    return False
