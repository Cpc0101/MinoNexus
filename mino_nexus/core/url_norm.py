from __future__ import annotations

from urllib.parse import urlsplit

LEGACY_HTTPS_PORTS = frozenset({8443})


def origin(value):
    if not isinstance(value, str):
        raise ValueError("source_api_url_invalid")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
                or len(value) > 500 or any(character.isspace() or ord(character) < 32 for character in value)):
            raise ValueError
        parsed.port
    except (ValueError, TypeError):
        raise ValueError("source_api_url_invalid") from None
    return value.rstrip("/")


def canonical_origin(value, *, configured="") -> str:
    for candidate in (configured, value):
        text = str(candidate or "").strip().rstrip("/")
        if not text:
            continue
        normalized = _canonical(text)
        if normalized:
            return normalized
    return ""


def _canonical(text: str) -> str:
    if len(text) > 500 or any(character.isspace() or ord(character) < 32 for character in text):
        return ""
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except (TypeError, ValueError):
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        return ""
    if parsed.path not in {"", "/"}:
        return ""
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    if (scheme == "https" and port in {443} | LEGACY_HTTPS_PORTS) or (scheme == "http" and port == 80):
        port = None
    if ":" in host:
        host = f"[{host}]"
    return f"{scheme}://{host}" if port is None else f"{scheme}://{host}:{port}"
