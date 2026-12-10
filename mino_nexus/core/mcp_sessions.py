"""Signed MCP routing identifiers; a session identifier is never a credential."""
import re
import secrets
import time

from mino_nexus.core.mcp_secret import field_authenticator

HEADER = "Mcp-Session-Id"
SESSION_TTL_SECONDS = 12 * 3600
_SESSION = re.compile(r"v1\.([A-Za-z0-9_-]{24})\.([0-9]{1,12})\.([0-9a-f]{64})")


def issue(owner: str, grant: str) -> str:
    nonce = secrets.token_urlsafe(18)
    expires_at = int(time.time()) + SESSION_TTL_SECONDS
    proof = field_authenticator()("mcp-session-v1", owner, grant, nonce, expires_at)
    return f"v1.{nonce}.{expires_at}.{proof.hex()}"


def matches(session: str, owner: str, grant: str) -> bool:
    parts = _SESSION.fullmatch(session)
    if not parts:
        return False
    nonce, raw_expiry, proof = parts.groups()
    expiry = int(raw_expiry)
    now = int(time.time())
    if raw_expiry != str(expiry) or not now < expiry <= now + SESSION_TTL_SECONDS:
        return False
    expected = field_authenticator()("mcp-session-v1", owner, grant, nonce, expiry)
    return secrets.compare_digest(expected.hex(), proof)
