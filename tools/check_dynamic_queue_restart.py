#!/usr/bin/env python3
"""Crash and cold-start a disposable Nexus queue before dispatch and after a lost ACK."""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

OWNER, PROJECT, APP, NODE, PACKAGE = "owner", "pool", "app", "scout", "demo.package"
STORE, REVISION = "a" * 32, "b" * 40


def wait_until(check, seconds=12):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        result = check()
        if result:
            return result
        time.sleep(.03)
    raise AssertionError("condition did not become true")


def setup(root):
    os.environ.update(MINO_NEXUS_DATA_DIR=str(root), MINO_NEXUS_DEV_DATA_DIR=str(root))
    import mino_nexus.startup
    from mino_nexus.core.database import DB_PATH, ensure_db
    assert DB_PATH.resolve().parent == root.resolve()
    ensure_db()


@contextmanager
def fixture():
    from mino_nexus.core import protocol as P
    from mino_nexus.casework import run_store
    from mino_nexus.loop import case_exec, scout_record_tasks
    def scout():
        return SimpleNamespace(node_id=NODE, owner_user_id=OWNER, alive=True, send=True, record_api_version=1,
            devices={"A": object(), "B": object()}, runtime_capabilities=[{"id": "case.execution", "contract_version": 1,
                "features": [P.SCRIPT_STORE_FEATURE, P.SCRIPT_DYNAMIC_ACCOUNT_FEATURE]}])
    connection = SimpleNamespace(node=scout(), replace=scout)
    registry = SimpleNamespace(resolve=lambda sn: (connection.node, ""),
                               get_node=lambda node_id: connection.node if node_id == NODE else None)

    def dispatch(*, run_id, case, sn, **kwargs):
        doc = run_store.get(run_id)
        return scout_record_tasks.dispatch(run_id=run_id, case=case, sn=sn, app_id=APP, package=PACKAGE,
            provider_id="", platform="android", project_id=PROJECT, repo={"url": "https://example.invalid/tests.git"},
            doc=doc, ctx=SimpleNamespace(env_profile="test", env_surface=""), node=connection.node)

    with ExitStack() as stack:
        for mocked in (
            patch("mino_nexus.resources.node_registry.get_registry", return_value=registry),
            patch("mino_nexus.resources.access_scope.node_owner_id", return_value=OWNER),
            patch("mino_nexus.resources.project_store.require_app", return_value={"project_id": PROJECT}),
            patch("mino_nexus.resources.project_store.project_env", return_value={}),
            patch("mino_nexus.casework.script_workspace.get_repo", return_value={}),
            patch("mino_nexus.resources.case_resource_claim.ensure_resource_key_on_case"),
            patch("mino_nexus.resources.case_resource_claim.preflight_device_app_gap", return_value=[]),
            patch("mino_nexus.resources.resource_preflight.run_start_resource_blockers", return_value=[]),
            patch("mino_nexus.loop.script_dispatch.dispatch_script_case", side_effect=dispatch),
            patch.object(case_exec, "release_devices_for_run"),
            patch.object(case_exec, "persist_run_finish"),
            patch.object(case_exec, "emit_testing_task"),
            patch("mino_nexus.loop.observe.persist_run_finish.persist_run_finish"),
            patch("mino_nexus.loop.observe.agent_stream.emit_testing_task"),
        ):
            stack.enter_context(mocked)
        yield connection


