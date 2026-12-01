#!/usr/bin/env python3
"""Disposable contracts for resource admission: scoped fencing and concurrency.

Covers the failure modes that used to stall a whole Scout node:

* a Web lane's unknown write fences only its own case/unit, not other lanes,
  other runs, or the node;
* an unattributable write stays conservative;
* a physical device keeps SN-wide fencing because it has one console;
* a finished task's stale device lease is reaped instead of blocking forever;
* free lanes on one Scout admit several tasks at once;
* two devices attached to the same Scout admit concurrently;
* a full lane pool refuses with a structured, retryable admission result.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

SN_WEB = "webcap"
SN_LANES = "weblanes"
SN_ISO = "webiso"
SN_TERM = "devterm"
SN_LIVE = "devlive"
SN_CROSS = "webcross"


def _run(db, run_id, *, status="running", sn="", platform="web", cases=(), **payload):
    from mino_nexus.models.run import AppRegressionRun
    doc = {"run_id": run_id, "status": status, "sn": sn, "platform": platform,
           "cases": list(cases), **payload}
    db.merge(AppRegressionRun(run_id=run_id, owner_user_id="owner", app_id="app",
                              sn=sn, platform=platform, status=status, payload=doc))
    return doc


def _device(db, sn, platform, node_id="node-1"):
    from mino_nexus.models.device import Device
    db.merge(Device(sn=sn, platform=platform, node_id=node_id, owner_user_id="owner", status="online"))


def _claim(request_run, *, sn, case_id, unit_id, platform="web"):
    from mino_nexus.resources.resource_claim_tx import _claim
    request = {"project_id": "project", "package": "pkg", "platform": platform,
               "run_id": request_run, "sn": sn, "case_id": case_id,
               "execution_unit_id": unit_id, "app_id": "app", "env": "test",
               "owner": "owner", "attempt_id": "resource-" + unit_id,
               "claimed": False, "reason": "", "reason_code": "", "reason_detail": {}}
    token = _claim.set(request)
    try:
        from mino_nexus.casework.execution_resources import claim_without_account
        return claim_without_account(), request
    finally:
        _claim.reset(token)


def check_scoped_fencing() -> None:
    from mino_nexus.records.write_state import blocking_actions
    doc = {"write_safety": {
        "a": {"state": "isolated", "sn": SN_ISO, "case_id": "c1", "execution_unit_id": "u1"},
        "b": {"state": "pending", "sn": SN_ISO, "case_id": "c2", "execution_unit_id": "u2"},
        "c": {"state": "pending", "sn": SN_ISO, "case_id": "", "execution_unit_id": ""},
        "d": {"state": "isolated", "sn": SN_ISO, "attempt_id": "scout-9"},
    }}
    assert [i["state"] for i in blocking_actions(doc, sn=SN_ISO)] == ["isolated", "pending", "pending", "isolated"], \
        "physical SN must fence every case"
    own = blocking_actions(doc, sn=SN_ISO, case_id="c1", execution_unit_id="u1", web=True)
    assert own == [doc["write_safety"]["a"], doc["write_safety"]["c"], doc["write_safety"]["d"]], own
    other = blocking_actions(doc, sn=SN_ISO, case_id="c2", execution_unit_id="u2", web=True)
    assert other == [doc["write_safety"]["b"], doc["write_safety"]["c"], doc["write_safety"]["d"]], \
        "non-matching lane is fenced only by unattributable entries"
    assert blocking_actions(doc, sn=SN_ISO, case_id="c3", execution_unit_id="u3", web=True) == [
        doc["write_safety"]["c"], doc["write_safety"]["d"]]
    assert blocking_actions(doc, sn="other-sn", case_id="c1", execution_unit_id="u1", web=True) == []
    print("ok scoped write fencing: physical SN-wide, Web lane-local")


def check_legacy_attempt_attribution() -> None:
    """A pre-fencing Web entry joins through the case's Scout attempt ID."""
    from mino_nexus.records.write_state import blocking_actions, case_attempt_scopes
    doc = {"cases": [
        {"case_id": "c1", "execution_unit_id": "u1", "attempt_id": "att-1"},
        {"case_id": "c2", "execution_unit_id": "u2", "attempt_id": "att-2"},
    ], "write_safety": {
        "legacy": {"state": "isolated", "sn": SN_ISO, "attempt_id": "att-1"},
        "orphan": {"state": "pending", "sn": SN_ISO, "attempt_id": "att-404"},
        "noid": {"state": "pending", "sn": SN_ISO},
    }}
    scopes = case_attempt_scopes(doc)
    assert scopes == {"att-1": ("c1", "u1"), "att-2": ("c2", "u2")}, scopes
    own = blocking_actions(doc, sn=SN_ISO, case_id="c1", execution_unit_id="u1",
                           web=True, attempt_scopes=scopes)
    assert own == [doc["write_safety"]["legacy"], doc["write_safety"]["orphan"],
                   doc["write_safety"]["noid"]], own
    other = blocking_actions(doc, sn=SN_ISO, case_id="c2", execution_unit_id="u2",
                             web=True, attempt_scopes=scopes)
    assert other == [doc["write_safety"]["orphan"], doc["write_safety"]["noid"]], \
        "another lane must not inherit an attempt it never produced"
    # Without the map nothing is attributable; the conservative path is unchanged.
    assert blocking_actions(doc, sn=SN_ISO, case_id="c2", execution_unit_id="u2", web=True) == [
        doc["write_safety"]["legacy"], doc["write_safety"]["orphan"],
        doc["write_safety"]["noid"]]
    print("ok legacy Web ledger joins by case attempt; unattributable stays fenced")


