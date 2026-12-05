"""Exact, conditional and learned account prerequisites for formal script units."""
from datetime import datetime, timezone
import re
import time

from mino_nexus.models.pool_account import PoolAccount
from mino_nexus.models.execution_resource import ExecutionResource
from mino_nexus.records.write_state import protected
from mino_nexus.resources.accounts.app_scope import account_matches_app
from mino_nexus.resources.accounts.env_scope import account_matches_env
from mino_nexus.resources.accounts.runtime_wait import fact_scope, selectors_for_retry
from mino_nexus.resources.queue_deadline import expired

WAIT_REASONS = {"account_occupied", "account_isolated", "account_queue_ahead",
                "account_slot_no_match", "account_slots_distinct_unavailable"}
_REASON_ORDER = ("declared_account_unavailable", "account_isolated", "account_occupied", "account_queue_ahead",
                 "account_slot_no_match", "account_slots_distinct_unavailable")


def declared_account(case):
    if not case.get("script_path"):
        return ""
    value = (case.get("inputs") or {}).get("account_id")
    if value is not None and (not isinstance(value, str) or len(value) > 160):
        raise ValueError("declared_account_id_invalid")
    requirements = case.get("account_requirements")
    if not isinstance(requirements, dict):
        requirements = {}
    ids = {str(clause["value"]).strip() for clause in requirements.get("all") or []
           if isinstance(clause, dict) and clause.get("facet") in {"id", "account_id"}
           and clause.get("op", "eq") == "eq" and isinstance(clause.get("value"), str)
           and clause["value"].strip() not in {"", "unknown"}}
    if value and value.strip():
        ids.add(value.strip())
    if len(ids) > 1:
        raise ValueError("declared_account_id_conflict")
    return next(iter(ids), "")