def seed(root, preclaim=False):
    from mino_nexus.casework import bundle_resources, execution_resources, run_store
    from mino_nexus.core import protocol as P
    from mino_nexus.core.database import session_scope
    from mino_nexus.loop import scout_record_tasks
    from mino_nexus.models.pool_account import PoolAccount, PoolAccountFacet
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import pool_account_store, scout_record_store as records
    from mino_nexus.resources.accounts.runtime_wait import capture, selector_capture

    def submit(rid, sn, slots=None):
        case = run_store.seed_case(rid, {"case_id": "case", "platform": "android", "script_path": "tests/case.py",
                                        "inputs": {"account_slots": slots or {}}}, 0, sn=sn)
        return run_store.put({"run_id": rid, "owner_user_id": OWNER, "project_id": PROJECT, "app_id": APP,
            "sn": sn, "sns": [sn], "status": "running", "env_profile": "test", "platform": "android", "package": PACKAGE,
            "revision": REVISION, "cases": [case], "resource_queue": {}, "device_targets": {
                sn: {"sn": sn, "node_id": NODE, "platform": "android", "target_package": PACKAGE}},
            "execution_policy": {"queue_timeout_sec": 90, "batch_budget_seconds": 90, "batch_deadline_at": time.time() + 90}})

    with execution_user(OWNER), fixture():
        with session_scope() as db:
            for aid, role in (("seller", "seller"), ("other", "buyer")):
                db.add(PoolAccount(id=aid, project_id=PROJECT, env="test", app_ids=[APP], phone="123456789"))
                db.add(PoolAccountFacet(project_id=PROJECT, account_id=aid, facet_key="role", facet_value=role))
        if not preclaim:
            assert pool_account_store.try_claim_account_lease(PROJECT, "seller",
                {"run_id": "holder", "sn": "C", "env": "test"}, app_id=APP)
        task = submit("old", "A")
        case = task["cases"][0]
        scope = dict(package=PACKAGE, platform="android", env_surface="")
        with execution_resources.admission(task, case, project_id=PROJECT, package=PACKAGE, platform="android") as req:
            assert bundle_resources.wait_turn(task, "device:A", case, req, scope) == (True, "")
            sid = case["report_run_id"]
            payload = {"task_id": "old", "run_id": "old", "session_id": sid, "attempt_id": sid,
                       "owner_user_id": OWNER, "node_id": NODE, "case_id": "case", "sn": "A", "platform": "android",
                       "execution_unit_id": case["execution_unit_id"], "execution_timeout_sec": 90,
                       "revision": REVISION, "script_path": "tests/case.py"}
            records.register(node_id=NODE, payload=payload, context={"resource_request": req,
                "dynamic_account_requeue": True, "scoped_store": True})
            records.bind_admission_store(sid, STORE)
            selector = {}
            token = selector_capture.set(selector)
            try:
                capture(SimpleNamespace(app_id=APP, platform="android", env_profile="test", target_package=PACKAGE,
                        env_surface=""), PROJECT, {"all": [{"facet": "role", "op": "eq", "value": "seller"}]}, {},
                        login_kind="phone")
            finally:
                selector_capture.reset(token)
            assert selector and records.mark_dynamic_account_wait(sid, NODE, req["attempt_id"], "seller",
                                                                   "resource_account_missing", selector)
            summary = records.receive(NODE, {**payload, "record_store_id": STORE, "status": "blocked",
                "summary_version": 3, "sealed": True, "reason_code": "nexus_rejected",
                "execution_stopped": True, "execution_started": "no", "resource_isolated": False,
                "dynamic_account_proof": {"contract": P.SCRIPT_DYNAMIC_ACCOUNT_FEATURE,
                    "code": "resource_account_missing", "external_write": "none"}})
            assert scout_record_tasks.project(summary)
        if not preclaim:
            submit("young", "B", {"seller": "seller"})
        else:
            task = run_store.get("old")
            case = task["cases"][0]
            with execution_resources.admission(task, case, project_id=PROJECT, package=PACKAGE, platform="android") as req:
                assert bundle_resources.wait_turn(task, "device:A", case, req, scope) == (True, "")
            run_store.patch_case("old", "case", execution_unit_id=case["execution_unit_id"], status="running")
        current = run_store.get("old")
        q = current["resource_queue"]["device:A"]
        meta = {"rank": current["bundle_queue_rank"], "deadline": q["queue_deadline_at"], "queued_at": q["queued_at"],
                "selector": current["cases"][0]["runtime_account_selectors"], "next": current["cases"][0]["report_run_id"],
                "unit": current["cases"][0]["execution_unit_id"], "predecessor": sid, "claim": q.get("bundle_claim")}
        (root / "fixture.json").write_text(json.dumps(meta))
        os._exit(71)


def check_queue(meta, doc):
    assert doc["bundle_queue_rank"] == meta["rank"]
    case, queue = doc["cases"][0], doc["resource_queue"]["device:A"]
    assert (case["runtime_account_selectors"], case["report_run_id"], case["execution_unit_id"]) == (
        meta["selector"], meta["next"], meta["unit"])
    assert (queue["queued_at"], queue["queue_deadline_at"]) == (meta["queued_at"], meta["deadline"])