def check_capacity_snapshot() -> None:
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.device_reservation import DeviceReservation
    from mino_nexus.resources.resource_claim_tx import web_capacity
    with session_scope() as db:
        _device(db, SN_WEB, "web")
        for lane in range(2):
            db.merge(DeviceReservation(resource_key=f"web:{SN_WEB}:lane:{lane}", run_id="run-cap"))
    pool = web_capacity(SN_WEB)
    assert pool["lanes_total"] == 8 and pool["lanes_free"] == 6 and pool["lanes_in_use"] == 2, pool
    assert pool["heartbeat_reported"] is False
    assert web_capacity("devterm") == {}, "physical devices have no lane pool"
    print("ok web capacity snapshot")


def check_admission_block() -> None:
    from mino_nexus.casework.run_write_safety import begin
    from mino_nexus.core.database import session_scope
    from mino_nexus.resources.resource_claim_tx import admission_block
    with session_scope() as db:
        _run(db, "run-block", status="done", sn="devblock", platform="android",
             write_safety={"x": {"state": "isolated", "sn": "devblock", "case_id": "c1",
                                 "reason_code": "write_outcome_unknown", "stop_confirmed": False}})
    block = admission_block("run-block", "devblock")
    assert block["decision"] == "blocked" and block["retryable"] is False, block
    assert block["reason"] == "resource_isolated"
    assert block["reason_code"] == "write_outcome_unknown", block
    assert block["required_action"] == "task_write_safety_recheck"
    assert block["conflict_key"] == "devblock" and block["holder_run_id"] == "run-block"
    assert begin is not None
    print("ok admission block is structured and non-retryable while isolated")


def check_api_refusal_payload() -> None:
    """Refusals must carry the exact conflict and capacity through HTTP detail."""
    import inspect
    from mino_nexus.api import rCaseRunner
    from mino_nexus.core.database import session_scope
    from mino_nexus.loop.case_runner import WebSlotFull
    from mino_nexus.resources.device_admission import ResourceBusy

    with session_scope() as db:
        _run(db, "run-api-iso", status="done", sn="dev-api", platform="android",
             write_safety={"x": {"state": "isolated", "sn": "dev-api", "case_id": "c1",
                                 "reason_code": "write_outcome_unknown", "stop_confirmed": False}})
    detail = rCaseRunner._busy_detail(ResourceBusy("dev-api", "run-api-iso"))
    assert detail["reason"] == "resource_isolated", detail
    assert detail["reason_code"] == "write_outcome_unknown", detail
    assert detail["decision"] == "blocked" and detail["retryable"] is False, detail
    assert detail["required_action"] == "task_write_safety_recheck", detail
    assert detail["conflict_key"] == "dev-api" and detail["sn"] == "dev-api", detail

    full = rCaseRunner._web_full_detail(WebSlotFull("webfull", 4, 4))
    assert full["reason_code"] == "web_parallel_full" and full["decision"] == "blocked", full
    assert full["retryable"] is True and full["retry_after_sec"] == 15, full
    assert full["wait_condition"] and full["active"] == 4 and full["max"] == 4, full
    assert full["conflict_key"] == "webfull", full

    source = inspect.getsource(rCaseRunner.start_debug)
    assert "except (cr.DeviceBusy, ResourceBusy)" in source, source
    assert source.index("ResourceBusy") < source.index("except ValueError"), \
        "ResourceBusy is a ValueError; debug must catch it before the generic 422"
    print("ok API refusals keep structured decision, required_action and capacity")