def _slot_filter(raw):
    from mino_nexus.resources.accounts.account_facts import CLAUSE_OPS
    if set(raw) - {"all", "prefer"} or not raw.get("all"):
        raise ValueError("declared_account_slot_filter_invalid")
    for clauses in (raw.get("all"), raw.get("prefer", [])):
        if not isinstance(clauses, list) or len(clauses) > 16:
            raise ValueError("declared_account_slot_filter_invalid")
        for clause in clauses:
            if not isinstance(clause, dict) or set(clause) - {"facet", "op", "value"}:
                raise ValueError("declared_account_slot_filter_invalid")
            facet, op, value = clause.get("facet"), clause.get("op", "eq"), clause.get("value")
            if (not isinstance(facet, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", facet)
                    or not isinstance(op, str) or op not in CLAUSE_OPS
                    or not isinstance(value, str) or not value.strip() or len(value) > 160):
                raise ValueError("declared_account_slot_filter_invalid")
    return {"all": raw["all"], "prefer": raw.get("prefer", [])}


def declared_slots(case):
    if not case.get("script_path"):
        return {}, {}
    raw = (case.get("inputs") or {}).get("account_slots", {})
    if not isinstance(raw, dict) or len(raw) > 16:
        raise ValueError("declared_account_slots_invalid")
    fixed, filters = {}, {}
    for name, value in raw.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", name):
            raise ValueError("declared_account_slots_invalid")
        if isinstance(value, dict):
            filters[name] = _slot_filter(value)
        elif isinstance(value, str) and value.strip() and len(value) <= 160:
            fixed[name] = value.strip()
        else:
            raise ValueError("declared_account_slots_invalid")
    default = declared_account(case)
    if default:
        if fixed.get("default", default) != default:
            raise ValueError("declared_account_id_conflict")
        fixed["default"] = default
    if len(set(fixed) | set(filters)) > 16 or len(set(fixed.values())) != len(fixed):
        raise ValueError("declared_account_slots_duplicate_identity")
    return fixed, filters


def _slot_requirements(case, slot):
    conditions = (case.get("admission_account_filters") or {}).get(slot, {})
    base = (case.get("account_requirements") or {}) if slot == "default" else {}
    return {**base, "all": [*(base.get("all") or []), *conditions.get("all", [])],
            "prefer": [*(base.get("prefer") or []), *conditions.get("prefer", [])]}


def _slot_app(doc, case, slot):
    return (selectors_for_retry(case).get(slot) or {}).get("app_id") or doc.get("app_id") or ""


def _conditional_candidates(db, doc, case, *, wanted=None):
    from mino_nexus.resources.pool_account_store import _account_to_dict, _facets_for_account
    from mino_nexus.resources.resource_pool import account_facet_values_for_match, match_requirements
    from mino_nexus.resources.otp_resolve import account_row_matches_login_kind

    filters = case.get("admission_account_filters") or {}
    learned = selectors_for_retry(case)
    requirements = {slot: _slot_requirements(case, slot) for slot in filters}
    requirements.update(learned)
    if not requirements:
        return {}
    fixed = case.get("admission_account_slots") or {}
    project, env = doc["project_id"], doc.get("env_profile") or "test"
    query = db.query(PoolAccount).filter(PoolAccount.project_id == project, PoolAccount.locked == 0)
    if wanted is not None:
        query = query.filter(PoolAccount.id.in_(wanted))
    scored = {slot: [] for slot in requirements}
    scopes = {slot: fact_scope(req, doc.get("owner_user_id") or "") for slot, req in learned.items()}
    for row in query:
        if not account_matches_env(row, env):
            continue
        views = {}
        for slot, req in requirements.items():
            if not account_matches_app({"app_ids": row.app_ids or []}, _slot_app(doc, case, slot)):
                continue
            if (slot in fixed and fixed[slot] != row.id) or (req.get("env") and req["env"] != env):
                continue
            if slot in learned and req["project_id"] != project:
                continue
            scope = scopes.get(slot)
            scope_key = tuple(sorted(scope.items())) if scope else ()
            if scope_key not in views:
                facets = _facets_for_account(db, project, row.id, fact_scope=scope)
                view = {**_account_to_dict(row, facets), "env": env}
                views[scope_key] = (view, account_facet_values_for_match(view))
            view, values = views[scope_key]
            if values.get("health") in {"dirty", "quarantine", "bad"}:
                continue
            if req.get("login_kind") in {"email", "phone"} and not account_row_matches_login_kind(view, req["login_kind"]):
                continue
            ok, score, _ = match_requirements(values, req, field_defs=req.get("field_defs"))
            if ok:
                scored[slot].append((-score, row.id))
    return {slot: [aid for _, aid in sorted(rows)] for slot, rows in scored.items()}


def bundle_head(doc, entry):
    for sn in entry["sns"]:
        for case in doc.get("cases") or []:
            if case.get("sn") == sn and (case.get("status") or "pending") in {"pending", "running", "queued"}:
                return case
    return {}


def older_bundle(db, project, wanted, run_id, unit_id):
    """Return the requested accounts with a still-live predecessor on any device."""
    from mino_nexus.models.run import AppRegressionRun
    own = db.get(AppRegressionRun, run_id)
    own_doc = (own.payload or {}) if own is not None and unit_id else {}
    rank = own_doc.get("bundle_queue_rank")
    unit_order = next((case.get("bundle_order", 0) for case in own_doc.get("cases", [])
                       if case.get("execution_unit_id") == unit_id), 0)
    order = (rank if type(rank) is int else float("inf"), run_id, unit_order)
    ahead = set()
    from mino_nexus.resources.run_budget import remaining
    for run in db.query(AppRegressionRun).filter(AppRegressionRun.status.in_(("running", "queued"))):
        payload = run.payload or {}
        queued_rank = payload.get("bundle_queue_rank")
        if (payload.get("project_id") != project or payload.get("cancel_requested")
                or type(queued_rank) is not int or (queued_rank, run.run_id) > order[:2]):
            continue
        if (payload.get("execution_policy") or {}).get("run_wall_budget_sec") and remaining(payload) == 0:
            continue
        for entry in (payload.get("resource_queue") or {}).values():
            if (entry.get("mode") != "bundle" or entry.get("state") != "waiting" or expired(payload, entry)
                    or float(entry.get("not_before") or 0) > time.time()):
                continue
            head = bundle_head(payload, entry)
            if not head or (run.run_id == run_id and head.get("execution_unit_id") == unit_id):
                continue
            if (queued_rank, run.run_id, head.get("bundle_order", 0)) < order:
                ahead.update(wanted.intersection((head.get("admission_account_slots") or {}).values()))
                if ahead != wanted and (head.get("admission_account_filters") or selectors_for_retry(head)):
                    options = _conditional_candidates(db, payload, head, wanted=wanted - ahead)
                    ahead.update(aid for candidates in options.values() for aid in candidates)
                if ahead == wanted:
                    return ahead
    return ahead

def account_gate(db, doc, case):
    aid = case.get("admission_account_id")
    if not aid:
        return ""
    project = doc.get("project_id")
    account = db.get(PoolAccount, aid)
    if (account is None or account.project_id != project or account.locked
            or not account_matches_env(account, doc.get("env_profile") or "test")
            or not account_matches_app({"app_ids": account.app_ids or []}, doc.get("app_id") or "")):
        return "declared_account_unavailable"
    lease = account.lease or {}
    fence = db.get(ExecutionResource, f"account:{project}:{aid}")
    if fence and fence.state != "released":
        if fence.state == "isolated" or fence.expires_at <= time.time():
            return "account_isolated"
        # The only owned reservation this check can reuse is this exact unit.
        if (fence.run_id, fence.execution_unit_id, fence.attempt_id) != (
                doc["run_id"], case.get("execution_unit_id"), lease.get("admission_attempt_id")):
            return "account_occupied"
    if lease.get("run_id") and (lease.get("run_id"), lease.get("admission_unit_id")) != (
            doc["run_id"], case.get("execution_unit_id")):
        return "account_isolated" if protected(lease["run_id"], db=db, sn=lease.get("sn") or "") else "account_occupied"
    return ""


def plan_account_slots(db, doc, case, *, respect_queue=True):
    """Find a complete distinct assignment; write nothing until all slots can be claimed."""
    fixed = case.get("admission_account_slots") or {}
    candidates = {slot: [aid] for slot, aid in fixed.items()}
    candidates.update(_conditional_candidates(db, doc, case))
    reasons = {}
    for slot, rows in candidates.items():
        app_id = _slot_app(doc, case, slot)
        for aid in rows:
            key = (app_id, aid)
            if key not in reasons:
                reasons[key] = account_gate(db, {**doc, "app_id": app_id}, {**case, "admission_account_id": aid})
    ahead = set()
    if respect_queue:
        free = {aid for (_, aid), reason in reasons.items() if not reason}
        if free:
            ahead = older_bundle(db, doc["project_id"], free, doc["run_id"], case.get("execution_unit_id"))

    def blocked(slot, aid):
        return reasons[_slot_app(doc, case, slot), aid] or ("account_queue_ahead" if aid in ahead else "")

    options = {slot: [aid for aid in rows if not blocked(slot, aid)] for slot, rows in candidates.items()}
    blockers = []
    for slot, rows in candidates.items():
        if not options[slot]:
            reason = next((reason for reason in _REASON_ORDER if any(blocked(slot, aid) == reason for aid in rows)),
                          "account_slot_no_match")
            blockers.append({"kind": "account_slot", "slot": slot, "reason_code": reason})
    if blockers:
        return {}, blockers

    owners = {}
    def assign(slot, seen):
        for aid in options[slot]:
            if aid in seen:
                continue
            seen.add(aid)
            previous = owners.get(aid)
            if previous is None or assign(previous, seen):
                owners[aid] = slot
                return True
        return False

    for slot in sorted(options, key=lambda name: (len(options[name]), name)):
        if not assign(slot, set()):
            blockers.append({"kind": "account_slot", "slot": slot, "reason_code": "account_slots_distinct_unavailable"})
    return ({slot: aid for aid, slot in owners.items()} if not blockers else {}), blockers


def account_blocker_reason(blockers):
    reasons = {item["reason_code"] for item in blockers}
    return next((reason for reason in _REASON_ORDER if reason in reasons), "")


def bundle_account_gate(db, doc, case):
    return account_blocker_reason(plan_account_slots(db, doc, case)[1])


def group_account_wait(db, doc, sns):
    candidates = []
    for sn in sns:
        todo = [case for case in doc.get("cases") or [] if case.get("sn") == sn
                and (case.get("status") or "pending") == "pending"]
        if doc.get("platforms_by_sn", {}).get(sn, doc.get("platform")) != "web":
            todo = todo[:1]
        candidates.extend(todo)
    reasons = [bundle_account_gate(db, doc, case) if case.get("admission_account_slots") else account_gate(db, doc, case)
               for case in candidates]
    if reasons and all(reason in WAIT_REASONS for reason in reasons):
        return "account_isolated" if all(reason == "account_isolated" for reason in reasons) else "account_occupied"
    return ""


def claim_predeclared(doc, case, request, target, *, db=None, field_defs=None, assigned=None):
    """Use the normal atomic PoolAccount + ExecutionResource allocation."""
    from mino_nexus.resources import project_store
    from mino_nexus.resources.accounts.pool_templates import merged_pool_field_defs
    from mino_nexus.resources.pool_account_store import try_claim_account_lease
    from mino_nexus.resources.resource_pool import new_lease_record
    from mino_nexus.resources.resource_claim_tx import claim_failure_code

    project = request["project_id"]
    slots = assigned if assigned is not None else (case.get("admission_account_slots") or (
        {"default": case["admission_account_id"]} if case.get("admission_account_id") else {}))
    requirements = case.get("account_requirements") or {}
    if requirements and db is None:
        field_defs = {str(field["key"]): field for field in merged_pool_field_defs(project_store.project_env(project)) if field.get("key")}
    for slot, aid in sorted(slots.items()):
        learned = selectors_for_retry(case).get(slot)
        scope = learned or {}
        app_id = scope.get("app_id") or doc["app_id"]
        lease = new_lease_record(doc["run_id"], case_id=case["case_id"], sn=request["sn"],
            slot=slot, app_id=app_id, platform=scope.get("platform", target["platform"]),
            target_package=scope.get("package", target["package"]), env_surface=scope.get("surface", target["env_surface"]))
        lease.update(env=request["env"], session_id=case["report_run_id"],
                     admission_unit_id=case["execution_unit_id"], admission_attempt_id=request["attempt_id"])
        conditioned = slot in (case.get("admission_account_filters") or {})
        match = learned or (_slot_requirements(case, slot) if conditioned else (requirements or None) if slot == "default" else None)
        defs = scope["field_defs"] if learned else None if conditioned else field_defs
        overlay = fact_scope(learned, request["owner"]) if learned else None
        if not try_claim_account_lease(project, aid, lease, requirements=match, field_defs=defs,
                                       app_id=app_id, allocation_db=db, **({"fact_scope": overlay} if overlay else {})):
            request["blocked_slot"] = slot
            return False, claim_failure_code("declared_account_unavailable")
        if db is not None:
            db.flush()  # The next slot must see this attempt's staged device and domain epochs.
    return True, ""


def log(db, account, lease, action):
    from mino_nexus.models.resource_ops import ResourceAllocationLog
    db.add(ResourceAllocationLog(project_id=account.project_id, account_id=account.id,
        run_id=lease["run_id"], case_id=lease.get("case_id"), sn=lease.get("sn"), env=lease.get("env"),
        action=action, created_at=datetime.now(timezone.utc).isoformat(),
        message="正式执行固定账号准入", detail_json={"execution_unit_id": lease["admission_unit_id"]}))


def release_predeclared(db, resource):
    if not resource.resource_key.startswith("account:") or resource.state != "released":
        return False
    account = db.get(PoolAccount, resource.detail.get("account_id"))
    lease = (account.lease or {}) if account else {}
    if (not account or account.project_id != resource.project_id
            or lease.get("admission_unit_id") != resource.execution_unit_id
            or lease.get("admission_attempt_id") != resource.attempt_id
            or lease.get("run_id") != resource.run_id):
        return False
    account.lease = {}
    account.updated_at = int(datetime.now(timezone.utc).timestamp())
    log(db, account, lease, "lease_release")
    return True
