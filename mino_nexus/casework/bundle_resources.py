"""Transactional per-unit admission for device + declared account slots."""
from copy import deepcopy
import time

from sqlalchemy import text

from mino_nexus.casework import run_store
from mino_nexus.core.database import session_scope
from mino_nexus.models.device_reservation import DeviceReservation
from mino_nexus.models.execution_resource import ExecutionResource
from mino_nexus.models.resource_ops import DeviceResourceLease
from mino_nexus.models.run import AppRegressionRun
from mino_nexus.platform.identity import require_user_id
from mino_nexus.resources.accounts.admission import WAIT_REASONS, account_blocker_reason, bundle_head, claim_predeclared, plan_account_slots
from mino_nexus.resources.device_admission import ResourceBusy, _reserve_group, reap_terminal_reservations, target_wait_reason
from mino_nexus.resources.queue_deadline import QUEUE_TIMEOUT, expired, mark_expired, start_wait, wait_seconds
from mino_nexus.resources.resource_claim_tx import _claim, claim_in_transaction
from mino_nexus.resources.run_budget import remaining


class BundleBlocked(Exception):
    """Abort the savepoint, including any device reservation or earlier slot."""


_RETRY = WAIT_REASONS | {"resource_busy",
          "device_queue_ahead", "web_parallel_full", "resource_isolated", "resource_settlement_pending",
          "resource_held_by_other_attempt", "resource_device_lease_held", "resource_account_lease_held",
          "account_slot_scope_mismatch", "resource_state_isolated", "resource_lease_expired",
          "waiting_for_original_scout", "blocked_by_update", "bundle_in_use", "bundle_queue_ahead"}


def _release_in_transaction(db, doc, entry, *, unit=""):
    claim = entry.get("bundle_claim") or {}
    if not claim or unit and claim["execution_unit_id"] != unit:
        return False
    case = next((item for item in doc.get("cases") or [] if item.get("execution_unit_id") == claim["execution_unit_id"]), {})
    if not case or case.get("status") in {None, "pending", "running", "queued"}:
        return False
    if db.query(ExecutionResource).filter_by(run_id=doc["run_id"], sn=claim["sn"]).filter(
            ExecutionResource.state != "released").first():
        return False
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.records.write_state import unresolved
    from mino_nexus.resources.scout_record_store import release_evidence_confirmed, view
    receipt = db.get(ScoutRecord, case["report_run_id"])
    if receipt is not None:
        if receipt.task_id != doc["run_id"] or not release_evidence_confirmed(view(receipt)):
            return False
    elif case.get("execution_started") in {"yes", "unknown"}:
        return False
    if unresolved(doc, claim["sn"]) and not (receipt is not None and claim["platform"] == "web"):
        return False
    indexed = db.query(ScoutRecord).filter_by(task_id=doc["run_id"], sn=claim["sn"]).all()
    if any(not release_evidence_confirmed(view(record)) for record in indexed):
        return False
    for key, epoch in (claim.get("resource_epochs") or {}).items():
        if not key.startswith("device:"):
            continue
        fence = db.get(ExecutionResource, key)
        if (fence is None or fence.state != "released" or fence.epoch not in {epoch, epoch + 1} or
                (fence.run_id, fence.owner_user_id, fence.attempt_id, fence.execution_unit_id, fence.sn) !=
                (doc["run_id"], doc["owner_user_id"], claim["attempt_id"], claim["execution_unit_id"], claim["sn"])):
            return False
    from mino_nexus.resources import resource_settlement as settlement
    run = db.get(AppRegressionRun, doc["run_id"])
    holdings = db.query(ExecutionResource).filter_by(run_id=doc["run_id"], attempt_id=claim["attempt_id"]).all()
    scope = settlement.capture(db, run=run, resources=holdings, indexed=indexed,
        aliases={doc["run_id"], *(record.session_id for record in indexed)}, sns={claim["sn"]},
        whole_task=False, reservation_keys={claim["bundle_reservation_key"]})
    settlement.commit(db, scope, actor=run.owner_user_id, verification_kind="bundle_auxiliary_stop",
        request_id="bundle-aux:" + claim["attempt_id"],
        evidence={"execution_unit_id": claim["execution_unit_id"], "resource_attempt_id": claim["attempt_id"],
                  "resource_epochs": claim.get("resource_epochs") or {}})
    entry.pop("bundle_claim", None)
    entry.update(state="waiting" if bundle_head(doc, entry) else "done", reason_code="resource_bundle_queued", blockers=[])
    if entry["state"] == "waiting":
        start_wait(doc, entry)
    if not any(group["state"] == "reserved" for group in doc["resource_queue"].values()) and any(
            group["state"] == "waiting" for group in doc["resource_queue"].values()):
        doc["status"] = "queued"
    return True


def release_turn(run_id, group, unit):
    with run_store.locked():
        with session_scope() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            row = db.get(AppRegressionRun, run_id)
            if row is None or row.owner_user_id != require_user_id() or row.status not in {"running", "queued"}:
                return
            doc = deepcopy(row.payload)
            entry = (doc.get("resource_queue") or {}).get(group)
            if not entry or not _release_in_transaction(db, doc, entry, unit=unit):
                return
            row.status, row.payload = doc["status"], doc
        run_store._cache_committed_locked(run_id, doc)
        run_store.notify_resource_change()


