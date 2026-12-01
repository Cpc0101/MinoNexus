"""Configured public endpoints; bind addresses are never deployment defaults."""
from __future__ import annotations

import ipaddress
import os
from urllib.parse import urlsplit, urlunsplit

from mino_nexus.core.runtime_mode import is_development


def public_base(value: str, *, allow_path: bool = False) -> str:
    text = str(value or '').strip().rstrip('/')
    if not text or len(text) > 500 or any(c.isspace() or ord(c) < 32 for c in text):
        return ''
    try:
        parsed = urlsplit(text)
        host = (parsed.hostname or '').lower()
        port = parsed.port
    except ValueError:
        return ''
    if (parsed.scheme not in {'http', 'https'} or not host or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or not allow_path and parsed.path not in {'', '/'}):
        return ''
    if not is_development():
        if parsed.scheme != 'https' or port not in {None, 443, 8443}:
            return ''
        if host in {'localhost', 'mino.local'} or host.endswith(('.localhost', '.local')):
            return ''
        try:
            if not ipaddress.ip_address(host).is_global:
                return ''
        except ValueError:
            if '.' not in host:
                return ''
    if parsed.scheme == 'https' and port in {443, 8443} or parsed.scheme == 'http' and port == 80:
        port = None
    authority = f'[{host}]' if ':' in host else host.encode('idna').decode('ascii')
    if port is not None:
        authority += f':{port}'
    return urlunsplit((parsed.scheme, authority, parsed.path.rstrip('/') if allow_path else '', '', ''))


def nexus_base() -> str:
    return public_base(os.environ.get('MINO_NEXUS_PUBLIC_URL', ''))


def workbench_base() -> str:
    return public_base(os.environ.get('MINO_WORKBENCH_PUBLIC_URL', ''), allow_path=True)
