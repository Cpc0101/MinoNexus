"""Retire a dynamic account attempt and release/requeue only a certified safe stop."""
from copy import deepcopy
import re
import time

from sqlalchemy import text

from mino_nexus.casework import run_store
from mino_nexus.core.database import session_scope
from mino_nexus.core.ids import prefixed
from mino_nexus.core.protocol import SCRIPT_DYNAMIC_ACCOUNT_FEATURE, SCRIPT_STORE_KEY, valid_record_store_id
from mino_nexus.models.device_reservation import DeviceReservation
from mino_nexus.models.execution_resource import ExecutionResource
from mino_nexus.models.pool_account import PoolAccount
from mino_nexus.models.run import AppRegressionRun
from mino_nexus.models.scout_record import ScoutRecord
from mino_nexus.platform.identity import require_user_id
from mino_nexus.records.write_state import unresolved
from mino_nexus.resources.queue_deadline import start_wait, timeout_seconds
from mino_nexus.resources.run_budget import remaining
from mino_nexus.resources import scout_record_store as records


def _frozen_revision(record):
    payload, summary = record["payload"], record["summary"]
    fixed = str(payload.get("revision") or "")
    actual = str(summary.get("revision") or "")
    if fixed and actual and re.fullmatch(r"[0-9a-f]{40}", fixed) and fixed != actual:
        return ""
    return next((sha for sha in (actual, fixed) if re.fullmatch(r"[0-9a-f]{40}", sha)), "")


