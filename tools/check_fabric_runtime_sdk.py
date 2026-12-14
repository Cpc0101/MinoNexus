#!/usr/bin/env python3
from __future__ import annotations

import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

RUNS = "/fabric/runs"


def data(response):
    assert response.status_code == 200, (response.status_code, response.text)
    payload = response.json()
    assert payload["ok"] and payload["code"] == 200, payload
    return payload["data"]


def _seed_run(
    store,
    *,
    run_id: str,
    owner_user_id: str,
    project_id: str,
    app_id: str | None = None,
    env_name: str | None = "test",
    platform: str = "web",
    device_id: str = "web-slot-1",
    account_id: str | None = None,
    status: str = "running",
) -> str:
    token = secrets.token_urlsafe(24)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    payload = {
        "client_request_id": f"req-{run_id}",
        "project_id": project_id,
        "app_id": app_id,
        "env_name": env_name,
        "repo_url": "https://example.test/runtime-sdk.git",
        "revision": "a" * 40,
        "platform": platform,
        "device_id": device_id,
        "cases": ["case_sdk_1"],
        "account_id": account_id,
        "timeout_seconds": 1800,
        "notify_lark": False,
    }
    store.create_run(run_id, owner_user_id, f"digest-{run_id}", token_hash, payload)
    if status != "starting":
        changes = {"status": status}
        if status in {"passed", "failed", "timed_out", "cancelled"}:
            changes["finished_at"] = store.now()
        store.update_run(run_id, expected_status="starting", **changes)
    return token


