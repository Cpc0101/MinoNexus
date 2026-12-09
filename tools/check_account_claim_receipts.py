#!/usr/bin/env python3
"""Disposable claim regression; --scout-root additionally checks the paired transport."""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import ExitStack
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def expect(fn, code):
    try:
        fn()
    except Exception as exc:
        actual = str(getattr(exc, "reason_code", "") or exc)
        assert actual == code, (actual, code)
        return exc
    raise AssertionError("expected " + code)


def seed():
    import mino_nexus.startup
    from mino_nexus.casework import execution_resources, run_store
    from mino_nexus.core.database import ensure_db, session_scope
    from mino_nexus.models.pool_account import PoolAccount
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import scout_record_store
    ensure_db()
    with execution_user("owner"):
        with session_scope() as db:
            for aid in ("first", "second", "spare"):
                db.add(PoolAccount(id=aid, project_id="pool", env="test", app_ids=["app"],
                                   phone="15900000001", email=aid + "@example.invalid", password="fixture-only"))
        case = run_store.seed_case("dynamic", {"case_id": "case", "script_path": "case.py", "platform": "web"}, 0, sn="webdemo")
        task = run_store.put({"run_id": "dynamic", "sn": "webdemo", "sns": ["webdemo"], "platform": "web", "owner_user_id": "owner",
            "project_id": "pool", "app_id": "app", "env_profile": "test", "status": "running", "cases": [case],
            "device_targets": {"webdemo": {"sn": "webdemo", "node_id": "demo", "platform": "web"}}, "resource_queue": {}})
        with execution_resources.admission(task, case, project_id="pool", package="https://example.invalid", platform="web") as req:
            assert execution_resources.claim_without_account()
        scout_record_store.register(node_id="demo", payload={"task_id": "dynamic", "session_id": "dynamic-session", "case_id": "case",
            "attempt_id": "dynamic-session", "sn": "webdemo", "platform": "web", "owner_user_id": "owner"},
            context={"resource_request": req, "app_id": "app", "project_id": "pool", "env_profile": "test",
                     "env_surface": "web.app", "package": "https://example.invalid"})


def identity():
    return {"claim_request_id": "claim-original", "outer_request_id": "outer-original", "claim_ordinal": 1}


def actual_callback(crash=None):
    import check_atomic_dynamic_accounts as fixture
    from mino_nexus.loop import script_callback
    original = script_callback._account
    with patch.object(script_callback, "_account", side_effect=lambda admission, params: original(admission, {**params, **identity()})):
        return fixture.callback("buyer", "first", crash=crash)


def state():
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.pool_account import PoolAccount
    with session_scope() as db:
        return {row.id: dict(row.lease or {}) for row in db.query(PoolAccount).all()}


def crash_checks(root, scout):
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import account_claim_receipts as receipts
    for phase, expected in (("before", 71),):
        proc = subprocess.run([sys.executable, "-B", __file__, "--scout-root", scout, "--crash", phase],
                              capture_output=True, text=True, timeout=40)
        assert proc.returncode == expected, proc.stdout + proc.stderr
    with execution_user("owner"):
        receipt = receipts.read_owned("dynamic-session", "claim-original")
        assert receipt["outcome"] == "unknown" and not any(state().values())
        expect(actual_callback, "account_claim_reconcile_required")
    print("PASS precommit process death: no allocation; durable unknown cannot replay")


def lost_checks(scout):
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import account_claim_receipts as receipts
    proc = subprocess.run([sys.executable, "-B", __file__, "--scout-root", scout, "--crash", "after"],
                          capture_output=True, text=True, timeout=40)
    assert proc.returncode == 72, proc.stdout + proc.stderr
    with execution_user("owner"):
        receipt = receipts.read_owned("dynamic-session", "claim-original")
        assert receipt["outcome"] == "allocated" and receipt["current_lease_matches"] is True
        assert receipt["lease_owner"]["session_id"] == "dynamic-session"
        expect(actual_callback, "account_claim_reconcile_required")
        assert not state()["spare"]
        close_checks(receipt)
    print("PASS committed response loss: exact original allocation survives process death and close")