def observe_and_lose_ack(root):
    from mino_nexus.casework import run_store
    from mino_nexus.core import protocol as P
    from mino_nexus.core.database import session_scope
    from mino_nexus.loop import run_recovery, scout_record_tasks
    from mino_nexus.loop.run_reconciler import RunReconciler
    from mino_nexus.models.device_reservation import DeviceReservation
    from mino_nexus.models.pool_account import PoolAccount
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import pool_account_store, scout_record_store as records
    meta = json.loads((root / "fixture.json").read_text())
    calls = []

    def wire(row, node, cap, params):
        calls.append((row["task_id"], cap))
        if cap == "record.admission_scope":
            return P.Result(run_id=row["task_id"], status=P.EventStatus.PASS, data={**params, "record_store_id": STORE})
        if cap == "record.status":
            if row["session_id"] == meta["predecessor"]:
                return P.Result(run_id=row["task_id"], status=P.EventStatus.PASS, data=records.get(row["session_id"])["summary"])
            return P.Result(run_id=row["task_id"], status=P.EventStatus.PASS, data=P.script_admission_receipt("not_accepted", "record_not_found", {**params, "record_store_id": STORE}))
        assert cap == P.SCRIPT_SUBMIT_CAPABILITY and row["task_id"] == "old", calls
        assert row["session_id"] == meta["next"] and row["payload"]["execution_unit_id"] == meta["unit"]
        assert records.get(row["session_id"])["context"]["submission_fence"] == {"generation": 1, "outstanding": True}
        committed = {**params, "status": "skipped", "summary_version": 3, "sealed": True, "node_id": NODE,
                     "record_store_id": STORE, "reason_code": "synthetic_done", "execution_started": "no", "execution_stopped": True}
        # Stand-in for Scout's independent durable ledger. Nexus never observes the ACK.
        (root / "scout-accepted.json").write_text(json.dumps(committed))
        os._exit(72)

    with fixture(), patch.object(scout_record_tasks, "_request", side_effect=wire):
        workers = run_recovery.start_recovered_runs()
        assert set(workers) == {"old", "young"}
        scheduler = RunReconciler().start()
        with execution_user(OWNER):
            old = lambda: run_store.get("old")
            check_queue(meta, old())
            assert run_store.get("young")["bundle_queue_rank"] > meta["rank"]
            wait_until(lambda: run_store.to_task_json(old())["waiting_resources"][0]["reason_code"] == "account_occupied")
            for _ in range(4):
                time.sleep(1)
                check_queue(meta, old())
                assert not calls and len(records.for_task("old")) == 1 and not records.for_task("young")
                assert run_store.to_task_json(old())["waiting_resources"][0]["reason_code"] == "account_occupied"
                with session_scope() as db:
                    assert db.query(DeviceReservation).count() == 0
                    assert not db.get(PoolAccount, "other").lease
            assert pool_account_store.clear_leases_for_run(PROJECT, "holder") == 1
        try:
            wait_until(lambda: False, seconds=12)
        finally:
            scheduler.close()
        raise AssertionError(("no Scout acceptance after release", calls))


def recover_ack(root):
    from mino_nexus.casework import run_store
    from mino_nexus.core import protocol as P
    from mino_nexus.core.database import session_scope
    from mino_nexus.loop import run_recovery, scout_record_tasks
    from mino_nexus.loop.run_reconciler import RunReconciler
    from mino_nexus.models.resource_ops import DeviceResourceLease
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import scout_record_store as records
    meta = json.loads((root / "fixture.json").read_text())
    accepted = json.loads((root / "scout-accepted.json").read_text())
    calls, accepts = [], ["old"]
    absent_answer, allow_lookup = threading.Event(), threading.Event()
    def wire(row, node, cap, params):
        calls.append((row["task_id"], cap))
        if row["task_id"] == "old":
            assert cap == "record.status" and row["session_id"] == meta["next"], calls
            if not allow_lookup.is_set():
                absent_answer.set()
                return P.Result(run_id=row["task_id"], status=P.EventStatus.PASS, data=P.script_admission_receipt("not_accepted", "record_not_found", {**params, "record_store_id": STORE}))
            return P.Result(run_id=row["task_id"], status=P.EventStatus.PASS, data=accepted)
        if cap == "record.admission_scope":
            return P.Result(run_id=row["task_id"], status=P.EventStatus.PASS, data={**params, "record_store_id": STORE})
        if cap == "record.status":
            return P.Result(run_id=row["task_id"], status=P.EventStatus.PASS, data=P.script_admission_receipt("not_accepted", "record_not_found", {**params, "record_store_id": STORE}))
        assert cap == P.SCRIPT_SUBMIT_CAPABILITY and row["task_id"] == "young"
        accepts.append("young")
        return P.Result(run_id=row["task_id"], status=P.EventStatus.PASS, data={**params, "status": "skipped", "summary_version": 3,
            "sealed": True, "node_id": NODE, "record_store_id": STORE, "execution_started": "no", "execution_stopped": True})

    from mino_nexus.resources import run_reconciliation as work_queue
    with fixture() as connection, patch.object(scout_record_tasks, "_request", side_effect=wire), \
         patch.object(work_queue, "time", side_effect=lambda: time.time() + work_queue.CLAIM_SECONDS + 1):
        connection.node.alive = False
        workers = run_recovery.start_recovered_runs()
        assert set(workers) == {"old", "young"}
        with execution_user(OWNER):
            assert len(records.for_task("old")) == 2
            assert records.get(meta["next"])["context"]["submission_fence"] == {"generation": 1, "outstanding": True}
        with session_scope() as db:
            assert db.query(DeviceResourceLease).filter_by(run_id="old", sn="A").count() == 1
        assert not calls
        scheduler = RunReconciler().start()
        connection.node = connection.replace()
        assert absent_answer.wait(8), calls
        wait_until(lambda: any(wait["reason_code"] == "record_history_unconfirmed"
                              for wait in run_store.to_task_json(run_store.get("old"))["waiting_resources"]))
        allow_lookup.set()
        try:
            wait_until(lambda: all(not run_store.task_is_live(run_store.get(rid)) for rid in workers), seconds=12)
        finally:
            scheduler.close()
        assert accepts == ["old", "young"] and ("old", P.SCRIPT_SUBMIT_CAPABILITY) not in calls
        for rid in accepts:
            assert run_store.get(rid)["cases"][0]["status"] == "skipped"
        print("PASS: cold restart retained predicates/rank/deadline and sent nothing while short; after release the original ran first once; reconnect/lost ACK did not resend")