def settle(record):
    """Called under the run projection lock. No state from an earlier callback is authoritative."""
    if not records.dynamic_account_terminal(record):
        return ""
    rid, sid = record["task_id"], record["session_id"]
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        run = db.get(AppRegressionRun, rid)
        receipt = db.get(ScoutRecord, sid)
        if (run is None or receipt is None or run.owner_user_id != require_user_id()
                or receipt.owner_user_id != run.owner_user_id or receipt.task_id != rid):
            return ""
        current = records.view(receipt)
        if not records.dynamic_account_terminal(current):
            return ""
        context = current["context"]
        prior = (context.get("dynamic_account_resolution") or {}).get("state")
        if prior:
            return prior
        doc = deepcopy(run.payload)
        case = next((item for item in doc["cases"] if item.get("report_run_id") == sid
                     and item.get("execution_unit_id") == current["payload"].get("execution_unit_id")), None)
        if case is None or not run_store.task_is_live(doc):
            return ""
        entry = next((entry for entry in (doc.get("resource_queue") or {}).values()
                      if entry.get("dynamic_account_requeue") and case["sn"] in entry["sns"]), {})
        claim = entry.get("bundle_claim") or {}
        request = context.get("resource_request") or {}
        epochs = request.get("resource_epochs") or {}
        rows = db.query(ExecutionResource).filter_by(run_id=rid, attempt_id=request.get("attempt_id")).all()
        reservation_key = claim.get("bundle_reservation_key")
        reservation = db.get(DeviceReservation, reservation_key) if reservation_key else None
        slot_wait = context["dynamic_account_wait"]
        summary = current["summary"]
        proof = summary.get("dynamic_account_proof") or {}
        stopped = (summary.get("sealed") is True and summary.get("execution_stopped") is True
                   and (current["payload"].get("platform") != "web" or summary.get("browser_closed") is True)
                   and bool(context.get(SCRIPT_STORE_KEY)) and context[SCRIPT_STORE_KEY] == summary.get(SCRIPT_STORE_KEY))
        safe = (stopped and proof.get("contract") == SCRIPT_DYNAMIC_ACCOUNT_FEATURE
                and proof.get("external_write") == "none" and proof.get("code") == slot_wait["code"]
                and summary.get("execution_started") in {"yes", "no"} and not summary.get("resource_isolated")
                and not unresolved(doc, current["sn"])
                and entry.get("state") == "reserved" and claim.get("attempt_id") == request.get("attempt_id")
                and claim.get("execution_unit_id") == case["execution_unit_id"]
                and reservation is not None and reservation.run_id == rid and epochs
                and {row.resource_key: row.epoch for row in rows} == epochs
                and all((row.owner_user_id, row.sn, row.execution_unit_id, row.state) ==
                        (run.owner_user_id, current["sn"], case["execution_unit_id"], "held") for row in rows))
        accounts = []
        if safe:
            for row in rows:
                if not row.resource_key.startswith("account:"):
                    continue
                account = db.get(PoolAccount, row.detail.get("account_id"))
                lease = (account.lease or {}) if account else {}
                if (account is None or account.project_id != request.get("project_id")
                        or (lease.get("run_id"), lease.get("session_id"), lease.get("sn")) != (rid, sid, current["sn"])):
                    safe = False
                    break
                accounts.append(account)
        if not safe:
            for row in rows:
                if (row.epoch == epochs.get(row.resource_key) and row.owner_user_id == run.owner_user_id
                        and row.execution_unit_id == case["execution_unit_id"] and row.state != "released"):
                    row.state = "isolated"
            doc.setdefault("write_safety", {})["dynamic:" + current["attempt_id"]] = {
                "state": "isolated", "sn": current["sn"], "case_id": current["case_id"],
                "execution_unit_id": case["execution_unit_id"], "attempt_id": current["attempt_id"],
                "reason_code": "dynamic_account_write_unconfirmed", "stop_confirmed": stopped,
                "record_ref": {k: current[k] for k in ("task_id", "session_id", "attempt_id", "node_id")},
            }
            decision = "isolated"
        else:
            from mino_nexus.resources import resource_settlement as settlement
            scope = settlement.capture(db, run=run, resources=rows, aliases={rid, sid, receipt.attempt_id},
                indexed=[receipt], sns={current["sn"]}, whole_task=False, reservation_keys={reservation_key})
            released = settlement.commit(db, scope, actor=run.owner_user_id,
                verification_kind="dynamic_account_safe_stop", request_id="dynamic-stop:" + sid,
                evidence={"session_id": sid, "attempt_id": receipt.attempt_id,
                          "summary_version": receipt.summary_version, "dynamic_account_proof": proof})
            receipt.context = {**receipt.context, "resource_resolution": released}
            entry.pop("bundle_claim")
            old = case.get("dynamic_account_retry") or {}
            now = time.time()
            queued_at = old.get("queued_at") or now
            end = old.get("queue_deadline_at") or queued_at + timeout_seconds(doc)
            count = int(old.get("count") or 0) + 1
            selector = slot_wait.get("selector") or {}
            learned = {**(case.get("runtime_account_selectors") or {}),
                       **(context.get("runtime_account_selectors") or {})}
            if selector:
                learned[slot_wait["slot"]] = selector
            declared = set(case.get("admission_account_slots") or {}) | set(case.get("admission_account_filters") or {})
            learned = {slot: req for slot, req in learned.items() if slot not in declared}
            revision = _frozen_revision(current)
            hard_due = (doc.get("execution_policy") or {}).get("run_wall_budget_sec") and remaining(doc) == 0
            if not (run.payload.get("cancel_requested") or current["cancel_requested"] or hard_due
                    or now >= end or not revision or not selector or slot_wait["slot"] not in learned
                    or len(declared | set(learned)) > 16):
                new_sid = prefixed("dynamic")
                case["runtime_account_selectors"] = learned
                case["dynamic_account_retry"] = {"count": count, "queued_at": queued_at, "queue_deadline_at": end,
                                                  "previous_session_id": sid, "revision": revision,
                                                  "node_id": current["node_id"], SCRIPT_STORE_KEY: context[SCRIPT_STORE_KEY]}
                for key in ("attempt_id", "session_id", "summary_version", "status_sync_at", "record_source",
                            "record_node_id", "detail_availability", "attempt_deadline_at", "scout_admission_deadline_at",
                            "started_at", "finished_at", "sealed", "last_event_seq", "resource_isolated",
                            "engine_steps", "assertions", "test_report", "case_body_started", "execution_evidence"):
                    case.pop(key, None)
                case.update(report_run_id=new_sid, status="pending", execution_started="no",
                            reason_code="dynamic_account_wait", summary="运行时所需账号暂不可用；原执行已停止，等待账号")
                entry.pop("not_before", None)
                entry.update(state="waiting", queued_at=queued_at, queue_deadline_at=end,
                             reason_code="dynamic_account_wait",
                             blockers=[{"kind": "account_slot", "slot": slot_wait["slot"], "reason_code": "dynamic_account_wait"}])
                if not any(item["state"] == "reserved" for item in doc["resource_queue"].values()):
                    doc["status"] = "queued"
                decision = "requeued"
            else:
                # The old attempt is safely stopped; leave its original verdict projected as terminal.
                entry.update(state="waiting", blockers=[], reason_code="resource_bundle_queued")
                start_wait(doc, entry)
                decision = "safe_stop"
        receipt.context = {**receipt.context, "dynamic_account_resolution": {"state": decision}}
        run.status, run.payload = doc["status"], doc
    run_store._cache_committed_locked(rid, doc)
    run_store.notify_resource_change()
    return decision


