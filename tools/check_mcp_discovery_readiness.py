#!/usr/bin/env python3
"""ASGI-only discovery readiness under thread-pool saturation; no live service."""
import asyncio
import inspect
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

async def check():
    import anyio
    import httpx
    from fastapi import FastAPI
    from mino_nexus.api import rOAuth
    from mino_nexus.platform import mcp_oauth
    app = FastAPI()
    app.include_router(rOAuth.router)
    @app.post('/mcp')
    async def mcp(): return {'fixture':True}
    paths = ('/.well-known/oauth-protected-resource', '/.well-known/oauth-protected-resource/mcp',
             '/.well-known/oauth-authorization-server', '/.well-known/openid-configuration', '/health/mcp')
    for route in app.routes:
        if route.path in paths:
            assert inspect.iscoroutinefunction(route.endpoint), route.path
    limiter = anyio.to_thread.current_default_thread_limiter()
    before = limiter.total_tokens
    limiter.total_tokens = 1
    await limiter.acquire()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://fixture.invalid') as client:
            for path in paths:
                response = await asyncio.wait_for(client.get(path),1)
                assert response.status_code == 200, response.text
                assert response.headers['cache-control'] == 'no-store'
            with patch.dict(os.environ,{'MINO_NEXUS_PUBLIC_URL':'invalid origin'}):
                failure = await client.get('/.well-known/oauth-protected-resource/mcp')
                assert failure.status_code == 503 and failure.headers['cache-control'] == 'no-store'
                assert failure.headers['retry-after'] == '2'
                assert (await client.get('/health/mcp')).status_code == 503
            body = (await client.get('/health/mcp')).json()
            assert body['metadata_valid'] is True and body['authentication_checked'] is False
            with patch.object(mcp_oauth,'resource_metadata', return_value={'authorization_servers':['https://fixture.invalid'],'resource':'https://wrong.invalid/mcp'}):
                assert (await client.get('/health/mcp')).status_code == 503
            app.router.routes[:] = [r for r in app.router.routes if r.path != '/mcp']
            response = await client.get('/health/mcp')
            assert response.status_code == 503 and '/mcp POST' in response.json()['missing_routes']
    finally:
        limiter.release()
        limiter.total_tokens = before
    print('PASS: four async discovery aliases, no-store, exhausted worker pool, inconsistent metadata, missing MCP route')

if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='mino-discovery-') as root:
        with patch.dict(os.environ,{'MINO_NEXUS_DATA_DIR':root,'MINO_NEXUS_DEV_DATA_DIR':root,'MINO_NEXUS_PUBLIC_URL':'https://fixture.invalid'}):
            asyncio.run(check())
