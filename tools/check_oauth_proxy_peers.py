"""Check the actual Uvicorn trust decision before the OAuth source limiter."""
import asyncio
from pathlib import Path
import os
import sys
import tempfile
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def check():
    from starlette.requests import Request
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    from mino_nexus.api.rOAuth import _remote

    seen = []
    async def observe(scope, receive, send):
        seen.append(_remote(Request(scope)))
    proxy = ProxyHeadersMiddleware(observe, trusted_hosts="127.0.0.1,172.29.0.1")
    for peer, forwarded in (("172.29.0.1", "192.0.2.5"), ("172.29.0.1", "192.0.2.9"),
                            ("192.0.2.41", "192.0.2.9")):
        await proxy({"type": "http", "client": (peer, 5252), "headers": [(b"x-forwarded-for", forwarded.encode())]},
                    None, None)
    assert seen == ["192.0.2.5", "192.0.2.9", "192.0.2.41"], seen
    print("PASS: exact trusted host peers yield separate OAuth client IPs; untrusted XFF ignored")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(MINO_NEXUS_DATA_DIR=tmp, MINO_NEXUS_DEV_DATA_DIR=tmp)
        asyncio.run(check())
