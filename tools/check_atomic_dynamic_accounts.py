#!/usr/bin/env python3
"""Kill a disposable Nexus callback process before and after the lease commit."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

OWNER, PROJECT, APP = "owner", "pool", "app"
RUN, SID, NODE = "dynamic", "dynamic-session", "demo"
SN, PACKAGE, SURFACE = "webdemo", "https://example.invalid", "web.app"


def callback(slot, aid, crash=None):
    from mino_nexus.loop import scout_record_tasks, script_callback
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import pool_account_store, scout_record_store
    from mino_nexus.resources.accounts import lease, app_scope

    ctx = SimpleNamespace(run_id=RUN, session_id=SID, case_id="case", sn=SN, project_id=PROJECT,
                          app_id=APP, platform="web", env_profile="test", env_surface=SURFACE,
                          target_package=PACKAGE, leased_accounts=[], leased_account_leases=[],
                          leased_account_by_slot={}, picked_account={}, resource_lease={})
    env = {"channels": [{"id": SURFACE, "app_id": APP, "platform": "web", "kind": "web", "field": "base_url"}],
           "profiles": {"test": {SURFACE: {"base_url": PACKAGE}}}}
    original = pool_account_store.try_claim_account_lease

    def allocate(*args, **kwargs):
        ok = original(*args, **kwargs)
        if ok and crash == "after":
            os._exit(72)
        return ok

    def before_commit(*_):
        # claim_account_in_transaction has already flushed the lease and fences.
        os._exit(71)

    from contextlib import ExitStack
    with ExitStack() as stack, execution_user(OWNER):
        stack.enter_context(patch.object(lease.ps, "require_app",
                                        return_value={"id": APP, "project_id": PROJECT, "platforms": ["web"]}))
        stack.enter_context(patch.object(lease.ps, "project_env", return_value=env))
        stack.enter_context(patch.object(lease, "list_test_accounts", side_effect=lambda *a, **k: pool_account_store.list_accounts(PROJECT)))
        stack.enter_context(patch.object(app_scope, "validate_project_apps"))
        stack.enter_context(patch.object(pool_account_store, "read_leased_account_credentials",
                                        return_value={"password": "fixture", "otp": "123456"}))
        stack.enter_context(patch("mino_nexus.resources.app_automation.package_for_app", return_value=PACKAGE))
        stack.enter_context(patch("mino_nexus.resources.project_env.resolve_surface_for_app", return_value=SURFACE))
        stack.enter_context(patch("mino_nexus.resources.account_data.record_request"))
        stack.enter_context(patch("mino_nexus.runtime.run_context.build_run_context", return_value=ctx))
        if crash == "before":
            stack.enter_context(patch.object(scout_record_store, "persist_resource_request", side_effect=before_commit))
        stack.enter_context(patch.object(pool_account_store, "try_claim_account_lease", side_effect=allocate))
        script_callback.unregister(RUN, SID)
        admission = scout_record_tasks.restore_admission(NODE, SID)
        result = script_callback._account(admission, {"slot": slot, "requirements": {"all": [
            {"facet": "id", "op": "eq", "value": aid}]}})
        assert result["id"] == aid
        return result


def main():
    with tempfile.TemporaryDirectory(prefix="mino-dynamic-crash-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        from mino_nexus.casework import execution_resources, run_store
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.models.execution_resource import ExecutionResource
        from mino_nexus.models.pool_account import PoolAccount
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.resources import scout_record_store

        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        with execution_user(OWNER):
            with session_scope() as db:
                for aid in ("first", "second", "spare"):
                    db.add(PoolAccount(id=aid, project_id=PROJECT, env="test", app_ids=[APP],
                                       phone="15900000001", email=f"{aid}@example.invalid", password="not-readable-fixture"))
            case = run_store.seed_case(RUN, {"case_id": "case", "script_path": "case.py", "platform": "web"}, 0, sn=SN)
            task = run_store.put({"run_id": RUN, "sn": SN, "sns": [SN], "platform": "web", "owner_user_id": OWNER,
                "project_id": PROJECT, "app_id": APP, "env_profile": "test", "status": "running", "cases": [case],
                "device_targets": {SN: {"sn": SN, "node_id": NODE, "platform": "web"}}, "resource_queue": {}})
            with execution_resources.admission(task, case, project_id=PROJECT, package=PACKAGE, platform="web") as req:
                assert execution_resources.claim_without_account(), req
            scout_record_store.register(node_id=NODE, payload={"task_id": RUN, "session_id": SID, "case_id": "case",
                "attempt_id": SID, "sn": SN, "platform": "web", "owner_user_id": OWNER},
                context={"resource_request": req, "app_id": APP, "project_id": PROJECT, "env_profile": "test",
                         "env_surface": SURFACE, "package": PACKAGE})
            base = dict(req["resource_epochs"])

            def state():
                request = scout_record_store.get(SID)["context"]["resource_request"]
                with session_scope() as db:
                    rows = db.query(ExecutionResource).filter_by(attempt_id=req["attempt_id"]).all()
                    assert {r.resource_key: r.epoch for r in rows} == request["resource_epochs"]
                    leases = {a.id: dict(a.lease or {}) for a in db.query(PoolAccount).filter_by(project_id=PROJECT)}
                return request, leases

            def crash_at(phase, code):
                child = subprocess.run([sys.executable, "-B", __file__, phase, root], capture_output=True,
                                       text=True, timeout=35, check=False)
                assert child.returncode == code, child.stdout + child.stderr

            crash_at("before", 71)
            rolled_back, leases = state()
            assert rolled_back["resource_epochs"] == base and not any(leases.values()), leases
            crash_at("after", 72)
            committed, leases = state()
            assert {**base, f"account:{PROJECT}:first": 1} == committed["resource_epochs"]
            first = leases["first"]
            assert first["slot"] == "buyer" and not leases["spare"] and not leases["second"]
            callback("buyer", "first")  # Cold restoration returns the committed identity without rewriting the lease.
            recovered, leases = state()
            assert committed == recovered
            assert all(first[key] == leases["first"][key] for key in ("run_id", "session_id", "case_id", "slot", "sn"))
            assert not leases["spare"] and not leases["second"]
            callback("seller", "second")
            final, leases = state()
            assert final["resource_epochs"] == {**committed["resource_epochs"], f"account:{PROJECT}:second": 1}
            assert leases["second"]["slot"] == "seller" and not leases["spare"]
            assert execution_resources.renew(req)
            print("PASS: process death rolls back staged lease and epochs; lost response restores the same slot; next slot retains both fences")


if __name__ == "__main__":
    if len(sys.argv) == 3:
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH
        assert DB_PATH.resolve().parent == Path(sys.argv[2]).resolve()
        callback("buyer", "first", crash=sys.argv[1])
        raise AssertionError("crash point not reached")
    main()
