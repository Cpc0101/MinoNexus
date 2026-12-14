from __future__ import annotations

from typing import Any, Callable

_resolver: Callable[[str], Any] | None = None


def register_token_resolver(fn: Callable[[str], Any]) -> None:
    global _resolver
    _resolver = fn


def resolve_token_session(raw: str) -> dict | None:
    if _resolver is None:
        return None
    return _resolver(raw)