def close_checks(receipt):
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.models.pool_account import PoolAccount
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import account_claim_receipts as receipts
    with session_scope() as db:
        row = db.get(ScoutRecord, "dynamic-session")
        row.status, row.cancel_requested = "cancelled", True
        db.get(PoolAccount, "first").lease = {"run_id": "other-run", "session_id": "other-session"}
    read = receipts.read_owned("dynamic-session", receipt["claim_request_id"])
    assert read["outcome"] == "allocated" and read["current_lease_matches"] is False
    assert read["lease_owner"] == receipt["lease_owner"]
    expect(lambda: receipts.confirm_existing("dynamic-session", receipt["claim_request_id"], "first"), "account_claim_execution_ended")
    from mino_nexus.api.rCaseRunner import account_claim_receipt
    assert account_claim_receipt("dynamic-session", receipt["claim_request_id"], _sess={})["data"] == read
    from contextvars import Context
    from mino_nexus.core import protocol as P
    from mino_nexus.loop.script_callback import handle
    from mino_nexus.resources.node_registry import get_registry
    req = P.Execute(run_id="dynamic", step_idx=-1, sn="webdemo", capability_id="script.callback",
                    params={"op": "account_claim_get", "session_id": "dynamic-session", "claim_request_id": receipt["claim_request_id"]})
    with patch.object(get_registry(), "get_node", return_value=SimpleNamespace(owner_user_id="owner")):
        assert Context().run(handle, "demo", req).data == read
    with patch.object(get_registry(), "get_node", return_value=SimpleNamespace(owner_user_id="stranger")):
        assert Context().run(handle, "demo", req).error == "account_claim_scope_mismatch"
    assert not any(key in json.dumps(read) for key in ("fixture-only", "password", "otp"))
    assert receipts.read_owned("dynamic-session", "historical-no-inner-id")["recorded"] is False
    from contextvars import Context
    def stranger():
        with execution_user("stranger"):
            expect(lambda: receipts.read_owned("dynamic-session", receipt["claim_request_id"]), "account_claim_scope_mismatch")
            from fastapi import HTTPException
            try:
                account_claim_receipt("dynamic-session", receipt["claim_request_id"], _sess={})
            except HTTPException as exc:
                assert exc.status_code == 404
            else:
                raise AssertionError("cross-owner HTTP read accepted")
    Context().run(stranger)
    expect(lambda: receipts.read("dynamic-session", "other-node", "dynamic", receipt["claim_request_id"]), "account_claim_scope_mismatch")