def _try_turn(db, row, doc, group, unit, request, target, field_defs):
    entry = doc["resource_queue"][group]
    active = entry.get("bundle_claim") or {}
    if active.get("execution_unit_id") == unit:
        return deepcopy(active), ""
    if active and not _release_in_transaction(db, doc, entry):
        return None, "bundle_in_use"
    if entry["state"] == "expired" or expired(doc, entry):
        mark_expired(entry)
        return None, QUEUE_TIMEOUT
    case = bundle_head(doc, entry)
    if case.get("execution_unit_id") != unit:
        return None, "bundle_queue_ahead"
    sn = case["sn"]
    if case.get("dynamic_account_retry") and not case.get("runtime_account_selectors"):
        return None, "dynamic_account_selector_unavailable"
    policy = doc.get("execution_policy") or {}
    if policy.get("run_wall_budget_sec") and remaining(doc) == 0:
        return None, "batch_deadline_exceeded"
    assigned, blockers = plan_account_slots(db, doc, case)
    device_reason = target_wait_reason(db, doc, sn)
    if not device_reason and blockers:
        try:
            _reserve_group(db, doc, group, sn, entry["sns"], one_lane=True, probe=True)
        except ResourceBusy as exc:
            device_reason = exc.reason_code
    if device_reason:
        blockers.append({"kind": "device", "sn": sn, "reason_code": device_reason})
    entry["blockers"] = blockers
    if blockers:
        return None, account_blocker_reason(blockers) or device_reason

    claim = {**request, "account_slots": assigned, "scout_session_id": case["report_run_id"]}
    candidate = deepcopy(doc)
    try:
        with db.begin_nested():
            if expired(doc, entry):
                mark_expired(entry)
                return None, QUEUE_TIMEOUT
            reap_terminal_reservations(db, keep_run_id=doc["run_id"])
            claim["bundle_reservation_key"] = _reserve_group(db, doc, group, sn, entry["sns"], one_lane=True)
            next_entry = candidate["resource_queue"][group]
            # Publish to this transaction first so normal resource checks see the reservation.
            next_entry.update(state="reserved", reason_code="", bundle_claim=claim, blockers=[])
            next_entry.pop("not_before", None)
            candidate["status"] = "running"
            candidate_policy = candidate.get("execution_policy") or {}
            if not candidate_policy.get("run_wall_budget_sec") and candidate_policy.get("batch_budget_seconds"):
                candidate_policy["batch_deadline_at"] = max(float(candidate_policy.get("batch_deadline_at") or 0),
                                                           time.time() + candidate_policy["batch_budget_seconds"])
            row.status, row.payload = "running", deepcopy(candidate)
            token = _claim.set(claim)
            try:
                if assigned:
                    ok, reason = claim_predeclared(candidate, case, claim, target, db=db, field_defs=field_defs,
                                                   assigned=assigned)
                else:
                    ok = claim_in_transaction(db)
                    reason = claim.get("reason_code") or claim.get("reason") or "resource_bundle_unavailable"
                if not ok:
                    raise BundleBlocked(reason)
                if expired(doc, entry):
                    raise BundleBlocked(QUEUE_TIMEOUT)
                row.payload = deepcopy(candidate)
            finally:
                _claim.reset(token)
    except ResourceBusy as exc:
        if exc.reason_code == QUEUE_TIMEOUT:
            mark_expired(entry)
            return None, QUEUE_TIMEOUT
        entry["blockers"] = [{"kind": "device", "sn": exc.sn, "reason_code": exc.reason_code}]
        return None, exc.reason_code
    except BundleBlocked as exc:
        if str(exc) == QUEUE_TIMEOUT:
            mark_expired(entry)
            return None, QUEUE_TIMEOUT
        slot = claim.get("blocked_slot")
        entry["blockers"] = [{"kind": "account_slot", "slot": slot, "reason_code": str(exc)}] if slot else [
            {"kind": "resource", "reason_code": str(exc)}]
        return None, str(exc)
    doc.clear()
    doc.update(candidate)
    return claim, ""


def wait_turn(doc, group, case, request, target):
    run_id, unit = doc["run_id"], case["execution_unit_id"]
    field_defs = None
    if case.get("account_requirements") and (case.get("admission_account_slots") or {}).get("default"):
        from mino_nexus.resources import project_store
        from mino_nexus.resources.accounts.pool_templates import merged_pool_field_defs
        field_defs = {field["key"]: field for field in merged_pool_field_defs(
            project_store.project_env(request["project_id"])) if field.get("key")}

    while not run_store.task_cancelled(run_id):
        with run_store.locked():
            if run_store.task_cancelled(run_id):
                return False, "task_cancelled"
            changed = False
            with session_scope() as db:
                db.execute(text("BEGIN IMMEDIATE"))
                row = db.get(AppRegressionRun, run_id)
                if (row is None or row.owner_user_id != require_user_id() or row.status not in {"running", "queued"}
                        or (row.payload or {}).get("cancel_requested")):
                    return False, "task_cancelled"
                current = deepcopy(row.payload)
                original = deepcopy(current)
                claim, reason = _try_turn(db, row, current, group, unit, request, target, field_defs)
                if not claim and reason in _RETRY:
                    current["resource_queue"][group]["reason_code"] = reason
                if current != original:
                    row.status, row.payload = current["status"], current
                    changed = True
            if changed:
                run_store._cache_committed_locked(run_id, current)
                run_store._notify_resource_changed_locked()
            if claim:
                request.clear()
                request.update(claim)
                return True, ""
            if reason not in _RETRY:
                return False, reason
            entry = current["resource_queue"][group]
            epoch = run_store.resource_change_epoch()
            delay = wait_seconds(current, entry) if entry["state"] == "waiting" else 2
        from mino_nexus.core.execution_pulse import yield_wait
        yield_wait()
        run_store.wait_resource_change_since(epoch, delay)
    return False, "task_cancelled"