def recover_preclaim(root):
    from mino_nexus.casework import run_store
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.device_reservation import DeviceReservation
    from mino_nexus.models.execution_resource import ExecutionResource
    from mino_nexus.models.pool_account import PoolAccount
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources.scout_record_store import for_task
    meta = json.loads((root / "fixture.json").read_text())
    assert meta["claim"]
    assert run_store.reconcile_stale_running_runs() == ["old"]
    doc = run_store.get("old")
    check_queue(meta, doc)
    assert doc["status"] == "queued" and doc["cases"][0]["status"] == "pending" and not doc.get("write_safety")
    with execution_user(OWNER):
        assert len(for_task("old")) == 1
    with session_scope() as db:
        assert db.get(DeviceReservation, "device:A") is None and not db.get(PoolAccount, "seller").lease
        assert {row.state for row in db.query(ExecutionResource).filter_by(attempt_id=meta["claim"]["attempt_id"])} == {"released"}
    print("PASS: crash after device+account claim but before Scout registration releases only that local claim and restores the same queue entry")
    from mino_nexus.casework import bundle_resources, execution_resources
    from mino_nexus.resources.queue_deadline import QUEUE_TIMEOUT
    with execution_user(OWNER), patch("mino_nexus.resources.queue_deadline.time.time", return_value=meta["deadline"] + 1):
        with execution_resources.admission(doc, doc["cases"][0], project_id=PROJECT, package=PACKAGE, platform="android") as req:
            assert bundle_resources.wait_turn(doc, "device:A", doc["cases"][0], req,
                {"package": PACKAGE, "platform": "android", "env_surface": ""}) == (False, QUEUE_TIMEOUT)
        assert run_store.get("old")["resource_queue"]["device:A"]["state"] == "expired"
        assert len(for_task("old")) == 1
    print("PASS: passing the original absolute queue deadline expires the restored entry without a new dispatch")



def main():
    for init, actions in (("seed", (("observe", 72), ("ack", 0))), ("seed-claim", (("rewind", 0),))):
        with tempfile.TemporaryDirectory(prefix="mino-dynamic-restart-") as temp:
            for phase, expected in ((init, 71), *actions):
                result = subprocess.run([sys.executable, "-B", __file__, phase, temp], text=True, capture_output=True, timeout=50)
                assert result.returncode == expected, (phase, result.returncode, result.stdout, result.stderr)
                if result.stdout:
                    for line in result.stdout.splitlines():
                        if line.startswith("PASS:"):
                            print(line)


if __name__ == "__main__":
    if len(sys.argv) == 3:
        phase, root = sys.argv[1], Path(sys.argv[2])
        setup(root)
        if phase in {"seed", "seed-claim"}:
            seed(root, preclaim=phase == "seed-claim")
        else:
            {"observe": observe_and_lose_ack, "ack": recover_ack, "rewind": recover_preclaim}[phase](root)
    else:
        main()