def bridge_checks(root, legacy_nexus="", legacy_scout=""):
    from mino_nexus.core import protocol as NP
    from mino_nexus.core.database import session_scope
    from mino_nexus.loop import script_callback as server
    from mino_nexus.models.pool_account import PoolAccount
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import account_claim_receipts as receipts
    from mino_scout.server_comm import callbacks, nexus_link, protocol as SP
    from mino_scout.runtime.script_exec import ScriptAbort
    from mino_scout.runtime.records import RecordStore, Recorder

    record_store = RecordStore(Path(root) / "scout-records")
    record_store.create("dynamic", "dynamic-session", {}, "fixture")
    recorder = Recorder(record_store, "dynamic", "dynamic-session")
    admission = SimpleNamespace(session_id="dynamic-session", run_id="dynamic", node_id="demo", owner_user_id="owner", lock=threading.Lock())
    calls, captured = [], []
    def load(name, path):
        import importlib.util
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    old_server = load("claim_baseline_nexus", Path(legacy_nexus) / "mino_nexus/loop/script_callback.py") if legacy_nexus else None
    old_callbacks = load("claim_baseline_scout", Path(legacy_scout) / "mino_scout/server_comm/callbacks.py") if legacy_scout else None
    entered, release = threading.Event(), threading.Event()
    delayed = [False]
    legacy = [False]

    def service(_admission, params):
        calls.append(params.get("claim_request_id", "legacy-no-inner-id"))
        if delayed[0]:
            entered.set()
            assert release.wait(5)
        with session_scope() as db:
            from sqlalchemy import text
            db.execute(text("BEGIN IMMEDIATE"))
            row = db.get(ScoutRecord, "dynamic-session")
            account = db.get(PoolAccount, "first" if params["slot"] == "buyer" else "second")
            lease = {"run_id": "dynamic", "session_id": "dynamic-session", "case_id": "case", "sn": "webdemo", "slot": params["slot"]}
            account.lease = lease
            receipts.allocated(row, account.id, lease)
        return {"id": "first" if params["slot"] == "buyer" else "second", "slot": params["slot"]}

    def execute(request, target=server):
        captured.append(json.loads(json.dumps(asdict(request))))
        with execution_user("owner"):
            result = target.handle("demo", NP.Execute(**captured[-1]))
        return SP.Result(**asdict(result))

    pool = ThreadPoolExecutor(max_workers=2)
    pending = []
    def ask(request, timeout):
        if legacy[0] and old_server is not None:
            return execute(request, old_server)
        if legacy[0]:
            captured.append(asdict(request))
            return SP.Result(run_id=request.run_id, step_idx=request.step_idx, status="pass", data={"id": "first", "slot": request.params["slot"]})
        if delayed[0]:
            future = pool.submit(execute, request)
            pending.append(future)
            try:
                return future.result(timeout=0.025)
            except FutureTimeout:
                raise nexus_link.NexusCallbackError("nexus_timeout") from None
        return execute(request)

    case = SimpleNamespace(session_id="dynamic-session", run_id="dynamic", core=SimpleNamespace(node_id="demo", nexus_call=ask),
        _debug_request_id="outer", _source_snapshot={}, data=SimpleNamespace(inputs={}), _guard=lambda: None,
        _recorder=recorder, _sn="webdemo", _platform="web")
    case._callback = lambda capability, params, timeout: nexus_link.call(case, capability, params, timeout)
    with ExitStack() as stack:
        stack.enter_context(patch.object(server, "_require", return_value=admission))
        stack.enter_context(patch.object(server, "_account_once", side_effect=service))
        if old_server is not None:
            stack.enter_context(patch.object(old_server, "_require", return_value=admission))
            stack.enter_context(patch.object(old_server, "_account_impl", side_effect=service))
        with patch.object(recorder, "append", side_effect=OSError("fixture append failure")):
            expect(lambda: callbacks.account(case, slot="not-submitted"), "fixture append failure")
        assert not captured and not calls
        case._account_claim_sequence = 0
        first = callbacks.account(case, slot="buyer")
        assert first.claim_receipt_supported is True
        second = callbacks.account(case, slot="buyer")
        assert second.claim_request_id != first.claim_request_id
        assert captured[0]["params"]["outer_request_id"] == captured[1]["params"]["outer_request_id"] == "outer"
        assert [c["params"]["claim_ordinal"] for c in captured] == [1, 2]
        assert len(calls) == 2
        before = len(calls)
        duplicate = SP.Execute(**captured[0])
        assert execute(duplicate).error == "account_claim_reconcile_required"
        duplicate.params["requirements"] = {"all": [{"facet": "role", "op": "eq", "value": "changed"}]}
        assert execute(duplicate).error == "account_claim_identity_conflict"
        assert len(calls) == before
        if old_callbacks is not None:
            old_result = old_callbacks.account(case, slot="buyer")
            assert old_result.id == "first" and "claim_request_id" not in captured[-1]["params"]
            assert calls[-1] == "legacy-no-inner-id"
        delayed[0] = True
        error = expect(lambda: callbacks.account(case, slot="late"), "nexus_timeout")
        assert entered.is_set()
        original = error.details["nexus_error"]["claim_request_id"]
        assert original == captured[-1]["params"]["claim_request_id"]
        # A reconstructed SDK object still reads the original unresolved local slot.
        restored = SimpleNamespace(**vars(case))
        restored._debug_request_id = "new-outer"
        count = len(captured)
        expect(lambda: callbacks.account(restored, slot="late"), "account_claim_reconcile_required")
        assert len(captured) == count
        with execution_user("owner"):
            params = {**captured[-1]["params"], "claim_request_id": "different-claim"}
            expect(lambda: receipts.begin("dynamic-session", "demo", "dynamic", "different-claim", params), "account_claim_unresolved")
        # A duplicate from a reconnected transport never enters the allocator.
        repeat = pool.submit(execute, SP.Execute(**captured[-1]))
        release.set()
        assert pending[-1].result(timeout=5).status == SP.EventStatus.PASS
        assert repeat.result(timeout=5).error == "account_claim_reconcile_required"
        delayed[0] = False
        with execution_user("owner"):
            late = receipts.read_owned("dynamic-session", original)
            assert late["outcome"] == "allocated" and late["outer_request_id"] == "outer"
            assert not state()["spare"]
        # New Scout / old Nexus: no server receipt is claimed, and loss still fences locally.
        legacy[0] = True
        result = callbacks.account(case, slot="legacy")
        assert result.claim_receipt_supported is False
        def lost(request, timeout):
            if old_server is not None:
                execute(request, old_server)
            raise nexus_link.NexusCallbackError("nexus_disconnected")
        case.core.nexus_call = lost
        expect(lambda: callbacks.account(case, slot="old-server-lost"), "nexus_disconnected")
        expect(lambda: callbacks.account(case, slot="old-server-lost"), "account_claim_reconcile_required")
    pool.shutdown(wait=True)
    print("PASS cross-end: multiple claims/outer, duplicate/conflict, concurrent duplicate, timeout/late allocation, reconstructed slot fence, old Nexus compatibility")



