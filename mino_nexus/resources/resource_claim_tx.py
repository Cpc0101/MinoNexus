from __future__ import annotations

from copy import deepcopy
from contextvars import ContextVar

_claim = ContextVar("execution_resource_claim", default=None)
_failure = ContextVar("resource_claim_failure", default=None)


def reset_claim_failure() -> None:
    _failure.set(None)
    request = _claim.get()
    if isinstance(request, dict):
        request.update(reason="", reason_code="", reason_detail={})


def claim_failure_detail() -> dict:
    return deepcopy(_failure.get() or {})


def deny_claim(reason: str, reason_code: str = "", **detail) -> bool:
    _failure.set({"reason_code": str(reason_code or reason), **detail})
    request = _claim.get()
    if isinstance(request, dict):
        request["reason"] = reason
        request["reason_code"] = str(reason_code or reason)
        request["reason_detail"] = {key: value for key, value in detail.items()
                                    if value not in (None, "", {}, [])}
    return False


def claim_failure_code(default: str = "") -> str:
    request = _claim.get()
    if not isinstance(request, dict):
        return str((_failure.get() or {}).get("reason_code") or default)
    return str(request.get("reason_code") or request.get("reason") or (_failure.get() or {}).get("reason_code") or default)
