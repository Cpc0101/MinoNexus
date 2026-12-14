from __future__ import annotations

from typing import Any

from mino_nexus.core.http_util import bearer


def resolve_session(authorization: str) -> dict[str, Any]:
    raw = bearer(authorization)
    from mino_nexus.contract.tokens import resolve_token_session
    from mino_nexus.platform import auth_store

    token_session = resolve_token_session(raw)
    if token_session is not None:
        return token_session
    return auth_store.require_session(raw)