def check_attempt_scoping() -> None:
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.session_event import SessionMeta
    from mino_nexus.records.write_state import protected
    with session_scope() as db:
        _run(db, "run-att", status="done", sn="dev-att", platform="android",
             write_safety={
                 "a1": {"state": "isolated", "sn": "dev-att", "attempt_id": "attempt-a1"},
                 "a2": {"state": "isolated", "sn": "dev-att", "attempt_id": "attempt-a2"}})
        for attempt in ("attempt-a1", "attempt-a2", "attempt-a3"):
            db.merge(SessionMeta(session_id=attempt, owner_user_id="owner", run_id="run-att",
                                 case_id="c1", app_id="app", status="fail", started_at=""))
    with session_scope() as db:
        assert protected("attempt-a1", db=db) is True
        assert protected("attempt-a2", db=db) is True
        assert protected("attempt-a3", db=db) is False, \
            "a new attempt must not inherit an older attempt's unknown write"
    print("ok archived attempt fences only its own ledger entries")


def check_lane_claim() -> None:
    from mino_nexus.core.database import session_scope
    with session_scope() as db:
        _device(db, SN_ISO, "web")
        _run(db, "run-w1", sn=SN_ISO, platform="web", cases=[
            {"case_id": "c1", "execution_unit_id": "u1", "sn": SN_ISO, "status": "pending"},
            {"case_id": "c2", "execution_unit_id": "u2", "sn": SN_ISO, "status": "pending"}],
            write_safety={"iso": {"state": "isolated", "sn": SN_ISO, "case_id": "c1",
                                  "execution_unit_id": "u1", "reason_code": "write_outcome_unknown"}})
        _run(db, "run-w2", sn=SN_ISO, platform="web", cases=[
            {"case_id": "c9", "execution_unit_id": "u9", "sn": SN_ISO, "status": "pending"}])
    ok, request = _claim("run-w2", sn=SN_ISO, case_id="c9", unit_id="u9")
    assert ok, request
    ok, request = _claim("run-w1", sn=SN_ISO, case_id="c1", unit_id="u1")
    assert not ok and request["reason"] == "resource_isolated", request
    assert request["reason_code"] == "write_outcome_unknown", request
    ok, request = _claim("run-w1", sn=SN_ISO, case_id="c2", unit_id="u2")
    assert ok, request
    print("ok one isolated Web case does not fence another lane or another run")


def check_cross_package_web_lease() -> None:
    """A foreign package's isolated Web lease must not fence this lane.

    Reproduces CR261201090631687: an isolated overseas run kept a lease row on
    the same Web SN and blocked a domestic run before the lane-scoped fix.
    """
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.resource_ops import DeviceResourceLease
    with session_scope() as db:
        _device(db, SN_CROSS, "web")
        _run(db, "run-overseas", status="done", sn=SN_CROSS, platform="web",
             write_safety={"iso": {"state": "isolated", "sn": SN_CROSS,
                                   "case_id": "overseas", "execution_unit_id": "uo",
                                   "reason_code": "write_outcome_unknown"}})
        db.merge(DeviceResourceLease(sn=SN_CROSS, package_id="https://www.hi3d.ai",
                                     run_id="run-overseas", project_id="project",
                                     case_id="overseas", platform="web"))
        _run(db, "run-domestic", sn=SN_CROSS, platform="web", cases=[
            {"case_id": "cn", "execution_unit_id": "un", "sn": SN_CROSS, "status": "pending"}])
    ok, request = _claim("run-domestic", sn=SN_CROSS, case_id="cn", unit_id="un")
    assert ok, request
    with session_scope() as db:
        assert db.query(DeviceResourceLease).filter_by(run_id="run-overseas").count() == 1, \
            "the isolated holder's lease must stay for its own lane/settlement"
        assert db.query(DeviceResourceLease).filter_by(run_id="run-domestic").count() == 1
    print("ok foreign-package isolated Web lease does not fence another run's lane")