def exercise(client, actor: dict) -> None:
    from mino_nexus.casework import fabric_run_store as store
    from mino_nexus.loop import fabric_dispatch, fabric_params
    from mino_nexus.resources import otp_resolve, pool_account_store, project_env, project_store

    # 1. Verify build_job_env always includes MINO_RUNTIME_URL.
    env_no_acc = fabric_params.build_job_env(
        "https://nexus.example.test/", "run-env-1", "tok-1", {"account_id": None},
    )
    assert env_no_acc == {
        "MINO_UPLOAD_URL": "https://nexus.example.test/fabric/runs/run-env-1/artifacts",
        "MINO_UPLOAD_TOKEN": "tok-1",
        "MINO_CALLBACK_URL": "https://nexus.example.test/fabric/runs/run-env-1/callback",
        "MINO_RUNTIME_URL": "https://nexus.example.test/fabric/runs/run-env-1/runtime",
    }, env_no_acc
    env_with_acc = fabric_params.build_job_env(
        "https://nexus.example.test", "run-env-2", "tok-2", {"account_id": "acc_pre"},
    )
    assert env_with_acc["MINO_RUNTIME_URL"] == "https://nexus.example.test/fabric/runs/run-env-2/runtime"
    assert env_with_acc["MINO_SECRETS_URL"] == "https://nexus.example.test/fabric/runs/run-env-2/secrets"

    # Set up project, app, environments, and pool accounts.
    owner_uid = str(actor["user_id"])
    project_id = project_store.create_project("runtime-sdk-proj", owner=actor)["id"]
    app_id = project_store.create_app(project_id, name="ShopWeb", platforms="web,android", owner=actor)["id"]

    env_doc = project_store.project_env(project_id)
    for env_row in env_doc["environments"]:
        if env_row["key"] == "pre":
            env_row["secrets"]["otp"]["mode"] = "fixed"
            env_row["secrets"]["otp"]["fixed"] = "654321"
        elif env_row["key"] == "test":
            env_row["secrets"]["otp"]["mode"] = "auto"
            env_row["secrets"]["otp"]["fixed"] = ""
    for policy in env_doc.get("login_policies") or []:
        secrets_map = policy.get("secrets") or {}
        if "pre" in secrets_map:
            secrets_map["pre"]["otp"]["mode"] = "fixed"
            secrets_map["pre"]["otp"]["fixed"] = "654321"
        if "test" in secrets_map:
            secrets_map["test"]["otp"]["mode"] = "auto"
            secrets_map["test"]["otp"]["fixed"] = ""
    project_store.save_project_env(project_id, env_doc)

    # Create accounts via pool_account_store.upsert_one so custom facets (role/tier) are stored cleanly.
    acc_buyer = pool_account_store.upsert_one(project_id, {
        "id": "acc_buyer_1",
        "display_name": "VIP Buyer One",
        "username": "buyer_one",
        "email": "buyer1@example.test",
        "phone": "13800000001",
        "password": "BuyerPassword!1",
        "otp": "112233",
        "envs": ["test", "pre"],
        "app_ids": [app_id],
        "facets": {
            "role": "buyer",
            "tier": "vip",
            "lifecycle": "registered",
            "profile_data": "filled",
            "address": "filled",
            "health": "available",
        },
    })
    assert acc_buyer is not None

    acc_seller = pool_account_store.upsert_one(project_id, {
        "id": "acc_seller_1",
        "display_name": "Merchant Seller One",
        "username": "seller_one",
        "email": "seller1@example.test",
        "phone": "13800000002",
        "password": "SellerPassword!2",
        "otp": "",
        "envs": ["test", "pre"],
        "app_ids": [app_id],
        "note": "Handles buyer disputes",
        "facets": {
            "role": "seller",
            "lifecycle": "registered",
            "health": "available",
        },
    })
    assert acc_seller is not None

    acc_fallback = pool_account_store.upsert_one(project_id, {
        "id": "acc_auditor_1",
        "display_name": "QA Auditor Account",
        "username": "auditor_one",
        "email": "auditor1@example.test",
        "password": "AuditorPassword!3",
        "otp": "",
        "envs": ["test"],
        "app_ids": [app_id],
        "note": "compliance reviewer",
        "facets": {
            "lifecycle": "unregistered",
            "health": "available",
        },
    })
    assert acc_fallback is not None

    # Seed active web run, second web run, mobile run, no-project run, and terminal run.
    tok1 = _seed_run(store, run_id="run-rt-1", owner_user_id=owner_uid, project_id=project_id, app_id=app_id, env_name="test", platform="web")
    tok2 = _seed_run(store, run_id="run-rt-2", owner_user_id=owner_uid, project_id=project_id, app_id=app_id, env_name="pre", platform="web")
    tok_ios = _seed_run(store, run_id="run-rt-ios", owner_user_id=owner_uid, project_id=project_id, app_id=app_id, env_name="test", platform="ios")
    tok_noproj = _seed_run(store, run_id="run-rt-noproj", owner_user_id=owner_uid, project_id="", app_id=None, env_name="test", platform="web")
    tok_term = _seed_run(store, run_id="run-rt-term", owner_user_id=owner_uid, project_id=project_id, app_id=app_id, env_name="test", platform="web", status="passed")

    h1 = {"Authorization": f"Bearer {tok1}"}
    h2 = {"Authorization": f"Bearer {tok2}"}
    h_ios = {"Authorization": f"Bearer {tok_ios}"}
    h_noproj = {"Authorization": f"Bearer {tok_noproj}"}
    h_term = {"Authorization": f"Bearer {tok_term}"}

    # 2. Auth rejection checks (bad/missing token -> 401; terminal run with valid token -> 409; wrong token on terminal -> 401).
    for path, body in (
        ("account/lease", {}),
        ("account/release", {}),
        ("account/otp", {}),
        ("auth/get", {"origin": "https://shop.example.test"}),
        ("auth/save", {"origin": "https://shop.example.test", "storage_state": {"cookies": [], "origins": []}}),
        ("auth/invalidate", {"origin": "https://shop.example.test", "revision": "rev-1"}),
    ):
        assert client.post(f"{RUNS}/run-rt-1/runtime/{path}", json=body).status_code == 401
        assert client.post(f"{RUNS}/run-rt-1/runtime/{path}", json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.post(f"{RUNS}/run-rt-term/runtime/{path}", json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
        term_resp = client.post(f"{RUNS}/run-rt-term/runtime/{path}", json=body, headers=h_term)
        assert term_resp.status_code == 409, (path, term_resp.status_code, term_resp.text)

    # Run without project_id -> 400.
    assert client.post(f"{RUNS}/run-rt-noproj/runtime/account/lease", json={}, headers=h_noproj).status_code == 400

    # Nonexistent explicit account_id -> 404.
    assert client.post(f"{RUNS}/run-rt-1/runtime/account/lease", json={"account_id": "acc_does_not_exist"}, headers=h1).status_code == 404

    # 3. Dynamic lease by role + facets + lifecycle + idempotent reuse + multi-slot concurrent lease.
    lease_buyer_resp = client.post(
        f"{RUNS}/run-rt-1/runtime/account/lease",
        json={"role": "buyer", "facets": {"tier": "vip"}, "lifecycle": "registered", "slot": "buyer"},
        headers=h1,
    )
    assert lease_buyer_resp.headers.get("cache-control") == "no-store"
    buyer = data(lease_buyer_resp)
    assert buyer["account_id"] == "acc_buyer_1"
    assert buyer["slot"] == "buyer"
    assert buyer["project_id"] == project_id
    assert buyer["app_id"] == app_id
    assert buyer["env"] == "test"
    assert buyer["username"] == "buyer_one"
    assert buyer["email"] == "buyer1@example.test"
    assert buyer["phone"] == "13800000001"
    assert buyer["password"] == "BuyerPassword!1"
    assert buyer["otp"] == "112233"
    assert buyer["facets"]["role"] == "buyer"
    assert buyer["lease"]["run_id"] == "run-rt-1"
    assert buyer["lease"]["slot"] == "buyer"
    assert buyer["lease"]["expires_at"]
    assert buyer["reused"] is False

    # Idempotent reuse on same slot returns reused=True.
    buyer_again = data(client.post(
        f"{RUNS}/run-rt-1/runtime/account/lease",
        json={"role": "buyer", "slot": "buyer"},
        headers=h1,
    ))
    assert buyer_again["account_id"] == "acc_buyer_1"
    assert buyer_again["reused"] is True

    # Requesting a different explicit account on an already-bound slot -> 409.
    assert client.post(
        f"{RUNS}/run-rt-1/runtime/account/lease",
        json={"account_id": "acc_seller_1", "slot": "buyer"},
        headers=h1,
    ).status_code == 409

    # Pool exhausted for role="buyer" on another slot (acc_seller_1 has explicit role="seller" so its note mentioning "buyer" MUST NOT match!).
    exhausted_buyer = client.post(
        f"{RUNS}/run-rt-1/runtime/account/lease",
        json={"role": "buyer", "slot": "buyer_2"},
        headers=h1,
    )
    assert exhausted_buyer.status_code == 409, (exhausted_buyer.status_code, exhausted_buyer.text)

    # Multi-slot concurrent lease: lease "seller" in the same run simultaneously!
    seller = data(client.post(
        f"{RUNS}/run-rt-1/runtime/account/lease",
        json={"role": "seller", "slot": "seller"},
        headers=h1,
    ))
    assert seller["account_id"] == "acc_seller_1"
    assert seller["slot"] == "seller"
    assert seller["password"] == "SellerPassword!2"
    assert seller["reused"] is False

    # Role fallback on display_name/note when explicit role facet is missing ("auditor").
    auditor = data(client.post(
        f"{RUNS}/run-rt-1/runtime/account/lease",
        json={"role": "auditor", "lifecycle": "unregistered", "slot": "auditor"},
        headers=h1,
    ))
    assert auditor["account_id"] == "acc_auditor_1"
    assert auditor["reused"] is False

    # Pool completely exhausted for run-rt-2 on env="test" -> 409.
    assert client.post(
        f"{RUNS}/run-rt-2/runtime/account/lease",
        json={"env": "test"},
        headers=h2,
    ).status_code == 409

    # 4. OTP resolution: account fixed, project env fixed, HITL fallback, and Gmail NodeUnavailable -> HITL.
    # (a) Account fixed OTP (acc_buyer_1 has otp="112233").
    otp_buyer_resp = client.post(
        f"{RUNS}/run-rt-1/runtime/account/otp",
        json={"slot": "buyer"},
        headers=h1,
    )
    assert otp_buyer_resp.headers.get("cache-control") == "no-store"
    otp_buyer = data(otp_buyer_resp)
    assert otp_buyer["account_id"] == "acc_buyer_1"
    assert otp_buyer["code"] == "112233"
    assert otp_buyer["source"] == "account"
    assert otp_buyer["requires_human"] is False
    assert "BuyerPassword!1" not in json.dumps(otp_buyer)

    # (b) HITL fallback (acc_seller_1 has no fixed OTP, env="test" has mode="auto" & empty fixed & no gmail inbox).
    otp_seller_hitl = data(client.post(
        f"{RUNS}/run-rt-1/runtime/account/otp",
        json={"slot": "seller"},
        headers=h1,
    ))
    assert otp_seller_hitl["account_id"] == "acc_seller_1"
    assert otp_seller_hitl["code"] == ""
    assert otp_seller_hitl["source"] == "hitl"
    assert otp_seller_hitl["requires_human"] is True
    assert "SellerPassword!2" not in json.dumps(otp_seller_hitl)

    # (c) Project env fixed OTP (env_profile="pre" has otp.fixed="654321").
    otp_seller_pre = data(client.post(
        f"{RUNS}/run-rt-1/runtime/account/otp",
        json={"slot": "seller", "env_profile": "pre"},
        headers=h1,
    ))
    assert otp_seller_pre["account_id"] == "acc_seller_1"
    assert otp_seller_pre["code"] == "654321"
    assert otp_seller_pre["source"] == "fixed"
    assert otp_seller_pre["requires_human"] is False

    # (d) Gmail source with NodeUnavailable degrades cleanly to HTTP 200 structured HITL result.
    with patch.object(otp_resolve, "gmail_inbox_address", return_value="inbox@example.test"):
        otp_gmail_fallback = data(client.post(
            f"{RUNS}/run-rt-1/runtime/account/otp",
            json={"slot": "seller"},
            headers=h1,
        ))
    assert otp_gmail_fallback["account_id"] == "acc_seller_1"
    assert otp_gmail_fallback["code"] == ""
    assert otp_gmail_fallback["source"] == "hitl"
    assert otp_gmail_fallback["requires_human"] is True
    assert "Gmail" in otp_gmail_fallback["hint"]

    # Unleased account OTP rejected -> 409; unknown slot -> 404.
    assert client.post(f"{RUNS}/run-rt-2/runtime/account/otp", json={"account_id": "acc_buyer_1"}, headers=h2).status_code == 409
    assert client.post(f"{RUNS}/run-rt-2/runtime/account/otp", json={"slot": "missing_slot"}, headers=h2).status_code == 404

    # 5. Encrypted Web Auth Snapshots: missing -> save -> get -> invalidate -> get(invalidated) -> save new -> get(available).
    origin_raw = "https://Shop.Example.Test:443/dashboard?tab=1"
    origin_norm = "https://shop.example.test"

    get_missing_resp = client.post(
        f"{RUNS}/run-rt-1/runtime/auth/get",
        json={"slot": "buyer", "origin": origin_raw},
        headers=h1,
    )
    assert get_missing_resp.headers.get("cache-control") == "no-store"
    get_missing = data(get_missing_resp)
    assert get_missing == {
        "state": "missing",
        "account_id": "acc_buyer_1",
        "origin": origin_norm,
        "revision": None,
        "expires_at": None,
    }

    storage_state_v1 = {
        "cookies": [
            {"name": "sid", "value": "cookie-secret-v1", "domain": "shop.example.test", "path": "/"},
        ],
        "origins": [
            {
                "origin": origin_norm,
                "localStorage": [{"name": "access_token", "value": "jwt-v1"}],
            },
        ],
    }
    session_storage_v1 = {origin_norm: {"csrf": "csrf-v1"}}

    # Save with omitted identity_field/identity_value (auto-inferred from account's email!).
    save_v1_resp = client.post(
        f"{RUNS}/run-rt-1/runtime/auth/save",
        json={
            "slot": "buyer",
            "origin": origin_raw,
            "ttl_seconds": 3600,
            "storage_state": storage_state_v1,
            "session_storage": session_storage_v1,
        },
        headers=h1,
    )
    assert save_v1_resp.headers.get("cache-control") == "no-store"
    save_v1 = data(save_v1_resp)
    assert save_v1["state"] == "available"
    assert save_v1["account_id"] == "acc_buyer_1"
    assert save_v1["origin"] == origin_norm
    assert save_v1["revision"]
    assert save_v1["expires_at"] > 0

    # Get cache hit returns decrypted storage_state & session_storage & inferred identity.
    get_v1 = data(client.post(
        f"{RUNS}/run-rt-1/runtime/auth/get",
        json={"slot": "buyer", "origin": origin_norm},
        headers=h1,
    ))
    assert get_v1["state"] == "available"
    assert get_v1["account_id"] == "acc_buyer_1"
    assert get_v1["origin"] == origin_norm
    assert get_v1["revision"] == save_v1["revision"]
    assert get_v1["storage_state"] == storage_state_v1
    assert get_v1["session_storage"] == session_storage_v1
    assert get_v1["identity_field"] == "email"
    assert get_v1["identity_value"] == "buyer1@example.test"

    # Another run cannot read acc_buyer_1's auth snapshot -> 409.
    assert client.post(
        f"{RUNS}/run-rt-2/runtime/auth/get",
        json={"account_id": "acc_buyer_1", "origin": origin_norm},
        headers=h2,
    ).status_code == 409

    # Invalidate v1.
    inv_v1 = data(client.post(
        f"{RUNS}/run-rt-1/runtime/auth/invalidate",
        json={"slot": "buyer", "origin": origin_norm, "revision": save_v1["revision"]},
        headers=h1,
    ))
    assert inv_v1 == {
        "account_id": "acc_buyer_1",
        "origin": origin_norm,
        "invalidated": True,
    }

    # Get after invalidate reports invalidated (no storage_state leaked).
    get_inv = data(client.post(
        f"{RUNS}/run-rt-1/runtime/auth/get",
        json={"slot": "buyer", "origin": origin_norm},
        headers=h1,
    ))
    assert get_inv["state"] == "invalidated"
    assert "storage_state" not in get_inv

    # Save v2 with explicit username identity -> get returns available v2.
    storage_state_v2 = {
        "cookies": [
            {"name": "sid", "value": "cookie-secret-v2", "domain": ".example.test", "path": "/"},
        ],
        "origins": [],
    }
    save_v2 = data(client.post(
        f"{RUNS}/run-rt-1/runtime/auth/save",
        json={
            "slot": "buyer",
            "origin": origin_norm,
            "storage_state": storage_state_v2,
            "session_storage": {origin_norm: {"csrf": "csrf-v2"}},
            "identity_field": "username",
            "identity_value": "buyer_one",
        },
        headers=h1,
    ))
    assert save_v2["revision"] != save_v1["revision"]
    get_v2 = data(client.post(
        f"{RUNS}/run-rt-1/runtime/auth/get",
        json={"slot": "buyer", "origin": origin_norm},
        headers=h1,
    ))
    assert get_v2["state"] == "available"
    assert get_v2["revision"] == save_v2["revision"]
    assert get_v2["storage_state"] == storage_state_v2
    assert get_v2["identity_field"] == "username"
    assert get_v2["identity_value"] == "buyer_one"

    # 6. Normal release vs tainted release.
    # Release another run's account -> 409; release missing account -> 404.
    assert client.post(
        f"{RUNS}/run-rt-2/runtime/account/release",
        json={"account_id": "acc_buyer_1"},
        headers=h2,
    ).status_code == 409
    assert client.post(
        f"{RUNS}/run-rt-2/runtime/account/release",
        json={"account_id": "acc_nonexistent"},
        headers=h2,
    ).status_code == 404

    # Normal release of acc_buyer_1 -> immediately reusable by run-rt-2 (and template_id="tpl_ecommerce" matches it!).
    rel_buyer_resp = client.post(
        f"{RUNS}/run-rt-1/runtime/account/release",
        json={"slot": "buyer", "tainted": False, "reason": "done"},
        headers=h1,
    )
    assert rel_buyer_resp.headers.get("cache-control") == "no-store"
    rel_buyer = data(rel_buyer_resp)
    assert rel_buyer == {
        "account_id": "acc_buyer_1",
        "slot": "buyer",
        "released": True,
        "tainted": False,
        "reason": "done",
    }

    re_leased = data(client.post(
        f"{RUNS}/run-rt-2/runtime/account/lease",
        json={"template_id": "tpl_ecommerce", "env": "pre", "slot": "default"},
        headers=h2,
    ))
    assert re_leased["account_id"] == "acc_buyer_1"
    assert re_leased["env"] == "pre"
    assert re_leased["reused"] is False

    # Release acc_buyer_1 from run-rt-2, then verify iOS platform run is blocked from web auth snapshots (400).
    data(client.post(f"{RUNS}/run-rt-2/runtime/account/release", json={"slot": "default"}, headers=h2))
    ios_acc = data(client.post(
        f"{RUNS}/run-rt-ios/runtime/account/lease",
        json={"account_id": "acc_buyer_1"},
        headers=h_ios,
    ))
    assert ios_acc["account_id"] == "acc_buyer_1"
    assert client.post(
        f"{RUNS}/run-rt-ios/runtime/auth/get",
        json={"origin": origin_norm},
        headers=h_ios,
    ).status_code == 400
    data(client.post(f"{RUNS}/run-rt-ios/runtime/account/release", json={}, headers=h_ios))

    # Pre-leased run.account_id (slot="fabric") is idempotently reused when requesting slot="default".
    fabric_params.acquire_account_lease(
        project_id,
        "acc_buyer_1",
        "run-rt-preleased",
        {"device_id": "web-slot-9", "app_id": app_id, "env_name": "test", "platform": "web"},
        600,
    )
    tok_pre = _seed_run(
        store,
        run_id="run-rt-preleased",
        owner_user_id=owner_uid,
        project_id=project_id,
        app_id=app_id,
        env_name="test",
        platform="web",
        device_id="web-slot-9",
        account_id="acc_buyer_1",
    )
    h_pre = {"Authorization": f"Bearer {tok_pre}"}
    pre_reused = data(client.post(f"{RUNS}/run-rt-preleased/runtime/account/lease", json={}, headers=h_pre))
    assert pre_reused["account_id"] == "acc_buyer_1"
    assert pre_reused["slot"] == "default"
    assert pre_reused["reused"] is True
    assert pre_reused["password"] == "BuyerPassword!1"
    data(client.post(f"{RUNS}/run-rt-preleased/runtime/account/release", json={}, headers=h_pre))

    # Tainted release of acc_seller_1 -> locked=True, health="quarantine", lease cleared, custom facets intact, NEVER leased again!
    taint_resp = data(client.post(
        f"{RUNS}/run-rt-1/runtime/account/release",
        json={"slot": "seller", "tainted": True, "reason": "risk control locked"},
        headers=h1,
    ))
    assert taint_resp == {
        "account_id": "acc_seller_1",
        "slot": "seller",
        "released": True,
        "tainted": True,
        "reason": "risk control locked",
    }

    stored_seller = pool_account_store.get_account(project_id, "acc_seller_1")
    assert stored_seller is not None
    assert stored_seller["locked"] is True
    assert stored_seller["lease"] == {}
    assert stored_seller["facets"]["health"] == "quarantine"
    assert stored_seller["facets"]["role"] == "seller"
    assert "risk control locked" in stored_seller["note"]

    # Subsequent pick_test_accounts and runtime lease MUST NOT pick tainted acc_seller_1.
    picked = project_env.pick_test_accounts(
        project_env.list_test_accounts(project_store.project_env(project_id), project_id=project_id),
        app_id=app_id,
        env="test",
        env_doc=project_store.project_env(project_id),
        project_id=project_id,
    )
    assert all(row["id"] != "acc_seller_1" for row in picked), picked

    assert client.post(
        f"{RUNS}/run-rt-2/runtime/account/lease",
        json={"role": "seller", "env": "test"},
        headers=h2,
    ).status_code == 409
    assert client.post(
        f"{RUNS}/run-rt-2/runtime/account/lease",
        json={"account_id": "acc_seller_1", "env": "test"},
        headers=h2,
    ).status_code == 409

    # Verify facade re-exports exist on fabric_dispatch.
    for symbol in (
        "fabric_runtime",
        "lease_runtime_account",
        "release_runtime_account",
        "resolve_runtime_account_otp",
        "get_runtime_auth_snapshot",
        "save_runtime_auth_snapshot",
        "invalidate_runtime_auth_snapshot",
    ):
        assert hasattr(fabric_dispatch, symbol), f"Missing export: {symbol}"


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="nexus-fabric-runtime-sdk-") as temp:
        os.environ.update(
            MINO_NEXUS_MODE="production",
            MINO_NEXUS_DATA_DIR=temp,
            MINO_NEXUS_DEV_DATA_DIR=temp,
            MINO_ARTIFACT_DIR=str(Path(temp) / "fabric-blobs"),
            MINO_NEXUS_CREDENTIAL_MASTER_KEY=base64.urlsafe_b64encode(b"1" * 32).decode("ascii"),
        )
        for key in (
            "MINO_DATABASE_URL",
            "DATABASE_URL",
            "CCG_FABRIC_URL",
            "CCG_FABRIC_TOKEN",
            "MINO_NEXUS_CREDENTIAL_MASTER_KEY_FILE",
            "MINO_NEXUS_CREDENTIAL_KEYS_JSON",
        ):
            os.environ.pop(key, None)

        from fastapi.testclient import TestClient
        from mino_nexus.app import create_app
        from mino_nexus.core.database import DB_PATH, close_database
        from mino_nexus.platform.auth_store import create_local_user, login

        assert DB_PATH == Path(temp).resolve() / "mino.db"

        create_local_user(username="runtime-owner", password="fixture-test-password", email="owner@example.test")
        actor = login(username="runtime-owner", password="fixture-test-password")

        try:
            with closing(TestClient(create_app())) as client:
                exercise(client, actor)
        finally:
            close_database()
    print("Fabric runtime SDK HTTP API checks passed")


if __name__ == "__main__":
    main()