def _unsubmitted_claim(db, doc, case, entry):
    """A bundle can be rewound only before the durable Scout registration boundary."""
    claim = entry.get("bundle_claim") or {}
    retry = case.get("dynamic_account_retry") or {}
    sid, unit, sn = case.get("report_run_id"), case["execution_unit_id"], case["sn"]
    rid, owner = doc["run_id"], doc["owner_user_id"]
    if (not retry or not sid or not valid_record_store_id(retry.get(SCRIPT_STORE_KEY))
            or not case.get("runtime_account_selectors")
            or case.get("status") not in {"pending", "running"}
            or case.get("session_id") or case.get("attempt_id") or case.get("execution_started") in {"yes", "unknown"}
            or entry.get("state") != "reserved" or not entry.get("dynamic_account_requeue") or unresolved(doc, sn)
            or (claim.get("scout_session_id"), claim.get("execution_unit_id"), claim.get("sn"),
                claim.get("run_id"), claim.get("owner")) != (sid, unit, sn, rid, owner)
            or not claim.get("attempt_id") or db.get(ScoutRecord, sid) is not None):
        return False
    predecessor_sid = retry.get("previous_session_id")
    predecessor = db.get(ScoutRecord, predecessor_sid) if predecessor_sid else None
    if (predecessor is None or (predecessor.task_id, predecessor.owner_user_id, predecessor.sn, predecessor.node_id)
            != (rid, owner, sn, retry.get("node_id"))
            or predecessor.status not in records.TERMINAL or (predecessor.summary or {}).get("sealed") is not True
            or (predecessor.payload or {}).get("execution_unit_id") != unit
            or (predecessor.context or {}).get(SCRIPT_STORE_KEY) != retry.get(SCRIPT_STORE_KEY)
            or ((predecessor.context or {}).get("dynamic_account_resolution") or {}).get("state") != "requeued"):
        return False
    key = claim.get("bundle_reservation_key")
    reservation = db.get(DeviceReservation, key) if key else None
    epochs = claim.get("resource_epochs") or {}
    fences = db.query(ExecutionResource).filter_by(attempt_id=claim["attempt_id"]).all()
    if (reservation is None or reservation.run_id != rid or not epochs
            or {fence.resource_key: fence.epoch for fence in fences} != epochs
            or any((fence.run_id, fence.owner_user_id, fence.execution_unit_id, fence.sn, fence.state)
                   != (rid, owner, unit, sn, "held") for fence in fences)):
        return False
    accounts = []
    for fence in fences:
        if not fence.resource_key.startswith("account:"):
            continue
        account = db.get(PoolAccount, fence.detail.get("account_id"))
        lease = (account.lease or {}) if account else {}
        if (account is None or account.project_id != claim.get("project_id")
                or (lease.get("run_id"), lease.get("sn"), lease.get("session_id"),
                    lease.get("admission_unit_id"), lease.get("admission_attempt_id")) != (rid, sn, sid, unit, claim["attempt_id"])):
            return False
        accounts.append(account)
    if {account.id for account in accounts} != set((claim.get("account_slots") or {}).values()):
        return False
    from mino_nexus.resources import resource_settlement as settlement
    run = db.get(AppRegressionRun, rid)
    scope = settlement.capture(db, run=run, resources=fences, aliases={rid, sid}, indexed=[], sns={sn},
        whole_task=False, reservation_keys={key})
    settlement.commit(db, scope, actor=owner, verification_kind="never_submitted_dynamic_claim",
        request_id="unsubmitted:" + claim["attempt_id"],
        evidence={"scout_session_id": sid, "predecessor_session_id": predecessor_sid, "resource_epochs": epochs})
    entry.pop("bundle_claim")
    entry.update(state="waiting", reason_code="dynamic_account_wait", blockers=[])
    case.pop("attempt_deadline_at", None)
    case.pop("scout_admission_deadline_at", None)
    case.update(status="pending", execution_started="no", reason_code="dynamic_account_wait")
    return True


def recover_unsubmitted(run_id):
    """Restore the original queue position/deadline without touching registered attempts."""
    with run_store.locked():
        with session_scope() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            run = db.get(AppRegressionRun, run_id)
            if run is None or run.owner_user_id != require_user_id() or run.status not in {"running", "queued"}:
                return None
            doc = deepcopy(run.payload)
            if doc.get("cancel_requested"):
                return None
            queue = doc.get("resource_queue") or {}
            cases = {case["execution_unit_id"]: case for case in doc.get("cases", []) if case.get("execution_unit_id")}
            changed = False
            for entry in queue.values():
                unit = (entry.get("bundle_claim") or {}).get("execution_unit_id")
                if unit in cases:
                    changed = _unsubmitted_claim(db, doc, cases[unit], entry) or changed
            if not changed:
                return None
            if not any(entry["state"] == "reserved" for entry in queue.values()):
                doc["status"] = "queued"
            run.status, run.payload = doc["status"], doc
        run_store._cache_committed_locked(run_id, doc)
        run_store.notify_resource_change()
        return doc