def check_terminal_lease() -> None:
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.resource_ops import DeviceResourceLease
    with session_scope() as db:
        _device(db, SN_TERM, "android")
        _run(db, "run-old", status="done", sn=SN_TERM, platform="android")
        db.merge(DeviceResourceLease(sn=SN_TERM, package_id="pkg", run_id="run-old",
                                     project_id="project", case_id="c0", platform="android"))
        _run(db, "run-new", sn=SN_TERM, platform="android", cases=[
            {"case_id": "c1", "execution_unit_id": "u1", "sn": SN_TERM, "status": "pending"}])
    ok, request = _claim("run-new", sn=SN_TERM, case_id="c1", unit_id="u1", platform="android")
    assert ok, request
    with session_scope() as db:
        assert db.query(DeviceResourceLease).filter_by(run_id="run-old").count() == 0, \
            "a finished task's stale lease must be reaped"
        assert db.query(DeviceResourceLease).filter_by(run_id="run-new").count() == 1
    print("ok finished task's stale device lease is reaped")


def check_physical_contention() -> None:
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.resource_ops import DeviceResourceLease
    with session_scope() as db:
        _device(db, SN_LIVE, "android")
        _run(db, "run-holder", status="running", sn=SN_LIVE, platform="android")
        db.merge(DeviceResourceLease(sn=SN_LIVE, package_id="pkg", run_id="run-holder",
                                     project_id="project", case_id="c0", platform="android"))
        _run(db, "run-wait", sn=SN_LIVE, platform="android", cases=[
            {"case_id": "c1", "execution_unit_id": "u1", "sn": SN_LIVE, "status": "pending"}])
    ok, request = _claim("run-wait", sn=SN_LIVE, case_id="c1", unit_id="u1", platform="android")
    assert not ok and request["reason"] == "resource_busy", request
    assert request["reason_code"] == "resource_device_lease_held", request
    with session_scope() as db:
        assert db.query(DeviceResourceLease).filter_by(run_id="run-holder").count() == 1, \
            "a live holder keeps its lease"
    print("ok live physical device lease blocks with an explainable reason")


def _admit(doc):
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.resources.device_admission import admit_in_transaction
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        admit_in_transaction(db, doc)
        sn = (doc.get("sns") or [doc.get("sn")])[0]
        db.merge(AppRegressionRun(run_id=doc["run_id"], owner_user_id="owner", app_id="app",
                                  sn=sn, platform=doc["platform"],
                                  status=doc.get("status", "running"), payload=doc))


def check_stale_reservation_reaped() -> None:
    """A terminal holder's lane row is reaped; protected/live holders keep theirs."""
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.device_reservation import DeviceReservation
    from mino_nexus.resources.device_admission import reap_terminal_reservations
    sn = "webgc"
    with session_scope() as db:
        _device(db, sn, "web")
        _run(db, "run-gc-dead", status="done", sn=sn, platform="web")
        _run(db, "run-gc-live", status="running", sn=sn, platform="web")
        _run(db, "run-gc-protected", status="done", sn=sn, platform="web",
             write_safety={"x": {"state": "isolated", "sn": sn, "case_id": "c9",
                                 "execution_unit_id": "u9"}})
        db.merge(DeviceReservation(resource_key=f"web:{sn}:lane:0", run_id="run-gc-dead"))
        db.merge(DeviceReservation(resource_key=f"web:{sn}:lane:1", run_id="run-gc-live"))
        db.merge(DeviceReservation(resource_key=f"web:{sn}:lane:2", run_id="run-gc-protected"))
    with session_scope() as db:
        reap_terminal_reservations(db)
    with session_scope() as db:
        holders = {row.run_id for row in db.query(DeviceReservation).filter(
            DeviceReservation.resource_key.startswith(f"web:{sn}:lane:", autoescape=True))}
        assert db.get(DeviceReservation, f"web:{sn}:lane:0") is None, \
            "a terminal holder's lane must be reclaimed"
        assert db.get(DeviceReservation, f"web:{sn}:lane:2") is None, \
            "a terminal run's isolated write must not leak lane capacity"
    assert holders == {"run-gc-live"}, holders

    # The isolation fence survives independent of the reclaimed lane token.
    from mino_nexus.records.write_state import protected
    with session_scope() as db:
        assert protected("run-gc-protected", db=db) is True

    _admit({"run_id": "run-gc-new", "status": "running", "platform": "web", "sn": sn,
            "cases": [{"case_id": "n0", "sn": sn, "execution_unit_id": "un0"}]})
    with session_scope() as db:
        rows = {row.resource_key: row.run_id for row in db.query(DeviceReservation).filter(
            DeviceReservation.resource_key.startswith(f"web:{sn}:lane:", autoescape=True))}
    assert rows == {f"web:{sn}:lane:1": "run-gc-live",
                    f"web:{sn}:lane:0": "run-gc-new"}, rows

    # A vanished run row is an orphan, not a live holder.
    with session_scope() as db:
        db.merge(DeviceReservation(resource_key="device:ghost-dev", run_id="run-gone-forever"))
        reap_terminal_reservations(db)
        assert db.get(DeviceReservation, "device:ghost-dev") is None
    print("ok stale reservations reaped; terminal Web lanes return capacity, live holders kept")