def close_before_checks():
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import pool_account_store, account_claim_receipts as receipts
    entered, release = threading.Event(), threading.Event()
    original = pool_account_store.try_claim_account_lease
    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)
    with patch.object(pool_account_store, "try_claim_account_lease", side_effect=paused), ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(actual_callback)
        assert entered.wait(5)
        with execution_user("owner"), session_scope() as db:
            row = db.get(ScoutRecord, "dynamic-session")
            row.status, row.cancel_requested = "cancelled", True
        release.set()
        expect(lambda: future.result(timeout=5), "resource_attempt_mismatch")
    with execution_user("owner"):
        result = receipts.read_owned("dynamic-session", "claim-original")
        assert result["outcome"] == "unknown" and not any(state().values())
    print("PASS close before allocation: late worker cannot claim an account after the original receipt closes")

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scout-root", default="", help="Paired Scout checkout enables cross-end checks")
    parser.add_argument("--legacy-nexus-root", default="")
    parser.add_argument("--legacy-scout-root", default="")
    parser.add_argument("--scenario", choices=["before", "after", "bridge", "close-before"])
    parser.add_argument("--crash", choices=["before", "after"])
    args = parser.parse_args()
    if args.scout_root:
        sys.path.insert(0, str(Path(args.scout_root).resolve()))
    if args.crash or args.scenario:
        root = Path(os.environ.get("MINO_NEXUS_DATA_DIR", "")).resolve()
        assert root.name.startswith("mino-claim-") and root.parent == Path(tempfile.gettempdir()).resolve(), "disposable fixture root required"
    if args.crash:
        import mino_nexus.startup
        actual_callback(args.crash)
        raise AssertionError("crash not reached")
    if args.scenario:
        root = os.environ["MINO_NEXUS_DATA_DIR"]
        seed()
        {"before": lambda: crash_checks(root, args.scout_root), "after": lambda: lost_checks(args.scout_root),
         "bridge": lambda: bridge_checks(root, args.legacy_nexus_root, args.legacy_scout_root), "close-before": close_before_checks}[args.scenario]()
        return
    scenarios = ["before", "after", "close-before"] + (["bridge"] if args.scout_root else [])
    for scenario in scenarios:
        with tempfile.TemporaryDirectory(prefix="mino-claim-" + scenario + "-") as root:
            env = {**os.environ, "MINO_NEXUS_DATA_DIR": root, "MINO_NEXUS_DEV_DATA_DIR": root}
            child = subprocess.run([sys.executable, "-B", __file__, "--scout-root", args.scout_root, "--scenario", scenario, "--legacy-nexus-root", args.legacy_nexus_root, "--legacy-scout-root", args.legacy_scout_root],
                                   env=env, capture_output=True, text=True, timeout=90)
            print(child.stdout, end="")
            if child.returncode:
                raise RuntimeError(child.stderr)
    print("PASS all disposable account-claim regressions; no production service, UI or database accessed")


if __name__ == "__main__":
    main()
