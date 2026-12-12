#!/usr/bin/env python3
"""Parallel OAuth rotation and MCP write receipts on an isolated data directory."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

OWNER = "fixture-owner"
RESOURCE = "https://mcp.example.invalid/mcp"
CLIENT = {"client_id": "fixture-client"}


def check_oauth():
    from mino_nexus.core import mcp_secret
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.mcp_oauth import OauthRefreshRotation, OauthToken
    from mino_nexus.platform import mcp_oauth as oauth

    def original_pair():
        with session_scope() as db:
            return oauth._add_tokens(db, OWNER, CLIENT["client_id"], "Fixture client", RESOURCE)

    def rotate(token, client=CLIENT, resource=RESOURCE):
        return oauth._exchange_refresh({"refresh_token": token}, client, resource)

    def assert_rejected(call, code="invalid_grant"):
        try:
            call()
        except oauth.OAuthPage as exc:
            assert exc.error == code
        else:
            raise AssertionError("Inactive or mismatched grant accepted")

    now = oauth._now()
    with patch.object(oauth, "_now", return_value=now) as clock:
        first = original_pair()
        previous = first["refresh_token"]
        start = threading.Barrier(6)

        def concurrent_refresh():
            start.wait(timeout=3)
            return rotate(previous)

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(concurrent_refresh) for _ in range(6)]
            copies = [future.result(timeout=4) for future in futures]
        assert all(copy == copies[0] for copy in copies)
        new = copies[0]
        assert new["refresh_token"] != previous
        assert oauth.resolve_access_token_identity(first["access_token"], RESOURCE) == (
            oauth.resolve_access_token_identity(new["access_token"], RESOURCE))
        mcp_secret._load_key.cache_clear()
        clock.return_value = now + 3
        retry = rotate(previous)
        assert retry["access_token"] == new["access_token"] and retry["refresh_token"] == new["refresh_token"]
        assert retry["expires_in"] == oauth.ACCESS_TTL - 3
        with session_scope() as db:
            receipt = db.get(OauthRefreshRotation, oauth._hash(previous))
            assert receipt.refresh_hash == oauth._hash(new["refresh_token"])
            assert receipt.access_hash == oauth._hash(new["access_token"])
            assert db.query(OauthToken).count() == 4
        clock.return_value = now + oauth.REFRESH_REPLAY_SECONDS
        assert_rejected(lambda: rotate(previous))
        assert_rejected(lambda: oauth.resolve_access_token(new["access_token"], RESOURCE), "invalid_token")
        assert_rejected(lambda: rotate(new["refresh_token"]))

        first = original_pair()
        next_pair = rotate(first["refresh_token"])
        successor = rotate(next_pair["refresh_token"])
        assert_rejected(lambda: rotate(first["refresh_token"]))
        assert oauth.resolve_access_token(successor["access_token"], RESOURCE) == OWNER
        assert_rejected(lambda: rotate(next_pair["refresh_token"], {"client_id": "other-client"}))
        assert_rejected(lambda: oauth.resolve_access_token(successor["access_token"], RESOURCE), "invalid_token")

        prior = original_pair()
        _owner, family = oauth.resolve_access_token_identity(prior["access_token"], RESOURCE)
        race = threading.Barrier(2)

        def refresh_during_revocation():
            race.wait(timeout=3)
            try:
                return rotate(prior["refresh_token"])
            except oauth.OAuthPage as exc:
                assert exc.error == "invalid_grant"
                return {}

        with ThreadPoolExecutor(max_workers=2) as pool:
            refreshing = pool.submit(refresh_during_revocation)
            race.wait(timeout=3)
            assert oauth.revoke_grant(OWNER, family)
            issued = refreshing.result(timeout=4)
        for response in (prior, issued):
            if response:
                assert_rejected(lambda: oauth.resolve_access_token(response["access_token"], RESOURCE), "invalid_token")
    print("PASS: concurrent refresh returns one committed pair, key reload preserves replay, stale descendants are not disclosed, client mismatch and replay after grace revoke the family")


async def check_mcp():
    import httpx
    from fastapi import FastAPI
    from mino_nexus.api import rMcp, rOAuth
    from mino_nexus.assistant import assistant_tools, store
    from mino_nexus.core.database import session_scope
    from mino_nexus.core.mcp_secret import _load_key
    from mino_nexus.core import mcp_sessions
    from mino_nexus.models.mcp_oauth import OauthClient
    from mino_nexus.platform import mcp_oauth

    app = FastAPI()
    app.include_router(rMcp.router)
    app.include_router(rOAuth.router)
    writes = []
    guard = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    @app.post("/fixture/write")
    def write(payload: dict):
        with guard:
            writes.append(payload["value"])
            identifier = len(writes)
        if payload["value"] == "uncertain":
            return rMcp.JSONResponse({"detail": "fixture uncertain"}, status_code=503)
        if payload["value"] == "pending":
            entered.set()
            assert release.wait(4)
        return {"ok": True, "data": {"id": identifier}}

    spec = {"id": "fixture.write", "title": "Offline SQL receipt fixture", "route": "POST /fixture/write",
            "risk": "write", "surfaces": ["mcp"], "params_schema": {
                "type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
            "result_pick": ["data.id"]}
    assistant_tools.bind_app(app)
    store.ensure_assistant_token(OWNER)
    token = store.create_mcp_token(OWNER, "Fixture credential")["token"]
    alternate = store.create_mcp_token(OWNER, "Another fixture credential")["token"]
    with session_scope() as db:
        db.add(OauthClient(client_id=CLIENT["client_id"], client_name="Fixture client"))
        grant = mcp_oauth._add_tokens(db, OWNER, CLIENT["client_id"], "OAuth fixture", RESOURCE)
        http_grant = mcp_oauth._add_tokens(db, OWNER, CLIENT["client_id"], "HTTP refresh fixture", RESOURCE)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=RESOURCE.removesuffix("/mcp")) as client:
        requests = await asyncio.gather(*(client.post("/oauth/token", json={
            "grant_type": "refresh_token", "client_id": CLIENT["client_id"], "resource": RESOURCE,
            "refresh_token": http_grant["refresh_token"]}) for _ in range(6)))
        assert all(response.status_code == 200 for response in requests)
        assert len({response.json()["refresh_token"] for response in requests}) == 1
        assert len({response.json()["access_token"] for response in requests}) == 1

        # RFC 8707 §2.2: refresh_token without `resource` falls back to canonical resource; mismatched resource still rejected.
        rotated_token = requests[0].json()["refresh_token"]
        bad_refresh = await client.post("/oauth/token", data={
            "grant_type": "refresh_token", "client_id": CLIENT["client_id"],
            "resource": "https://other.example.invalid/mcp", "refresh_token": rotated_token})
        assert bad_refresh.status_code == 400 and bad_refresh.json()["error"] == "invalid_target"
        missing_code_resource = await client.post("/oauth/token", data={
            "grant_type": "authorization_code", "client_id": CLIENT["client_id"], "code": "fixture-code"})
        assert missing_code_resource.status_code == 400 and missing_code_resource.json()["error"] == "invalid_target"
        omitted_refresh = await client.post("/oauth/token", data={
            "grant_type": "refresh_token", "client_id": CLIENT["client_id"], "refresh_token": rotated_token})
        assert omitted_refresh.status_code == 200, omitted_refresh.text
        assert mcp_oauth.resolve_access_token(omitted_refresh.json()["access_token"], RESOURCE) == OWNER

        def headers(sid="", bearer=token):
            return {"Authorization": f"Bearer {bearer}", **({"Mcp-Session-Id": sid} if sid else {})}

        async def initialize(bearer=token):
            response = await client.post("/mcp", headers=headers(bearer=bearer),
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            assert response.status_code == 200 and "result" in response.json()
            assert response.headers.get("Cache-Control") == "no-store"
            return response.headers["Mcp-Session-Id"]

        async def invoke(sid, rid=2, *, key=None, value="same", bearer=token):
            params = {"name": "fixture_write", "arguments": {"value": value}}
            if key is not None:
                params["_meta"] = {"io.mino/idempotency-key": key}
            return await client.post("/mcp", headers=headers(sid, bearer),
                json={"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": params})

        def payload(response):
            assert response.status_code == 200, response.text
            return json.loads(response.json()["result"]["content"][0]["text"])

        def lookup(name):
            return spec if name == "fixture_write" else None

        with patch.object(rMcp, "tool_by_function_name", side_effect=lookup), \
                patch.object(assistant_tools, "tool_by_function_name", side_effect=lookup):
            a, b = await asyncio.gather(initialize(), initialize())
            assert a != b
            first, second = await asyncio.gather(invoke(a), invoke(b))
            assert payload(first)["ok"] and payload(second)["ok"] and writes == ["same", "same"]
            assert payload(await invoke(a))["ok"] and len(writes) == 2
            conflict = payload(await invoke(a, value="changed"))
            assert conflict["code"] == "mcp_request_identity_conflict" and conflict["operation_started"] is False
            assert len(writes) == 2
            assert payload(await invoke(a, "2"))["ok"] and len(writes) == 3

            stable = "fixture-stable-request-one"
            assert payload(await invoke(a, 3, key=stable))["ok"]
            _load_key.cache_clear()
            assert payload(await invoke(b, 98, key=stable))["ok"] and len(writes) == 4
            assert not payload(await invoke(a, 4, key="fixture-original-unknown", value="uncertain"))["ok"]
            uncertain = payload(await invoke(b, 31, key="fixture-original-unknown", value="uncertain"))
            assert uncertain["code"] == "result_uncertain" and writes.count("uncertain") == 1
            invalid_key = await invoke(a, 5, key="x")
            assert invalid_key.json()["error"]["data"]["operation_started"] is False and len(writes) == 5

            assert (await invoke(a, bearer=alternate)).status_code == 404 and len(writes) == 5
            version, nonce, raw_expiry, proof = a.split(".")
            noncanonical = ".".join((version, nonce, "0" + raw_expiry, proof))
            assert (await invoke(noncanonical)).status_code == 404 and len(writes) == 5
            expiry = int(raw_expiry)
            with patch.object(mcp_sessions, "time", SimpleNamespace(time=lambda: expiry)):
                assert (await invoke(a)).status_code == 404 and len(writes) == 5
            assert payload(await invoke("", 90))["ok"]
            assert payload(await invoke("", 90))["ok"] and len(writes) == 6

            oauth_sid = await initialize(grant["access_token"])
            assert payload(await invoke(oauth_sid, value="oauth", bearer=grant["access_token"]))["ok"]
            rotated = mcp_oauth._exchange_refresh({"refresh_token": grant["refresh_token"]}, CLIENT, RESOURCE)
            assert payload(await invoke(oauth_sid, value="oauth", bearer=rotated["access_token"]))["ok"]
            assert writes.count("oauth") == 1
            assert (await invoke(oauth_sid, bearer=token)).status_code == 404
            original = asyncio.create_task(invoke(a, 9, value="pending"))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                pending = payload(await invoke(a, 9, value="pending"))
                assert pending["code"] == "result_uncertain" and writes.count("pending") == 1
            finally:
                release.set()
                assert payload(await original)["ok"]
    print("PASS: concurrent same-credential/same-RPC-ID sessions isolate writes, original request/unknown receipts survive reconnection, key and grant mismatches do not dispatch, legacy stateless replay remains compatible")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mino-mcp-identity-") as directory:
        os.environ.update(MINO_NEXUS_DATA_DIR=directory, MINO_NEXUS_DEV_DATA_DIR=directory,
                          MINO_NEXUS_PUBLIC_URL=RESOURCE.removesuffix("/mcp"))
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db
        assert DB_PATH.parent.resolve() == Path(directory).resolve()
        ensure_db()
        check_oauth()
        asyncio.run(check_mcp())