def check_dependency_facts_lane_scoping() -> None:
    """Readiness facts must never widen one lane's fence to the whole Scout."""
    from mino_nexus.casework.execution_binding_runtime import _dependency_facts, _web_lane_state
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.execution_resource import ExecutionResource

    sn, dev = "webfacts", "devfacts"
    with session_scope() as db:
        _device(db, sn, "web")
        _device(db, dev, "android")
        _run(db, "run-facts", sn=sn, platform="web", cases=[
            {"case_id": "c1", "execution_unit_id": "u1", "attempt_id": "att-1", "sn": sn, "status": "running"},
            {"case_id": "c2", "execution_unit_id": "u2", "attempt_id": "att-2", "sn": sn, "status": "pending"},
            {"case_id": "c3", "execution_unit_id": "u3", "attempt_id": "att-3", "sn": sn, "status": "pending"}],
            write_safety={"iso": {"state": "isolated", "sn": sn, "case_id": "c1",
                                  "execution_unit_id": "u1", "reason_code": "write_outcome_unknown"}})
        _run(db, "run-facts-other", sn=sn, platform="web", cases=[
            {"case_id": "c7", "execution_unit_id": "u7", "attempt_id": "att-7", "sn": sn, "status": "running"}],
            write_safety={"iso": {"state": "isolated", "sn": sn, "case_id": "c7", "execution_unit_id": "u7"}})
        db.merge(ExecutionResource(resource_key="device:webfacts:run-facts:u3",
                                   project_id="project", owner_user_id="owner",
                                   run_id="run-facts", execution_unit_id="u3",
                                   attempt_id="att-3", sn=sn, expires_at=0.0, state="isolated"))
        db.merge(ExecutionResource(resource_key="device:webfacts:run-facts-other:u7",
                                   project_id="project", owner_user_id="owner",
                                   run_id="run-facts-other", execution_unit_id="u7",
                                   attempt_id="att-7", sn=sn, expires_at=0.0, state="isolated"))
        _run(db, "run-facts-new", sn=sn, platform="web", cases=[
            {"case_id": "c9", "execution_unit_id": "u9", "attempt_id": "att-9", "sn": sn, "status": "pending"}])
        _run(db, "run-facts-unknown", sn=sn, platform="web", cases=[
            {"case_id": "c5", "execution_unit_id": "u5", "attempt_id": "att-5", "sn": sn, "status": "pending"}],
            write_safety={"orphan": {"state": "pending", "sn": sn}})
        _run(db, "run-facts-phys", status="done", sn=dev, platform="android", cases=[
            {"case_id": "p1", "execution_unit_id": "pu1", "sn": dev, "status": "done"}],
            write_safety={"iso": {"state": "isolated", "sn": dev, "case_id": "p1",
                                  "execution_unit_id": "pu1"}})

    def lane(run_id, attempt, *, busy="", admitted=False):
        return _web_lane_state(sn=sn, target_context={
            "task_id": run_id, "attempt_id": attempt, "headless": True,
            **({"_attempt_admitted": True} if admitted else {})},
            doc_run_id=run_id, attempt_id=attempt, busy=busy)

    assert lane("run-facts", "att-1") == "isolated"
    assert lane("run-facts", "att-2") == "ready", \
        "a sibling lane of the same run must stay runnable"
    assert lane("run-facts-new", "att-9") == "ready", \
        "another run's isolated lane must not fence this run"
    assert lane("run-facts", "att-3") == "isolated", \
        "an isolated ExecutionResource row fences its own unit"
    assert lane("run-facts", "att-2", busy="run-facts-other") == "contended"
    assert lane("run-facts-new", "att-9", busy="run-facts", admitted=True) == "ready", \
        "an attempt that already holds a lane is not contended by its own pool"
    assert lane("run-facts-unknown", "att-5") == "isolated", \
        "an unattributable ledger entry stays conservative"

    facts, state = _dependency_facts({"execution_mode": "v5"},
                                     {"task_id": "run-facts-phys", "headless": True},
                                     {"sn": dev, "node_id": "node-1", "platform": "android"},
                                     "pkg", {})
    assert state == "isolated", (facts, state)
    facts, state = _dependency_facts({"execution_mode": "v5"},
                                     {"task_id": "run-facts-new", "attempt_id": "att-9", "headless": True},
                                     {"sn": sn, "node_id": "node-1", "platform": "web"}, "pkg", {})
    assert state == "ready", (facts, state)
    print("ok readiness facts fence one lane, physical SN-wide, and never the node")


