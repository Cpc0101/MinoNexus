#!/usr/bin/env python3
"""Exercise startup recovery via the ASGI lifecycle against a disposable data root."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from time import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def check_revalidation(owner):
    from mino_nexus.api.ws import node as node_ws
    from mino_nexus.casework import run_store
    from mino_nexus.core import protocol as P
    from mino_nexus.core.database import session_scope
    from mino_nexus.loop import script_callback
    from mino_nexus.models.execution_resource import ExecutionResource
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import node_registry, scout_record_store as records

    node_id, task, session, sn = "lease-node", "lease-task", "lease-session", "lease-sn"
    process, generation, resource_attempt = "same-process", "reconnected", "lease-resource-attempt"
    case = run_store.seed_case(task, {"case_id": "C1"}, 0, sn=sn)
    unit, device_key = case["execution_unit_id"], f"device:{sn}"
    case.update(status="running", report_run_id=session)
    payload = dict(task_id=task, run_id=task, session_id=session, attempt_id=session,
                   owner_user_id=owner, case_id="C1", sn=sn, platform="android", execution_unit_id=unit)
    resource_request = dict(attempt_id=resource_attempt, run_id=task, owner=owner,
        project_id="fixture-project", case_id="C1", sn=sn, execution_unit_id=unit,
        package="fixture", env="test", resource_epochs={device_key: 4})
    with execution_user(owner):
        run_store.put({"run_id": task, "owner_user_id": owner, "status": "running", "sn": sn,
                       "sns": [sn], "platform": "android", "cases": [case]})
        records.register(node_id=node_id, payload=payload, context={"resource_request": resource_request})
        with session_scope() as db:
            db.add(ExecutionResource(resource_key=device_key, project_id="fixture-project", owner_user_id=owner,
                run_id=task, execution_unit_id=unit, attempt_id=resource_attempt, sn=sn,
                epoch=4, state="held", expires_at=time() + 10))

    class Socket:
        async def send_text(self, raw):
            self.result = P.loads(json.loads(raw)).payload

    async def round_trips():
        conn = node_ws.NodeConnection(Socket())
        conn.node_id = node_id
        registry = node_registry.NodeRegistry()
        live = node_registry.NodeSession(node_id=node_id, owner_user_id=owner, send=conn.request,
            node_connection_generation=generation, scout_process_generation=process)
        registry._nodes[node_id] = live
        registry._owner[sn] = node_id
        admission = script_callback.ScriptAdmission(task, session, "C1", sn, node_id,
            "fixture-project", "", "", owner, "android", {}, None, None)
        script_callback.register(admission)
        params = dict(op="revalidate", task_id=task, session_id=session, attempt_id=session, case_id="C1",
                      node_id=node_id, owner_user_id=owner, node_connection_generation=generation)

        async def call(**overrides):
            env = P.Envelope(type=P.MsgType.EXECUTE, msg_id="lease", ts="", payload=P.Execute(run_id=task,
                step_idx=-1, sn=sn, capability_id="script.lease", params={**params, **overrides}))
            await conn._dispatch_inbound(env, conn._binding(live))
            return conn.ws.result

        try:
            with patch.object(node_registry, "get_registry", return_value=registry), \
                    patch.object(node_ws, "get_registry", return_value=registry):
                assert (await call()).error == "lease_revalidation_receipt_unconfirmed"
                with execution_user(owner):
                    records.receive(node_id, {**payload, "node_id": node_id, "summary_version": 1,
                        "status": "running", "execution_started": "yes", "scout_process_generation": process})
                assert (await call(node_connection_generation="retired")).error == "lease_revalidation_scope_mismatch"
                binding_key = "revalidation_resource_binding"
                with session_scope() as db:
                    receipt = db.get(ScoutRecord, session)
                    original_context = receipt.context
                    old_expiry = db.get(ExecutionResource, device_key).expires_at
                    receipt.context = {k: v for k, v in original_context.items() if k != binding_key}
                assert (await call()).error == "lease_revalidation_resources_unconfirmed"
                with session_scope() as db:
                    receipt = db.get(ScoutRecord, session)
                    assert binding_key not in receipt.context
                    assert db.get(ExecutionResource, device_key).expires_at == old_expiry
                    receipt.context = original_context
                passed = await call()
                assert passed.status == P.EventStatus.PASS
                assert passed.data["contract"] == "script.lease.revalidation.v1"
                assert passed.data["node_connection_generation"] == generation and passed.data["occupied"] is True
                assert passed.data["attempt_id"] == session and len(passed.data["resource_epoch_digest"]) == 64
                with session_scope() as db:
                    resource = db.get(ExecutionResource, device_key)
                    assert resource.expires_at > time() + 30
                    receipt = db.get(ScoutRecord, session)
                    original_context = receipt.context
                    replaced_attempt = "other-resource-attempt"
                    receipt.context = {**original_context, "resource_request": {
                        **resource_request, "attempt_id": replaced_attempt}}
                    resource.attempt_id = replaced_attempt
                assert (await call()).error == "lease_revalidation_resources_unconfirmed"
                with session_scope() as db:
                    db.get(ScoutRecord, session).context = original_context
                    resource = db.get(ExecutionResource, device_key)
                    resource.attempt_id = resource_attempt
                    resource.epoch += 1
                assert (await call()).error == "lease_revalidation_resources_unconfirmed"
                with session_scope() as db:
                    db.get(ScoutRecord, session).cancel_requested = True
                assert (await call()).error == "lease_revalidation_receipt_unconfirmed"
        finally:
            script_callback.unregister(task, session)

    asyncio.run(round_trips())
    print("PASS: only authenticated same-process revalidation with original receipt/current lease epochs returns the write-fence ACK")


def check(root):
    from fastapi.testclient import TestClient
    from mino_nexus.app import app
    from mino_nexus.assistant import agent_tasks, assistant_receipts, store
    from mino_nexus.casework import run_store
    from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
    from mino_nexus.core.platform_runtime import file_lock
    from mino_nexus.loop.run_reconciler import RunReconciler
    from mino_nexus.models.execution_resource import ExecutionResource
    from mino_nexus.models.mcp_oauth import OauthToken
    from mino_nexus.platform import mcp_oauth
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import run_reconciliation as queue, scout_record_store as records

    assert DB_PATH.resolve().parent == Path(root).resolve()
    ensure_db()
    owner, run_id, node_id = "fixture-owner", "fixture-run", "fixture-node"
    sn, session_id = "fixture-device", "fixture-attempt"
    with execution_user(owner):
        case = run_store.seed_case(run_id, {"case_id": "C1"}, 0, sn=sn)
        case.update(status="running", report_run_id=session_id)
        run_store.put({"run_id": run_id, "owner_user_id": owner, "status": "running",
            "sn": sn, "sns": [sn], "platform": "android", "durable_reconciliation": True, "cases": [case]})
        attempt = records.register(node_id=node_id, payload={
            "run_id": run_id, "task_id": run_id, "session_id": session_id, "attempt_id": session_id,
            "owner_user_id": owner, "case_id": "C1", "sn": sn, "platform": "android",
            "execution_unit_id": case["execution_unit_id"],
        }, context={})
        assert attempt["session_id"] == session_id
        stale = run_store.get(run_id)
        run_store.patch_case(run_id, "C1", target_sn=sn, record_source="scout",
                             session_id=session_id, attempt_id=session_id, summary_version=2,
                             resource_isolated=True)
        assert run_store.put(stale)["cases"][0]["summary_version"] == 2
        with patch.object(queue, "ensure_in_transaction", side_effect=RuntimeError("fixture rollback")):
            try:
                run_store.cancel_run(run_id)
            except RuntimeError as exc:
                assert str(exc) == "fixture rollback"
            else:
                raise AssertionError("Expected the fixture transaction to roll back")
        assert not run_store.cancel_requested(run_id) and not records.get(session_id)["cancel_requested"]
        assert run_store.cancel_run(run_id)["pending"]
        assert run_store.get(run_id)["cancel_requested"] and records.get(session_id)["cancel_requested"]
        assert run_store.get(run_id)["cases"][0]["resource_isolated"]
        assert run_store.task_is_live(run_store.finish(run_id)), "An unfinished Scout attempt was terminalized"
        claim = queue.claim(task_id=run_id)
        assert claim and queue.current(claim)
        with session_scope() as db:
            db.add(ExecutionResource(resource_key=f"device:{sn}", project_id="fixture-project", owner_user_id=owner,
                run_id=run_id, execution_unit_id=case["execution_unit_id"], attempt_id=session_id,
                sn=sn, epoch=3, state="isolated", expires_at=0))
        no_effect = assistant_receipts.acquire("without-effect", kind="tool")
        unknown = assistant_receipts.acquire("with-uncertain-effect", kind="tool")
        assert no_effect and unknown
        assistant_receipts.mark_side_effect("with-uncertain-effect", unknown)

    agent_tasks.create(owner, "fixture-board", "Nexus restart fixture", source="tool_call")
    agent_tasks.tool_begin(owner, "fixture-board", "interrupted-call", "fixture-tool", "fixture")
    state = agent_tasks.get(owner, "fixture-board")
    assert agent_tasks.mutate(owner, "fixture-board", "heartbeat", {})["revision"] == state["revision"]

    # Hold the scheduler at its startup boundary to read the committed recovery
    # state before the first worker pulse; no socket or target is created.
    with patch.object(RunReconciler, "start", lambda self: self), TestClient(app):
        try:
            with file_lock(Path(root) / ".nexus-server.lock", blocking=False):
                raise AssertionError("Startup did not hold the data directory lock")
        except BlockingIOError:
            pass
        with execution_user(owner):
            assert not queue.current(claim)
            next_claim = queue.claim(task_id=run_id)
            assert next_claim and next_claim["claim_token"] != claim["claim_token"]
            assert not queue.finish(claim)
            assert run_store.get(run_id)["cancel_requested"] and records.get(session_id)["cancel_requested"]
            with session_scope() as db:
                holding = db.get(ExecutionResource, f"device:{sn}")
                assert (holding.state, holding.epoch, holding.attempt_id) == ("isolated", 3, session_id)
            assert assistant_receipts.acquire("without-effect", kind="tool")
            assert not assistant_receipts.acquire("with-uncertain-effect", kind="tool")
            assert assistant_receipts.get("with-uncertain-effect") == {
                "state": "uncertain", "data": {}, "side_effects": True}
        board = agent_tasks.get(owner, "fixture-board")
        assert not board["active_calls"]
        receipts = agent_tasks.events(owner, "fixture-board")["items"]
        assert any(x.get("call_id") == "interrupted-call" and x.get("outcome_unknown") for x in receipts)
        ended = agent_tasks.mutate(owner, "fixture-board", "event", {
            "event_id": "fixture-finish", "status": "failed", "summary": "Nexus restarted during call"})
        assert ended["reported_status"] == "failed"
    print("PASS: exclusive startup, stale coordinator fencing, audited orphan calls, original cancel/attempt/isolation retained, no uncertain receipt replay")

    now = int(time())
    access_token = "mino_oat_fixture"
    resource = "https://fixture.invalid/mcp"
    with session_scope() as db:
        db.add(OauthToken(user_id=owner, family_id="fixture-family", kind="access",
            token_hash=mcp_oauth._hash(access_token), expires_at=now + 3600, resource=resource))
    personal = store.create_mcp_token(owner, "Fixture")
    for _ in range(3):
        assert store.resolve_mcp_token(personal["token"]) == owner
        assert mcp_oauth.resolve_access_token(access_token, resource) == owner
    assert not store.list_mcp_tokens(owner)[0]["last_used_at"]
    with session_scope() as db:
        assert db.query(OauthToken).filter_by(family_id="fixture-family").one().last_used_at == 0
    store.flush_token_usage()
    mcp_oauth.flush_token_usage()
    assert store.list_mcp_tokens(owner)[0]["last_used_at"] >= now
    with session_scope() as db:
        assert db.query(OauthToken).filter_by(family_id="fixture-family").one().last_used_at >= now
    assert store.revoke_mcp_token(owner, personal["id"])
    assert store.resolve_mcp_token(personal["token"]) is None
    print("PASS: manual/OAuth validation remains read-only with coalesced audit writeback and immediate revocation")
    check_revalidation(owner)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mino-restart-recovery-") as directory:
        os.environ.update(MINO_NEXUS_DATA_DIR=directory, MINO_NEXUS_DEV_DATA_DIR=directory, MINO_NEXUS_MDNS="0")
        check(directory)