def check_node_concurrency() -> None:
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.device_reservation import DeviceReservation
    from mino_nexus.resources.device_admission import ResourceBusy
    with session_scope() as db:
        _device(db, SN_LANES, "web")
    first = {"run_id": "run-lane-a", "status": "running", "platform": "web", "sn": SN_LANES,
             "cases": [{"case_id": f"a{i}", "sn": SN_LANES, "execution_unit_id": f"ua{i}"} for i in range(2)]}
    _admit(first)
    with session_scope() as db:
        held = db.query(DeviceReservation).filter_by(run_id="run-lane-a").count()
    assert held == 2, held
    second = {"run_id": "run-lane-b", "status": "running", "platform": "web", "sn": SN_LANES,
              "cases": [{"case_id": "b0", "sn": SN_LANES, "execution_unit_id": "ub0"}]}
    _admit(second)
    with session_scope() as db:
        assert db.query(DeviceReservation).filter_by(run_id="run-lane-b").count() == 1
        keys = {row.resource_key for row in db.query(DeviceReservation).filter(
        DeviceReservation.run_id.in_(("run-lane-a", "run-lane-b"))).all()}
    assert len(keys) == 3, keys
    print("ok two tasks share one Scout node on separate Web lanes")

    filler = {"run_id": "run-lane-fill", "status": "running", "platform": "web", "sn": SN_LANES,
              "cases": [{"case_id": f"f{i}", "sn": SN_LANES, "execution_unit_id": f"uf{i}"}
                        for i in range(5)]}
    _admit(filler)
    full = {"run_id": "run-lane-c", "status": "running", "platform": "web", "sn": SN_LANES,
            "cases": [{"case_id": "c0", "sn": SN_LANES, "execution_unit_id": "uc0"}]}
    try:
        _admit(full)
    except ResourceBusy as exc:
        assert exc.reason_code == "web_parallel_full", exc.reason_code
        assert exc.retryable is True and exc.retry_after_sec == 15
        assert exc.capacity["lanes_free"] == 0 and exc.capacity["lanes_total"] == 8, exc.capacity
        assert exc.conflict_key == f"web:{SN_LANES}"
    else:
        raise AssertionError("full lane pool admitted a task")
    print("ok full lane pool refuses with web_parallel_full and capacity")

    with session_scope() as db:
        _device(db, "ph-a", "android", node_id="node-shared")
        _device(db, "ph-b", "android", node_id="node-shared")
    for rid, sn in (("run-phys-a", "ph-a"), ("run-phys-b", "ph-b")):
        _admit({"run_id": rid, "status": "running", "platform": "android", "sn": sn,
                "cases": [{"case_id": "c1", "sn": sn, "execution_unit_id": "u1"}]})
    with session_scope() as db:
        keys = {row.resource_key for row in db.query(DeviceReservation).filter(
            DeviceReservation.resource_key.in_(("device:ph-a", "device:ph-b"))).all()}
    assert keys == {"device:ph-a", "device:ph-b"}, keys
    print("ok two devices on one Scout node admit concurrently")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="mino-admission-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root,
                          MINO_WEB_PLAYWRIGHT_LANES="8", MINO_WEB_RUN_MAX_LANES="8")
        import mino_nexus.startup  # noqa: F401
        from mino_nexus.core.database import DB_PATH, ensure_db
        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        check_scoped_fencing()
        check_capacity_snapshot()
        check_admission_block()
        check_api_refusal_payload()
        check_legacy_attempt_attribution()
        check_attempt_scoping()
        check_stale_reservation_reaped()
        check_dependency_facts_lane_scoping()
        check_lane_claim()
        check_cross_package_web_lease()
        check_terminal_lease()
        check_physical_contention()
        check_node_concurrency()
    print("admission concurrency contracts passed")


if __name__ == "__main__":
    main()
