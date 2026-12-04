"""Agent investigation records. Pure transitions; never execute or admit cases."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import hashlib
import json
import re
from typing import Any

STAGES = ("analysis", "authoring", "preparation", "verification")
OUTCOMES = ("progress", "blocked", "complete", "failed", "deferred")
VERIFICATION_NOTE = "Agent progress is not a test verdict; verify assertions in the original Scout task."
DONE_STATUSES = {"implemented", "path_validated", "formal_verified"}
TERMINAL_STATUSES = set()
DISPOSITIONS = {"verified", "product_mismatch", "bug", "accepted_difference", "script_repair", "source_repair",
                "precondition_creatable", "precondition_historical", "build_mismatch", "unconfirmed"}
FINDING_FIELDS = ("finding_id", "kind", "strict", "case_id", "title", "steps", "case_text", "expected", "actual", "evidence")
SOURCE_FIELDS = {"provider", "source_id", "kind", "url", "reference", "spreadsheet_token", "sheet_id", "range", "revision", "content_hash", "requirement_id"}


def text(value: Any, name: str, limit: int = 2000, required: bool = True) -> str:
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError(f"Invalid {name}")
    return value.strip()


def facts(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)) or len(value) > 64:
        raise ValueError("Invalid evidence")
    return sorted({text(item, "evidence") for item in value})


def unit_list(value: Any, name: str, required: bool = True) -> list[str]:
    if not isinstance(value, list) or len(value) > 1000 or (required and not value):
        raise ValueError(f"Invalid {name}")
    units = [text(item, name, 128) for item in value]
    if len(units) != len(set(units)):
        raise ValueError(f"Duplicate {name}")
    return sorted(units)


def workflow_source(value: Any) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not value or set(value) - SOURCE_FIELDS:
        raise ValueError("Invalid source")
    source = {}
    for key, raw in value.items():
        if key == "revision" and type(raw) is int:
            source[key] = str(raw)
        elif isinstance(raw, str):
            source[key] = text(raw, f"source.{key}", 2000, required=key != "requirement_id")
        else:
            raise ValueError("Invalid source")
    if not source.get("kind") or not (source.get("url") or source.get("reference")):
        raise ValueError("Source requires kind and url/reference")
    return source


def _time(value: str) -> float:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("Timestamp must include timezone")
        return parsed.timestamp()
    except (TypeError, AttributeError, ValueError, OverflowError, OSError) as exc:
        raise ValueError("Invalid investigation timestamp") from exc


def investigation_budget(state, field):
    overrides = state.get("testing_control", {}).get("investigation_budgets", {})
    if field in overrides:
        return overrides[field]
    if field == "time_budget_policy":
        return state.get(field, "advisory")
    hard_fields = state.get("hard_attempt_budget_fields", ("stage_budget", "total_budget"))
    return state[field] if field in hard_fields else None


def investigation_remaining(state, field, used):
    limit = investigation_budget(state, field)
    return None if limit is None else max(0, limit - used)


def time_budget(state: dict, now: str) -> dict:
    _time(now)
    spent, per_stage, overdue = 0.0, {}, []
    for attempt in state["attempts"]:
        duration = max(0.0, _time(attempt.get("finished_at") or now) - _time(attempt["started_at"]))
        spent += duration
        key = (attempt["unit"], attempt["stage"])
        per_stage[key] = per_stage.get(key, 0.0) + duration
    stage_limit = state.get("stage_time_budget_sec", 1800)
    total_limit = state.get("total_time_budget_sec", max(14400, len(state.get("expected_units", state["units"])) * 600))
    for attempt in state["attempts"]:
        if not attempt["outcome"] and (per_stage[(attempt["unit"], attempt["stage"])] >= stage_limit or spent >= total_limit):
            overdue.append({"unit": attempt["unit"], "stage": attempt["stage"], "attempt_id": attempt["attempt_id"],
                            "task_id": attempt["task_id"], "next": "report_and_reconcile_active_attempt"})
    return {"stage_limit_sec": stage_limit, "total_limit_sec": total_limit,
            "used_sec": round(spent, 3), "remaining_sec": round(max(0.0, total_limit - spent), 3),
            "stages": [{"unit": unit, "stage": stage, "used_sec": round(used, 3),
                        "remaining_sec": round(max(0.0, stage_limit - used), 3)}
                       for (unit, stage), used in sorted(per_stage.items())],
            "overdue_attempts": overdue, "exhausted": spent >= total_limit,
            "policy": investigation_budget(state, "time_budget_policy"), "decision_owner": "agent",
            "guidance": ("Elapsed investigation time denies new starts; read, reconcile and finish existing attempts remain available." if investigation_budget(state, "time_budget_policy") == "hard" else "Review progress and new evidence before continuing; elapsed time alone does not deny execution. Active attempts, unknown writes, attempt limits and repeated blockers remain guarded."),
            "measured_at": now, "scope": "summed_investigation_elapsed_including_waits"}


def _fold_wording(value: str) -> str:
    return "".join(ch for ch in str(value).casefold() if not ch.isspace())


def _wording_parts(value: str) -> list[str]:
    parts = [value]
    parts += re.findall(r"[「『\"“']([^」』\"”']+)[」』\"”']", value)
    parts += re.split(r"[/／|]", value)
    return [part.strip() for part in parts if part and part.strip()]


def wording_only_difference(expected: str, actual: str) -> bool:
    """Spacing, case, or joined words. Not a different title and not a substring."""
    if str(expected).strip() == str(actual).strip():
        return False
    folds = []
    for source, other in ((expected, actual), (actual, expected)):
        other_fold = _fold_wording(other)
        for part in _wording_parts(source):
            folded = _fold_wording(part)
            if len(folded) < 8:
                continue
            if folded == other_fold:
                folds.append(folded)
    return bool(folds)


def normalize_finding(value: Any, expected: list[str]) -> dict:
    """A review draft. It stays editable and is never a submitted defect."""
    if not isinstance(value, dict) or set(value) - set(FINDING_FIELDS) - {"status", "standard_fields", "reason", "expected_revision"} or set(FINDING_FIELDS) - set(value):
        raise ValueError("Invalid finding")
    if value.get("status") not in (None, "editing"):
        raise ValueError("Finding stays in editing; it is not submitted")
    kind = value["kind"]
    if kind not in {"bug", "accepted_difference", "build_gap", "historical_gap", "precondition_gap"} or type(value["strict"]) is not bool:
        raise ValueError("Invalid finding kind")
    if value["strict"] and kind != "bug":
        raise ValueError("Required copy or UI position cannot be recorded as an accepted difference")
    if kind == "bug" and not value["strict"] and any(wording_only_difference(value.get(key, ""), value.get("actual", "")) for key in ("expected", "case_text")):
        raise ValueError("Spacing, case, or joined words are an accepted difference, not a defect")
    case_id = text(value["case_id"], "case_id", 128)
    if case_id not in expected:
        raise ValueError("Finding case is outside locked scope")
    evidence = facts(value["evidence"])
    if kind == "bug" and not evidence:
        raise ValueError("Bug draft requires screenshot or evidence reference")
    return {"finding_id": text(value["finding_id"], "finding_id", 128), "kind": kind, "strict": value["strict"],
            "case_id": case_id, "title": text(value["title"], "title", 300), "steps": text(value["steps"], "steps"),
            "case_text": text(value["case_text"], "case_text"), "expected": text(value["expected"], "expected"),
            "actual": text(value["actual"], "actual"), "evidence": evidence, "status": "editing", "submitted": False}


def _store_finding(state: dict, raw: Any, now: str) -> dict:
    expected = state.get("expected_units") or state.get("units") or []
    finding = normalize_finding(raw, expected)
    rows = state.setdefault('findings', [])
    prior = next((item for item in rows if item['finding_id'] == finding['finding_id']), None)
    content_fields = deepcopy(raw.get('standard_fields') or {})
    if prior and all(prior.get(k) == v for k, v in finding.items()) and prior.get('standard_fields', {}) == content_fields:
        return prior
    if prior:
        if prior.get('status') != 'editing' or prior.get('submitted'):
            raise ValueError('Finding stays in editing; it is not submitted')
        if raw.get('expected_revision') != prior.get('revision', 1):
            raise ValueError('finding_revision_conflict')
    from mino_nexus.contract.quality_standards import validate
    profile = (prior or {}).get('standard') or (state.get('standards') or {}).get('defect')
    if profile and finding['kind'] == 'bug':
        content = {**content_fields, **{k: finding[k] for k in ('title', 'steps', 'expected', 'actual', 'evidence')}}
        validation = validate(profile, content, 'update' if prior else 'create', raw.get('reason', ''))
        if not validation['valid']:
            raise ValueError('standard_validation_failed:' + str(validation['issues']))
        finding.update(standard=deepcopy(profile), standard_fields=content_fields, validation=validation)
    history = deepcopy((prior or {}).get('history', []))
    if prior:
        history.append({k: deepcopy(v) for k, v in prior.items() if k != 'history'})
    finding.update(revision=(prior or {}).get('revision', 1 if prior else 0) + 1, history=history,
                   reason=raw.get('reason', ''), created_at=(prior or {}).get('created_at', now), updated_at=now)
    if prior:
        prior.clear()
        prior.update(finding)
        return prior
    rows.append(finding)
    return rows[-1]


def help_request(value: Any, expected: list[str], unit: str) -> dict | None:
    if value is None:
        return None
    from mino_nexus.contract.agent_question_policy import internal_question
    if isinstance(value, dict) and internal_question(value.get("missing")):
        raise ValueError("agent_internal_parameter_requires_repair_not_user_question")
    keys = {"question", "missing", "checked_sources", "affected_units"}
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError("Help request requires question, missing, checked_sources and affected_units")
    affected = unit_list(value["affected_units"], "affected_units")
    if unit not in affected or not set(affected) <= set(expected):
        raise ValueError("Help request affected_units must include this unit and belong to expected_units")
    return {"question": text(value["question"], "question"), "missing": text(value["missing"], "missing"),
            "checked_sources": facts(value["checked_sources"]), "affected_units": affected}


def _latest(attempts: list[dict], unit: str, stage: str) -> dict | None:
    history = [a for a in attempts if a["unit"] == unit and a["stage"] == stage]
    return history[-1] if history else None


def _unit_state(attempts: list[dict], unit: str) -> dict:
    unit_attempts = [(index, attempt) for index, attempt in enumerate(attempts) if attempt["unit"] == unit]
    if not unit_attempts:
        return {"status": "pending", "implemented": False, "path_validated": False, "formal_verified": False, "terminal": False}
    _, latest = unit_attempts[-1]
    authoring_done = max((index for index, attempt in unit_attempts
                          if attempt["stage"] == "authoring" and attempt["outcome"] == "complete"), default=-1)
    implemented = authoring_done >= 0
    verification = next((attempt for index, attempt in reversed(unit_attempts)
                         if attempt["stage"] == "verification"), None)
    verification_index = next((index for index, attempt in reversed(unit_attempts)
                               if attempt["stage"] == "verification"), -1)
    repair_index = max((index for index, attempt in unit_attempts if attempt.get('repair_script')), default=-1)
    formal_verified = bool(
        implemented
        and verification
        and verification_index > max(authoring_done, repair_index)
        and verification["outcome"] == "complete"
        and verification["task_id"]
    )
    preparation_index = next((index for index, attempt in reversed(unit_attempts)
                              if attempt["stage"] == "preparation" and attempt["outcome"] == "complete"), -1)
    validation_index = max(
        preparation_index,
        verification_index if verification and verification["outcome"] == "complete" else -1,
    )
    path_validated = bool(implemented and validation_index > max(authoring_done, repair_index))
    terminal = latest["outcome"] in TERMINAL_STATUSES
    if terminal:
        status = latest["outcome"]
    elif formal_verified:
        status = "formal_verified"
    elif path_validated:
        status = "path_validated"
    elif implemented:
        status = "implemented"
    else:
        status = "in_progress"
    return {"status": status, "implemented": implemented, "path_validated": path_validated,
            "formal_verified": formal_verified, "terminal": terminal}


def _unit_status(attempts: list[dict], unit: str) -> str:
    return _unit_state(attempts, unit)["status"]


def _classified(attempts: list[dict], unit: str) -> str:
    """Latest formal disposition. A later authoring or preparation completion reopens that unit."""
    last_index = -1
    disposition = ""
    for index, attempt in enumerate(attempts):
        if attempt.get("unit") != unit or attempt.get("stage") != "verification" or not attempt.get("outcome"):
            continue
        last_index = index
        disposition = str(attempt.get("disposition") or "")
        if not disposition and attempt["outcome"] == "complete":
            disposition = "verified"
    if last_index < 0:
        return ""
    later = attempts[last_index + 1:]
    if disposition in {"script_repair", "accepted_difference"} and any(
            item.get("unit") == unit and item.get("stage") == "authoring" and item.get("outcome") == "complete" for item in later):
        return "script_rerun"
    if disposition == "precondition_creatable" and any(
            item.get("unit") == unit and item.get("stage") == "preparation" and item.get("outcome") == "complete" for item in later):
        return "ready_to_verify"
    return disposition


_CLOSED = {"bug", "product_mismatch"}


def _effective(attempts: list[dict], unit: str, observed: dict, receipts=None) -> str:
    raw = str(observed.get(unit) or '')
    if not raw:
        return _classified(attempts, unit)
    rows = (receipts or {}).get(unit, [])
    timestamps = [r.get('finished_at') or r.get('admitted_at') for r in rows]
    watermark = max((_time(t) for t in timestamps if t), default=float('inf'))
    later = [a for a in attempts if a.get('unit') == unit and a.get('outcome') == 'complete'
             and a.get('finished_at') and _time(a['finished_at']) > watermark]
    if raw in {'script_repair', 'accepted_difference', 'verified', 'product_mismatch', 'bug'} and any(a['stage'] == 'authoring' for a in later):
        return 'script_rerun'
    if raw in {'precondition_creatable', 'build_mismatch'} and any(a['stage'] == 'preparation' for a in later):
        return 'ready_to_verify'
    return raw


def _scope(state: dict) -> dict:
    """The source scope and this workflow's declared run scope are different facts."""
    expected = list(state.get("expected_units") or state["units"])
    selection = state.get("selection")
    if isinstance(selection, dict) and selection.get("kind") in {"full", "smoke"}:
        kind = selection["kind"]
        selected = [unit for unit in selection.get("case_ids") or [] if unit in expected]
        reason = str(selection.get("reason") or "")
    else:
        kind, selected, reason = "full", list(expected), ""
    return {"kind": kind, "selected": selected, "reason": reason, "expected": expected}


def pending_impact_units(state: dict) -> set[str]:
    pending = set()
    for impact in state.get("testing_impacts", []):
        created = datetime.fromisoformat(impact["created_at"].replace("Z", "+00:00"))
        for unit in impact.get("affected_units") or []:
            repaired = any(attempt["unit"] == unit and attempt["stage"] == "authoring"
                           and attempt.get("outcome") == "complete" and attempt.get("finished_at")
                           and datetime.fromisoformat(attempt["finished_at"].replace("Z", "+00:00")) >= created
                           for attempt in state.get("attempts", []))
            if not repaired:
                pending.add(unit)
    return pending


def _script_repair_attempts(state):
    latest = {}
    for attempt in state['attempts']:
        if attempt['stage'] == 'authoring' and (attempt.get('repair_script') or attempt['unit'] in latest):
            latest[attempt['unit']] = attempt
    return latest


def _fresh_script_receipt(state, attempt, row):
    finished = attempt.get('finished_at')
    context = (state.get('task_contexts') or {}).get(row.get('task_id')) or {}
    admitted = context.get('admitted_at')
    return bool(attempt.get('outcome') == 'complete' and finished and admitted
                and context.get('sequence', 0) > attempt.get('repair_admission_sequence', 0)
                and _time(admitted) >= _time(finished))


def _mask_script_receipts(state, receipts, repairs):
    for unit, attempt in repairs.items():
        for row in receipts.get(unit, []):
            if not _fresh_script_receipt(state, attempt, row):
                row.update(judged=False, script_repair_stale=True)


def _pending_script_repairs(state, receipts, planned):
    """Every required admission must postdate the latest repair completion."""
    pending = {}
    for unit, attempt in _script_repair_attempts(state).items():
        rows = list(receipts.get(unit) or [])
        if planned:
            parts = {p['part_id'] for p in state['testing_plan']['parts']
                     if any(r['case_id'] == unit for r in p['rows'])}
            for part in planned['parts']:
                if part['part_id'] in parts:
                    required = [r for r in part['receipts'] if r['unit'] == unit]
                    rows.extend(required or [{}])
        if not rows or not all(_fresh_script_receipt(state, attempt, row) for row in rows):
            pending[unit] = attempt
    return pending


def _repair_plan_progress(state, planned, repairs):
    """Keep historical receipt identities, but exclude stale script judgments."""
    affected = {p['part_id']: {r['case_id'] for r in p['rows']} & repairs.keys()
                for p in state['testing_plan']['parts']}
    for part in planned['parts']:
        units = affected[part['part_id']]
        if not units:
            continue
        stale_units = set()
        for row in part['receipts']:
            if row['unit'] in units and not _fresh_script_receipt(state, repairs[row['unit']], row):
                row.update(judged=False, script_repair_stale=True)
                stale_units.add(row['unit'])
        if not stale_units:
            continue
        part['script_repairs_pending'] = sorted(stale_units)
        part.update(testing_closed=False, all_verified=False)
        part['judged'] = sum(bool(r.get('judged') and r.get('evidence_bound')
                                  and not r.get('resource_isolated') and not r.get('business_baseline_pending')
                                  and r.get('execution_started') != 'unknown') for r in part['receipts'])
        part['passed'] = sum(bool(r.get('judged') and r.get('evidence_bound')
                                  and r.get('status') == 'passed' and r.get('disposition') == 'verified')
                             for r in part['receipts'])
        part['remaining'] = part['expected'] - part['judged']
    if any(affected.values()):
        planned.update(testing_closed=False, all_verified=False, requirement_all_verified=False,
                       judged=sum(p['judged'] for p in planned['parts']),
                       passed=sum(p['passed'] for p in planned['parts']))
        # An unfinished repair cannot advertise a frozen-script dispatch.
        active = {pid for pid, units in affected.items()
                  if any(repairs[u].get('outcome') != 'complete' for u in units)}
        planned['next_actions'] = [a for a in planned['next_actions'] if a['part_id'] not in active]


def _pending_business_gaps(state):
    return [{"gap_id": key, **deepcopy(gap)} for key, gap in state.get('business_gaps', {}).items()
            if gap.get('status') != 'resolved']


def _business_gap_units(state, gap):
    return (state.get('expected_units', state.get('units', []))
            if gap.get('blocks_task') or not gap.get('affected_units') else gap['affected_units'])


def _pending_native_writes(state):
    writes = state.get('native_writes', {})
    reconciled = {r.get('reconciles_request_id') for r in writes.values() if r.get('status') == 'verified'}
    return [deepcopy(row) for key, row in writes.items() if row.get('status') == 'unknown' and key not in reconciled]


def _business_attention(state, progress):
    from mino_nexus.contract.case_first import project
    gaps = _pending_business_gaps(state)
    if not gaps:
        return project(state, progress)
    scoped = {g['gap_id']: {**g, 'affected_units': _business_gap_units(state, g)} for g in gaps}
    attention = project({**state, 'business_gaps': scoped}, progress)
    affected = {u for g in scoped.values() for u in g['affected_units']}
    attention['blocked_case_ids'] = [u for u in attention['source_order']
                                     if u in affected or u in attention['blocked_case_ids']]
    attention['preparation_units'] = [u for u in attention['preparation_units'] if u not in affected]
    # Original attempts and uncertain writes are reconciled before business answers.
    active = next((a for a in reversed(state.get('attempts', []))
                   if not a.get('outcome') and a['unit'] in attention['source_order']), None)
    safety = next((a for a in progress.get('next_actions', [])
                   if a.get('dependencies') and a['unit'] in attention['source_order']), None)
    if active:
        attention.update(current_case_id=active['unit'], all_waiting=False,
                         next_action={'action': 'read_existing_attempt', **{k: active[k] for k in ('unit', 'stage', 'attempt_id', 'task_id')}})
    elif safety:
        attention.update(current_case_id=safety['unit'], next_action=deepcopy(safety), all_waiting=False)
    elif not attention['current_case_id'] or (attention.get('next_action') or {}).get('action') == 'waiting_business_answer':
        attention.update(all_waiting=True, next_action={**(attention.get('next_action') or {}),
                         'action': 'waiting_business_answer', 'tool': 'agent_task_inbox'})
    return attention


def coverage(state: dict) -> dict:
    scope = _scope(state)
    expected = state["expected_units"] if "expected_units" in state else state["units"]
    selected = set(scope["selected"])
    declared = set(state["units"])
    attempts = state["attempts"]
    business_gaps = _pending_business_gaps(state)
    gaps_by_unit = {}
    for gap in business_gaps:
        for unit in _business_gap_units(state, gap):
            gaps_by_unit.setdefault(unit, []).append(gap)
    gap_units = set(gaps_by_unit)
    observed = state.get("observed_dispositions") or {}
    states = {unit: _unit_state(attempts, unit) for unit in expected}
    kinds = {unit: _effective(attempts, unit, observed, state.get("execution_receipts")) for unit in expected}
    from mino_nexus.contract.workflow_results import obligation_progress, current_formal_index, business_progress
    receipts = current_formal_index(state)
    if state.get('testing_plan'):
        for unit, rows in receipts.items():
            if rows and all(r.get('status') == 'passed' and r.get('disposition') == 'verified' for r in rows):
                kinds[unit] = 'verified'
            elif rows and all(r.get('judged') for r in rows) and any(r.get('disposition') in {'product_mismatch', 'bug'} for r in rows):
                kinds[unit] = 'product_mismatch'
    from mino_nexus.contract.testing_plan import progress as testing_progress
    planned = testing_progress(state)
    repairs = _pending_script_repairs(state, receipts, planned)
    for unit, attempt in repairs.items():
        kinds[unit] = 'script_rerun' if attempt.get('outcome') == 'complete' else 'script_repair'
    _mask_script_receipts(state, receipts, repairs)
    obligations = obligation_progress(state)
    if repairs:
        for atom in obligations['items']:
            if atom['unit'] in repairs and not _fresh_script_receipt(state, repairs[atom['unit']], atom):
                atom.update(status='not_run', script_repair_stale=True)
        obligations['pending'] = [deepcopy(a) for a in obligations['items'] if a['status'] not in {'pass', 'fail'}]
        for status in ('pass', 'fail', 'unknown', 'not_run'):
            obligations['counts'][status] = sum(a['status'] == status for a in obligations['items'])
    pending_dependencies = [d for d in state.get('dependencies', []) if d['status'] != 'resolved']
    pending_units = {d['unit'] for d in pending_dependencies}
    pending_by_unit, dependencies_by_unit = {}, {}
    for atom in obligations['pending']:
        pending_by_unit.setdefault(atom['unit'], []).append(atom)
    for dependency in pending_dependencies:
        dependencies_by_unit.setdefault(dependency['unit'], []).append(dependency)
    atom_pending = set(pending_by_unit) if state.get('obligation_index') else set()
    verified = {unit: unit not in pending_units | atom_pending and kinds[unit] == "verified" and bool(receipts.get(unit)) and all(
        row.get("status") == "passed" and row.get("disposition") == "verified" for row in receipts[unit]) for unit in expected}
    closed = {unit: unit not in pending_units | atom_pending and bool(receipts.get(unit)) and all(row.get("judged") for row in receipts[unit])
              and not any(r.get("resource_isolated") or r.get("execution_started") == "unknown"
                          or r.get("business_baseline_pending") for r in receipts[unit]) and (verified[unit] or kinds[unit] in _CLOSED) for unit in expected}
    for unit in expected:
        if receipts.get(unit) and all(r.get('implemented') for r in receipts[unit]):
            states[unit]['implemented'] = True
    missing = [unit for unit in expected if not states[unit]["implemented"] and not closed[unit] and not verified[unit]]
    verification_missing = [unit for unit in expected if not verified[unit] and not closed[unit]]
    blocked = [unit for unit in expected if not verified[unit] and (
        kinds[unit] not in {"", "unconfirmed"} or any(a["unit"] == unit and a.get("outcome") in {"blocked", "failed", "deferred"} for a in attempts))]
    groups = {name: [unit for unit in expected if kinds[unit] == name] for name in (
        "product_mismatch", "bug", "accepted_difference", "script_repair", "source_repair", "precondition_creatable",
        "precondition_historical", "build_mismatch", "script_rerun", "ready_to_verify", "unconfirmed")}
    implementation_complete = not missing
    verification_complete = not verification_missing
    # Unfixed scripts and creatable prerequisites are not formal reruns. Repaired scripts are.
    next_actions = []
    active_units = {a["unit"] for a in attempts if not a.get("outcome")}
    action_kinds = {"script_repair": ("authoring", "repair_script"), "source_repair": ("analysis", "repair_source"),
                    "accepted_difference": ("analysis", "review_difference"), "precondition_creatable": ("preparation", "prepare_data"),
                    "precondition_historical": ("preparation", "request_historical_sample"), "build_mismatch": ("preparation", "prepare_build"),
                    "product_mismatch": ("analysis", "review_remaining_assertions"),
                    "bug": ("analysis", "review_remaining_assertions")}
    for unit in expected:
        if (closed[unit] and unit not in gap_units) or unit in active_units:
            continue
        stage, action = action_kinds.get(kinds[unit], ("authoring", "implement") if unit in missing else ("verification", "run_formal"))
        unknown = [a["task_id"] for a in attempts if a["unit"] == unit and a.get("write_outcome") == "unknown" and a["attempt_id"] not in state.get("resolutions", {})]
        unknown += [r['task_id'] for r in receipts.get(unit, []) if r.get('resource_isolated') or r.get('execution_started') == 'unknown' or r.get('business_baseline_pending')]
        unknown = sorted(set(unknown))
        dependencies = dependencies_by_unit.get(unit, [])
        if dependencies:
            stage, action = "preparation", "resume_dependency" if all(d["status"] in {"ready", "resuming", "cleanup"} for d in dependencies) else "wait_dependency"
        if unknown:
            stage, action = "preparation", "reconcile_original_attempt"
        gaps = gaps_by_unit.get(unit, [])
        if gaps and not unknown and not dependencies:
            stage, action = 'verification', ('verify_business_answer'
                if any(g['status'] in {'answered', 'acknowledged'} for g in gaps) else 'waiting_business_answer')
        next_actions.append({"unit": unit, "stage": stage, "action": action, "reason": kinds[unit] or "pending",
                             "dependencies": unknown, "dependency_records": deepcopy(dependencies), "pending_obligations": pending_by_unit.get(unit, []), "targets": receipts.get(unit, [])})
    next_actions.sort(key=lambda row: row["action"] == "wait_dependency")
    next_units = [row["unit"] for row in next_actions if row["action"] != "wait_dependency"][:10]
    implemented = sum(states[unit]["implemented"] for unit in expected)
    formal_verified = sum(verified[unit] for unit in expected)
    disposition_counts = {name: len(units) for name, units in groups.items()}
    disposition_counts["verified"] = formal_verified
    smoke = scope["kind"] == "smoke"
    # A smoke selection can never close the requirement: the untouched rows are
    # still unverified source scope, not "not applicable".
    testing_closed = (not smoke and bool(expected) and all(closed.values())
                      and not any(not a.get("outcome") for a in attempts) and not any(
        a.get("write_outcome") == "unknown" and a["attempt_id"] not in state.get("resolutions", {}) for a in attempts))
    if planned:
        _repair_plan_progress(state, planned, repairs)
        from mino_nexus.contract.testing_plan import required_units
        applicable_units = required_units(state)
        missing = [u for u in missing if u in applicable_units]
        verification_missing = [u for u in verification_missing if u in applicable_units]
        next_actions = [r for r in next_actions if r['unit'] in applicable_units]
        next_units = [r['unit'] for r in next_actions if r['action'] != 'wait_dependency'][:10]
        testing_closed = planned['testing_closed'] and not any(not a.get('outcome') for a in attempts) and not any(
            a.get('write_outcome') == 'unknown' and a['attempt_id'] not in state.get('resolutions', {}) for a in attempts)
        if business_gaps:
            planned.update(testing_closed=False, all_verified=False, requirement_all_verified=False)
            planned['next_actions'] = [a for a in planned['next_actions'] if not any(
                gap_units.intersection(t.get('case_ids', [])) for t in a.get('run', {}).get('script_targets', []))]
        planned['unresolved_business_gaps'] = len(business_gaps)
    verification_missing = [u for u in expected if u in verification_missing or u in gap_units]
    verification_complete = not verification_missing and not business_gaps
    next_units = [a['unit'] for a in next_actions if a['action'] not in {'wait_dependency', 'waiting_business_answer'}][:10]
    testing_closed = testing_closed and not business_gaps
    return {
        'business_progress': business_progress(state, by_unit=receipts),
        **({'testing_plan': planned, 'cumulative_all_verified': not business_gaps and not smoke and bool(expected) and formal_verified == len(expected) and not blocked,
            'requirement_all_verified': planned['requirement_all_verified'], 'next_plan_actions': planned['next_actions']} if planned else {}),
        "scope_kind": scope["kind"],
        "selected": len(scope["selected"]),
        "selected_units": sorted(scope["selected"]),
        "selection_reason": scope["reason"],
        "smoke_cannot_close_full": smoke,
        "partial_batches": len(state.get("partial_batches") or {}),
        "obligations": obligations,
        "pending_dependencies": deepcopy(pending_dependencies),
        "expected": len(expected),
        "declared": sum(unit in declared for unit in expected),
        "implemented": implemented,
        "path_validated": sum(states[unit]["path_validated"] for unit in expected),
        "formal_verified": formal_verified,
        "unresolved_business_gaps": len(business_gaps),
        "business_gap_units": [u for u in expected if u in gap_units],
        "delivery_blocked": not testing_closed or bool(_pending_native_writes(state)),
        "blocked": len(blocked),
        "missing": missing,
        "verification_missing": verification_missing,
        "blocked_units": blocked,
        "product_mismatch": groups["product_mismatch"],
        "bugs": groups["bug"],
        "accepted_differences": groups["accepted_difference"],
        "script_repair": groups["script_repair"],
        "script_rerun": groups["script_rerun"],
        "script_repairs_pending": sorted(repairs),
        "source_repair": groups["source_repair"],
        "prepare_units": groups["precondition_creatable"],
        "historical_units": groups["precondition_historical"],
        "build_mismatch": groups["build_mismatch"],
        "ready_to_verify": groups["ready_to_verify"],
        "disposition_counts": disposition_counts,
        "testing_closed": testing_closed,
        "implementation_complete": implementation_complete,
        "verification_complete": verification_complete,
        "all_implemented": bool(expected) and implemented == len(expected),
        "all_verified": not business_gaps and (testing_closed and planned['all_verified'] if planned else not smoke and bool(expected) and formal_verified == len(expected) and not blocked),
        "complete": implementation_complete,
        "accounted": not missing,
        "next_units": next_units,
        "next_actions": next_actions,
        "execution_status_counts": _execution_status_counts(expected, receipts),
        "attention_required": len(set(blocked) | gap_units),
        "executed": sum(bool(receipts.get(u)) and all(r.get("executed") for r in receipts[u]) for u in expected),
        "fully_judged": sum(bool(receipts.get(u)) and all(r.get("judged") for r in receipts[u]) for u in expected),
        "deferred_units": [u for u in expected if any(a["unit"] == u and a.get("outcome") == "deferred" for a in attempts) and not closed[u]],
        "execution_total": sum(len(v) for v in receipts.values()),
        "execution_executed": sum(bool(r.get("executed")) for v in receipts.values() for r in v),
        "execution_judged": sum(bool(r.get("judged")) for v in receipts.values() for r in v),
    }


_TERMINAL_DELIVERY = {"delivered", "delivered_with_findings", "delivered_with_gaps"}


def continuation(state: dict, progress: dict | None = None, requests: list | None = None) -> dict:
    """Machine-readable "keep working" envelope for client-side continuation.

    Nexus never starts an agent on its own. The envelope lets an authorized
    client (Codex hooks) keep an already-running workflow alive after a mid-run
    chat message that would otherwise end the turn.
    """
    progress = coverage(state) if progress is None else progress
    if requests is None:
        requests = []
        for unit in (state.get("expected_units") if "expected_units" in state else state["units"]):
            latest = next((a for a in reversed(state["attempts"]) if a["unit"] == unit), None)
            if latest and latest.get("outcome") in {"blocked", "deferred"} and latest.get("help_request"):
                requests.append({"unit": unit, "attempt_id": latest["attempt_id"], **deepcopy(latest["help_request"])})
    delivery_status = str(state.get("delivery_status") or "in_progress")
    control = state.get("testing_control") or {}
    control_status = str(control.get("status") or "running")
    terminal = delivery_status in _TERMINAL_DELIVERY or control_status == "cancelled"
    gaps = _pending_business_gaps(state)
    if gaps or _pending_native_writes(state):
        terminal = control_status == 'cancelled'
    paused = control_status == "paused" and not terminal
    answered = state.get("answers", {}) or {}
    unanswered = [r for r in requests if not answered.get(r.get("attempt_id"))]
    coverage_actions = list(progress.get("next_actions") or [])
    remaining = coverage_actions
    all_waiting = bool(remaining) and all(a.get("action") == "wait_dependency" for a in remaining)
    plan_actions = (progress.get("testing_plan") or {}).get("next_actions") or []
    if plan_actions:
        first = plan_actions[0]
        next_action = "run_full_manifest: " + str(first.get("part_id") or "")
        run = first.get("run") or {}
        targets = run.get("script_targets") or []
        next_units = sorted(str(case) for target in targets for case in (target.get("case_ids") or []))[:20]
        current_phase = "verification"
    else:
        runnable = [a for a in coverage_actions if a.get("action") != "wait_dependency"]
        if runnable:
            first = runnable[0]
            next_action = str(first.get("action") or "run_formal") + ": " + str(first.get("unit") or "")
            next_units = list(progress.get("next_units") or [first.get("unit") or ""])[:20]
            current_phase = str(first.get("stage") or "verification")
        else:
            next_action = "inspect_and_deliver"
            next_units = []
            current_phase = "delivery"
    if gaps:
        attention = _business_attention(state, progress)
        step = attention.get('next_action') or {}
        next_action = str(step.get('action') or 'waiting_business_answer')
        next_units = [attention['current_case_id']] if attention['current_case_id'] else []
        current_phase = str(step.get('stage') or 'verification')
        all_waiting = attention['all_waiting']
    blocked = (not terminal and not paused) and (bool(unanswered) or all_waiting)
    required = not (terminal or paused or blocked)
    reason = ""
    if unanswered:
        reason = "unanswered help request: " + ", ".join(str(r.get("question") or r.get("unit")) for r in unanswered[:3])
    elif all_waiting:
        reason = "unresolved business questions" if gaps else "all remaining actions wait on dependencies"
    identity = {
        "workflow_id": state.get("workflow_id"),
        "plan_hash": str((state.get("testing_plan") or {}).get("plan_hash") or ""),
        "control_revision": control.get("revision", 0),
        "control_status": control_status,
        "delivery_status": delivery_status,
        "executed": progress.get("executed"),
        "fully_judged": progress.get("fully_judged"),
        "unresolved_business_gaps": progress.get('unresolved_business_gaps', 0),
        "next_action": next_action,
        "next_units": next_units,
        "terminal": terminal,
        "paused": paused,
        "blocked": blocked,
    }
    token = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    return {
        "required": required,
        "workflow_id": str(state.get("workflow_id") or ""),
        "original_goal": " / ".join(x for x in (str(state.get("scope") or ""), str(state.get("requirement_id") or "")) if x),
        "plan_hash": identity["plan_hash"],
        "current_phase": current_phase,
        "next_action": next_action,
        "next_units": next_units,
        "must_continue_without_user_confirmation": True,
        "terminal": terminal,
        "paused": paused,
        "blocked": blocked,
        "reason": reason[:500],
        "delivery_status": delivery_status,
        "state_token": token,
        "server_can_autostart": False,
    }


def summary(state: dict, now: str | None = None) -> dict:
    from mino_nexus.contract.workflow_results import current_formal_index
    attempts = state["attempts"]
    stages = {stage: {status: 0 for status in ("pending", "in_progress", *OUTCOMES)} for stage in STAGES}
    rows, independent = [], []
    expected = state["expected_units"] if "expected_units" in state else state["units"]
    declared = set(state["units"])
    unknown = [{k: a[k] for k in ("unit", "attempt_id", "task_id")}
               for a in attempts if a["write_outcome"] == "unknown" and a["attempt_id"] not in state["resolutions"]]
    for unit, receipts in (state.get('execution_receipts') or {}).items():
        for receipt in receipts:
            if (receipt.get('resource_isolated') or receipt.get('execution_started') == 'unknown'
                    or receipt.get('business_baseline_pending')):
                item = {'unit':unit, 'attempt_id':receipt.get('attempt_id', ''), 'task_id':receipt['task_id']}
                if item not in unknown:
                    unknown.append(item)
    for unit in expected:
        progress = {}
        for stage in STAGES:
            history = [a for a in attempts if a["unit"] == unit and a["stage"] == stage]
            latest = history[-1] if history else None
            status = (latest["outcome"] or "in_progress") if latest else "pending"
            progress[stage] = {"status": status, "attempts": len(history), "remaining": investigation_remaining(state, "stage_budget", len(history)),
                               "reference_remaining": max(0, state["stage_budget"] - len(history)),
                               "task_id": latest["task_id"] if latest else "", "blocker": latest["blocker"] if latest else ""}
            stages[stage][status] += 1
        rows.append({"unit": unit, "declared": unit in declared, "status": _unit_status(attempts, unit), "stages": progress})
        if progress["verification"]["status"] != "complete" and not any(
                p["status"] in {"blocked", "failed", "deferred", "in_progress"} for p in progress.values()):
            independent.append(unit)
    requests = []
    for unit in expected:
        latest = next((a for a in reversed(attempts) if a["unit"] == unit), None)
        if latest and latest["outcome"] in {"blocked", "deferred"} and latest.get("help_request"):
            requests.append({"unit": unit, "attempt_id": latest["attempt_id"], **deepcopy(latest["help_request"])})
    draft = state.get("draft_actions", [])
    if draft and draft[-1].get("help_request"):
        requests.append({"unit": "source-drafting", "attempt_id": draft[-1]["attempt_id"], **deepcopy(draft[-1]["help_request"])})
    progress = coverage(state)
    attention = _business_attention(state, progress)
    business_gaps = _pending_business_gaps(state)
    native_writes = _pending_native_writes(state)
    delivery_blockers = []
    if business_gaps:
        delivery_blockers.append({'reason_code': 'workflow_business_answer_verification_required',
                                 'count': len(business_gaps), 'affected_units': progress['business_gap_units']})
    if not progress['testing_closed']:
        delivery_blockers.append({'reason_code': 'workflow_final_requires_all_targets_judged'})
    if unknown:
        delivery_blockers.append({'reason_code': 'reconcile_original_attempt', 'count': len(unknown)})
    if native_writes:
        delivery_blockers.append({'reason_code': 'native_write_original_reconciliation_required', 'count': len(native_writes)})
    locked_scope = _scope(state)
    current_receipts = current_formal_index(state)
    repairs = _script_repair_attempts(state)
    _mask_script_receipts(state, current_receipts, {u: repairs[u] for u in progress['script_repairs_pending']})
    from mino_nexus.contract.workflow_calibration import project as calibration_view, metrics as calibration_metrics
    result = {"attention": attention, "standards": deepcopy(state.get("standards", {})), "workflow_id": state["workflow_id"], "scope": state["scope"],
            "business_gaps": deepcopy(state.get('business_gaps', {})), "unresolved_business_gaps": business_gaps,
            "native_writes": deepcopy(state.get('native_writes', {})), "unresolved_native_writes": native_writes,
            "delivery_blocked": bool(delivery_blockers), "delivery_blockers": delivery_blockers,
            "scope_kind": locked_scope["kind"], "selection": deepcopy(state.get("selection")),
            "requirement_id": state.get("requirement_id", ""),
            "selected_units": sorted(locked_scope["selected"]), "selected": len(locked_scope["selected"]),
            "reuse_plan": deepcopy(state.get("reuse_plan")),
            "draft_actions": deepcopy(draft),
            "decisions": [{"attempt_id": key, **deepcopy(value),
                           "question": next((a.get("help_request", {}).get("question", "")
                                             for a in [*attempts, *draft] if a["attempt_id"] == key), "")}
                          for key, value in state.get("answers", {}).items()], "source": state.get("source"),
            "help_requests": [{**r, "answer": state.get("answers", {}).get(r["attempt_id"])} for r in requests],
            "task_contexts": deepcopy(state.get("task_contexts", {})),
            "contexts": deepcopy(state.get("contexts", [])), "reports": deepcopy(state.get("reports", [])),
            "target_matrix": deepcopy(state.get("target_matrix", [])), "execution_receipts": current_receipts,
            "findings": deepcopy(state.get("findings", [])),
            "closeout": state.get("closeout", ""),
            "review_note": state.get("review_note", ""),
            "calibrations": calibration_view(state, now),
            "calibration_metrics": calibration_metrics(state, now),
            "dependencies": deepcopy(state.get("dependencies", [])),
            "delivery_status": state.get("delivery_status", "in_progress"),
            "source_status": "locked" if state.get("source_read_id") else "drafting",
            **({"time_budget": time_budget(state, now)} if now else {}),
            "source_read_id": state.get("source_read_id", ""), "project_id": state.get("project_id", ""),
            "expected_units": expected, "coverage": progress, "stages": stages, "units": rows,
            "attempts_used": len(attempts), "total_remaining": investigation_remaining(state, "total_budget", len(attempts)),
            "reference_total_remaining": max(0, state["total_budget"] - len(attempts)),
            "unresolved_writes": unknown, "independent_units": [r["unit"] for r in progress["next_actions"] if not r["dependencies"] and not r["dependency_records"] and r['unit'] not in progress['business_gap_units']],
            "attempts": deepcopy(attempts), "resolutions": deepcopy(state["resolutions"]), "verification_note": VERIFICATION_NOTE,
            "continuation": continuation(state, progress, requests)}
    if "testing_control" in state:
        control = state["testing_control"]
        result["budget_control"] = {"revision": control.get("revision", 0),
            "investigation": {field: investigation_budget(state, field)
                              for field in ("stage_budget", "total_budget", "time_budget_policy")},
            "run_overrides": deepcopy(control.get("run_budgets", {}))}
    if state.get('testing_plan'):
        from mino_nexus.contract.testing_lifecycle import recovery
        result.update(testing_notification={'enabled': bool(state.get('testing_notification', {}).get('enabled'))}, testing_plan=deepcopy(state['testing_plan']), testing_plan_history=deepcopy(state.get('testing_plan_history', [])), recovery=recovery(state),
                      testing_preparations=deepcopy(state.get('testing_preparations', {})),
                      testing_diagnoses=deepcopy(state.get('testing_diagnoses', [])),
                      testing_impacts=deepcopy(state.get('testing_impacts', [])))
    if state.get('reports'):
        from mino_nexus.contract.workflow_results import conclusion, closeout_text
        result['closeout'] = closeout_text(conclusion(result), result['findings'])
    return result


def selection_spec(value: Any, expected_units: list[str]) -> dict:
    """Normalize the run scope. The full source scope stays locked even for smoke."""
    if value is None:
        return {"kind": "full", "case_ids": sorted(expected_units), "reason": ""}
    if not isinstance(value, dict) or set(value) - {"kind", "case_ids", "reason"}:
        raise ValueError("workflow_selection_invalid")
    kind = value.get("kind")
    if kind not in {"full", "smoke"}:
        raise ValueError("workflow_selection_invalid")
    case_ids = unit_list(value.get("case_ids") or [], "selection.case_ids", required=False)
    reason = text(value.get("reason", ""), "selection.reason", 500, required=False)
    if kind == "smoke":
        if not case_ids:
            raise ValueError("workflow_selection_smoke_empty")
        if not set(case_ids) <= set(expected_units):
            raise ValueError("workflow_selection_outside_source")
        if not reason:
            raise ValueError("workflow_selection_smoke_reason_required")
    else:
        if case_ids and set(case_ids) != set(expected_units):
            raise ValueError("workflow_selection_full_incomplete")
        case_ids = sorted(expected_units)
    return {"kind": kind, "case_ids": case_ids, "reason": reason}


REUSE_PLAN_FIELDS = {"ok", "env", "requirement", "scope", "selected", "case_count", "cases",
                     "source", "identity", "fixtures", "blockers", "questions", "next_action", "script_revision"}
REUSE_NEXT_ACTIONS = {"run", "ask_user", "fix_config", "fix_script", "provide_source"}


def reuse_plan_specs(value: Any, *, content_hash: str, requirement_id: str, expected_units: list[str],
                     selected_units: list[str], scope_kind: str, sheet_id: str = "",
                     source_read_id: str = "", environment_units: dict | None = None) -> dict[str, dict]:
    """Normalize one reuse plan per target environment.

    A plan is useful only if it names the exact cases that will run and binds
    them to the same requirement source hash. A 31-case plan cannot authorize
    an 80-case source merely by declaring ``case_count=31``.
    """
    values = [value] if isinstance(value, dict) else value
    if not isinstance(values, list) or not values or len(values) > 64:
        raise ValueError("workflow_reuse_plan_invalid")
    expected = set(expected_units)
    selected = set(selected_units)
    plans: dict[str, dict] = {}
    for item in values:
        if not isinstance(item, dict) or not item or set(item) - REUSE_PLAN_FIELDS:
            raise ValueError("workflow_reuse_plan_invalid")
        if item.get("ok") is not True or item.get("blockers"):
            raise ValueError("workflow_reuse_plan_blocked")
        env = text(item.get("env"), "reuse_plan.env", 200)
        requirement = text(item.get("requirement", ""), "reuse_plan.requirement", 128, required=False)
        if requirement_id and requirement and requirement != requirement_id:
            raise ValueError("workflow_reuse_plan_requirement_mismatch")
        if not requirement and not requirement_id:
            raise ValueError("workflow_reuse_plan_requirement_mismatch")
        plan_scope = item.get("scope", "full")
        if plan_scope not in {"full", "smoke", "environment", "batch"}:
            raise ValueError("workflow_reuse_plan_invalid")
        batch = plan_scope == 'batch'
        if batch and (environment_units is not None or scope_kind != 'full'):
            raise ValueError('workflow_reuse_plan_scope_mismatch')
        if scope_kind == "full" and plan_scope not in {"full", "batch"} and not (environment_units is not None and plan_scope == "environment"):
            raise ValueError("workflow_reuse_plan_scope_mismatch")
        cases = item.get("cases")
        if not isinstance(cases, dict) or len(cases) > 1000:
            raise ValueError("workflow_reuse_plan_invalid")
        normalized_cases = {}
        for case_id, path in cases.items():
            case_id = text(case_id, "reuse_plan.cases.case_id", 128)
            normalized_cases[case_id] = text(path, f"reuse_plan.cases.{case_id}", 2000)
        if not set(normalized_cases) <= expected:
            raise ValueError("workflow_reuse_plan_scope_mismatch")
        if environment_units is not None:
            wanted = set(environment_units.get(env, []))
            if plan_scope != "environment" or set(normalized_cases) != wanted or set(item.get("selected", [])) != wanted:
                raise ValueError("workflow_environment_reuse_scope_mismatch")
        elif batch:
            batch_selected = item.get('selected')
            if (not normalized_cases or not isinstance(batch_selected, list)
                    or any(not isinstance(cid, str) for cid in batch_selected)
                    or sorted(batch_selected) != sorted(normalized_cases)
                    or not set(normalized_cases) <= selected):
                raise ValueError('workflow_batch_reuse_selection_mismatch')
        elif scope_kind == "full" and set(normalized_cases) != expected:
            raise ValueError("workflow_reuse_plan_incomplete")
        if environment_units is None and scope_kind == "smoke" and not selected <= set(normalized_cases):
            raise ValueError("workflow_reuse_plan_scope_mismatch")
        case_count = item.get("case_count")
        if type(case_count) is not int or case_count != len(normalized_cases):
            raise ValueError("workflow_reuse_plan_incomplete")
        source = item.get("source")
        if not isinstance(source, dict):
            raise ValueError("workflow_reuse_plan_invalid")
        plan_hash = text(source.get("content_sha256"), "reuse_plan.source.content_sha256", 128)
        if plan_hash != content_hash:
            raise ValueError("workflow_reuse_plan_source_mismatch")
        # The receipt read_id and the full unit list are the same identity
        # proof as content_hash: a plan computed for an older read, or from a
        # different unit list, cannot authorize this workflow.
        plan_read_id = str(source.get("read_id") or "")
        if source_read_id and plan_read_id and plan_read_id != source_read_id:
            raise ValueError("workflow_reuse_plan_source_mismatch")
        plan_units = source.get("expected_units")
        if plan_units is not None:
            if (not isinstance(plan_units, list) or len(plan_units) > 2000
                    or any(not isinstance(unit, str) or not unit.strip() for unit in plan_units)
                    or len(set(plan_units)) != len(plan_units)
                    or set(plan_units) != expected):
                raise ValueError("workflow_reuse_plan_source_mismatch")
        plan_requirement = str(source.get("requirement_id") or "")
        if requirement_id and plan_requirement and plan_requirement != requirement_id:
            raise ValueError("workflow_reuse_plan_requirement_mismatch")
        plan_sheet = str(source.get("sheet_id") or "")
        if sheet_id and plan_sheet and plan_sheet != sheet_id:
            raise ValueError("workflow_reuse_plan_source_mismatch")
        range_rows = source.get("range_rows")
        receipt_bound = bool(plan_read_id and isinstance(plan_units, list) and set(plan_units) == expected)
        if batch and not receipt_bound:
            raise ValueError('workflow_reuse_plan_source_mismatch')
        if not (range_rows is None and receipt_bound):
            if type(range_rows) is not int or range_rows < len(expected_units):
                raise ValueError("workflow_reuse_plan_source_mismatch")
        fixtures = item.get("fixtures") or []
        if not isinstance(fixtures, list) or len(fixtures) > 500 or any(
                not isinstance(fixture, dict) or not fixture.get("app") or not fixture.get("fixture")
                for fixture in fixtures):
            raise ValueError("workflow_reuse_plan_invalid")
        identity = item.get("identity") or []
        if not isinstance(identity, list) or len(identity) > 64 or any(
                not isinstance(entry, dict) or not isinstance(entry.get("app"), str) or not entry["app"]
                or not isinstance(entry.get("platform"), str)
                or not isinstance(entry.get("layers") or [], list)
                or any(not isinstance(layer, str) for layer in entry.get("layers") or [])
                or any(field in entry and not isinstance(entry[field], str)
                       for field in ("package", "bundle_id", "url"))
                for entry in identity):
            raise ValueError("workflow_reuse_plan_invalid")
        questions = item.get("questions") or []
        if not isinstance(questions, list) or len(questions) > 500 or any(
                not isinstance(question, dict) or not isinstance(question.get("question"), str)
                or not question["question"].strip()
                for question in questions):
            raise ValueError("workflow_reuse_plan_invalid")
        next_action = item.get("next_action", "run")
        if next_action not in REUSE_NEXT_ACTIONS:
            raise ValueError("workflow_reuse_plan_invalid")
        if next_action != "run":
            raise ValueError("workflow_reuse_plan_blocked")
        if env in plans:
            raise ValueError("workflow_reuse_plan_duplicate_env")
        script_revision = item.get("script_revision")
        if script_revision is not None and (not isinstance(script_revision, str)
                or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", script_revision)):
            raise ValueError("workflow_reuse_plan_script_revision_invalid")
        if batch and not script_revision:
            raise ValueError('workflow_reuse_plan_script_revision_invalid')
        plans[env] = {
            **({"script_revision": script_revision} if script_revision else {}),
            "ok": True, "env": env, "requirement": requirement or requirement_id,
            "scope": plan_scope, "case_count": case_count,
            "cases": dict(sorted(normalized_cases.items())),
            "source": {"content_sha256": plan_hash,
                       "read_id": plan_read_id,
                       "expected_units": sorted(plan_units) if isinstance(plan_units, list) else [],
                       "content_sha256_source": str(source.get("content_sha256_source") or ""),
                       "requirement_id": plan_requirement or requirement or requirement_id,
                       "sheet_id": plan_sheet,
                       "range": str(source.get("range") or ""),
                       "range_rows": range_rows},
            "identity": [{"app": text(entry["app"], "reuse_plan.identity.app", 128),
                          "platform": text(entry.get("platform", ""), "reuse_plan.identity.platform", 64,
                                           required=False),
                          "package": str(entry.get("package") or ""),
                          "bundle_id": str(entry.get("bundle_id") or ""),
                          "url": str(entry.get("url") or ""),
                          "layers": [text(layer, "reuse_plan.identity.layer", 64)
                                     for layer in (entry.get("layers") or []) if isinstance(layer, str)],
                          "env_block": entry.get("env_block") is True}
                         for entry in identity],
            "fixtures": [{"app": text(fixture["app"], "reuse_plan.fixture.app", 128),
                          "fixture": text(fixture["fixture"], "reuse_plan.fixture", 128),
                          "layers": [text(layer, "reuse_plan.fixture.layer", 64)
                                     for layer in (fixture.get("layers") or []) if isinstance(layer, str)],
                          "resolved": fixture.get("resolved") is not False}
                         for fixture in fixtures],
            "questions": [{"code": str(question.get("code") or ""),
                           "app": str(question.get("app") or ""),
                           "config": str(question.get("config") or ""),
                           "question": text(question["question"], "reuse_plan.question", 2000)}
                          for question in questions],
            "next_action": next_action,
        }
    return dict(sorted(plans.items()))


def transition(old: dict | None, operation: str, workflow_id: str, args: dict, now: str) -> tuple[dict, dict]:
    workflow_id = text(workflow_id, "workflow_id", 128)
    _time(now)
    state = deepcopy(old)
    if operation == "bootstrap":
        scope = text(args.get("scope"), "scope")
        project = text(args.get("project_id"), "project_id", 128)
        if state:
            if state["scope"] != scope or state.get("project_id") != project:
                raise ValueError("Existing workflow scope differs")
        else:
            state = {"workflow_id": workflow_id, "scope": scope, "project_id": project,
                     "source_read_id": "", "expected_units": [], "source": None,
                     "stage_budget": 6, "total_budget": 24, "units": [], "attempts": [],
                     "resolutions": {}, "created_at": now}
        return state, summary(state, now)
    if operation == "init":
        from mino_nexus.contract.case_first import policy
        options = policy(args.get('execution_policy') or (state or {}).get('execution_policy'))
        if state and state.get('execution_policy') and options != state['execution_policy']:
            raise ValueError('workflow_execution_policy_locked')
        scope = text(args.get("scope"), "scope")
        expected_units = unit_list(
            args.get("expected_units"), "expected_units", required=False
        )
        # expected_units is the locked source-of-truth scope. Unless the caller
        # explicitly narrows this first batch, every expected unit is declared
        # visible immediately instead of disappearing behind a small files list.
        units = (
            expected_units
            if args.get("units") is None
            else unit_list(args.get("units"), "units", required=False)
        )
        if not set(units) <= set(expected_units):
            raise ValueError("units must be a subset of expected_units")
        selection = selection_spec(args.get("selection"), expected_units)
        scope_kind = selection["kind"]
        selected_units = selection["case_ids"]
        requirement_id = text(args.get("requirement_id", ""), "requirement_id", 128, required=False)
        source = workflow_source(args.get("source"))
        if source is None:
            raise ValueError("Source is required")
        # The source registration is the requirement identity. Legacy callers
        # may omit it, but a reuse plan must agree with the identity already
        # locked on the source/workflow rather than inventing a new one.
        source_requirement = str(source.get("requirement_id") or "")
        if source_requirement and requirement_id and source_requirement != requirement_id:
            raise ValueError("workflow_reuse_plan_requirement_mismatch")
        requirement_id = requirement_id or source_requirement or str((state or {}).get("requirement_id") or "")
        source_read_id = text(args.get("source_read_id", ""), "source_read_id", 128, required=False)
        if not source_read_id and not state:
            raise ValueError("source_read_id is required")
        minimum_total = len(expected_units) * len(STAGES)
        time_limits = {"stage_time_budget_sec": 1800, "total_time_budget_sec": max(14400, len(expected_units) * 600)}
        for key, default in time_limits.items():
            value = args.get(key, state.get(key, default) if state else default)
            if type(value) is not int or not 1 <= value <= 604800:
                raise ValueError("Invalid time budgets")
            if state and key in args and value != state.get(key, default):
                raise ValueError("Existing workflow time budget differs")
            time_limits[key] = value
        policy = args.get("time_budget_policy", (state or {}).get("time_budget_policy", "advisory"))
        if policy not in {"hard", "advisory"} or state and policy != state.get("time_budget_policy", "advisory"):
            raise ValueError("Existing workflow time budget policy differs")
        time_limits["time_budget_policy"] = policy
        promoting_to_full = False
        if state:
            if state["scope"] != scope:
                raise ValueError("Existing workflow scope differs")
            if state.get("source_read_id") and "expected_units" in state:
                if state["expected_units"] != expected_units:
                    raise ValueError("Existing workflow expected_units differ")
            elif not set(state["units"]) <= set(expected_units):
                raise ValueError("expected_units must contain existing units")
            if state.get("source") and source and state["source"] != source:
                raise ValueError("Existing workflow source differs")
            existing_selection = state.get("selection")
            if existing_selection and existing_selection != selection:
                # A smoke workflow may be promoted to the full source scope,
                # never narrowed after the fact. This lets a smoke run close out
                # its requirement without creating a second workflow.
                if not (existing_selection.get("kind") == "smoke" and selection["kind"] == "full"):
                    raise ValueError("Existing workflow selection differs")
                promoting_to_full = True
            if state.get("requirement_id") and requirement_id and state["requirement_id"] != requirement_id:
                raise ValueError("Existing workflow requirement_id differs")
            existing_read_id = str(state.get("source_read_id") or "")
            if existing_read_id and source_read_id and existing_read_id != source_read_id:
                raise ValueError("Existing workflow source_read_id differs")
            if "stage_budget" in args and args["stage_budget"] != state["stage_budget"]:
                raise ValueError("Existing workflow stage_budget differs")
            if "total_budget" in args and args["total_budget"] != state["total_budget"]:
                raise ValueError("Existing workflow total_budget differs")
            if not state.get("source_read_id"):
                state["total_budget"] = args.get("total_budget", max(24, minimum_total))
                if type(state["total_budget"]) is not int or not state["stage_budget"] <= state["total_budget"] <= 10000:
                    raise ValueError("Invalid budgets")
            if state["total_budget"] < minimum_total:
                raise ValueError("Existing workflow total_budget is below expected_units minimum")
            state["expected_units"] = expected_units
            state["selection"] = selection
            state["scope_kind"] = scope_kind
            if requirement_id:
                state["requirement_id"] = requirement_id
            state["source"] = state.get("source") or source
            state["source_read_id"] = existing_read_id or source_read_id
        else:
            stage_budget = args.get("stage_budget", 6)
            total_budget = args.get("total_budget", max(24, minimum_total))
            if (type(stage_budget) is not int or type(total_budget) is not int
                    or not 1 <= stage_budget <= total_budget <= 10000 or total_budget < minimum_total):
                raise ValueError("Invalid budgets")
            state = {"workflow_id": workflow_id, "scope": scope, "source_read_id": source_read_id,
                     "expected_units": expected_units, "selection": selection, "scope_kind": scope_kind,
                     "source": source,
                     "stage_budget": stage_budget, "total_budget": total_budget, "units": [], "attempts": [],
                     "resolutions": {}, "created_at": now}
            if requirement_id:
                state["requirement_id"] = requirement_id
        if not old or not old.get("source_read_id"):
            state["hard_attempt_budget_fields"] = [k for k in ("stage_budget", "total_budget") if k in args]
        project_id = text(args.get("project_id", ""), "project_id", 128, required=False)
        if project_id:
            if state.get("project_id") and state["project_id"] != project_id:
                raise ValueError("Existing workflow project differs")
            state["project_id"] = project_id
        if args.get('case_sources'):
            from mino_nexus.contract.workflow_results import source_index
            index = source_index(args['case_sources'])
            if set(index) != set(expected_units):
                raise ValueError('workflow_obligation_source_incomplete')
            if state.get('obligation_index') and state['obligation_index'] != index:
                raise ValueError('workflow_obligation_source_locked')
            state['obligation_index'] = index
        state.pop('case_sources', None)
        if 'target_matrix' not in args:
            raise ValueError('workflow_target_matrix_required')
        if "target_matrix" in args:
            matrix = args["target_matrix"]
            if not isinstance(matrix, list) or len(matrix) > 128:
                raise ValueError("workflow_target_matrix_invalid")
            seen = set()
            groups: dict[tuple, list[str]] = {}
            for target in matrix:
                if not isinstance(target, dict) or not {'case_ids', 'app_id', 'platform', 'environment', 'surface', 'build'} <= set(target) or set(target) - {'case_ids', 'app_id', 'platform', 'environment', 'surface', 'build', 'inputs_hash'}:
                    raise ValueError('workflow_target_matrix_invalid')
                ids = unit_list(target['case_ids'], 'target_matrix.case_ids', required=args.get('testing_plan') is None)
                if not set(ids) <= set(selected_units) or any(not isinstance(target.get(k), str) or len(target.get(k, '')) > 200
                        for k in ('app_id', 'platform', 'environment', 'surface', 'build')):
                    raise ValueError('workflow_target_matrix_invalid')
                if not target['app_id'].strip() or not target['environment'].strip() or target['platform'] not in {'android', 'ios', 'web', 'mac', 'win', 'api'}:
                    raise ValueError('workflow_target_matrix_invalid')
                if 'inputs_hash' in target:
                    import re
                    if not isinstance(target['inputs_hash'], str) or not re.fullmatch(r'[0-9a-f]{64}', target['inputs_hash']):
                        raise ValueError('workflow_target_inputs_hash_invalid')
                key = tuple(target.get(k, '') for k in ('app_id', 'platform', 'environment', 'surface', 'build', 'inputs_hash'))
                if key in groups:
                    raise ValueError('workflow_target_matrix_duplicate')
                groups[key] = ids
                for unit in ids:
                    if (unit, key) in seen:
                        raise ValueError('workflow_target_matrix_duplicate')
                    if any(u == unit and prior[:5] == key[:5] and (not prior[5] or not key[5]) for u, prior in seen):
                        raise ValueError('workflow_target_matrix_ambiguous')
                    seen.add((unit, key))
            if selected_units and not matrix:
                raise ValueError('workflow_target_matrix_incomplete')
            testing_plan = None
            if args.get('testing_plan') is not None:
                from mino_nexus.contract.testing_plan import normalize
                testing_plan = normalize(args['testing_plan'], {**state, 'target_matrix': matrix})
                if state.get('testing_plan') and state['testing_plan'] != testing_plan:
                    raise ValueError('testing_plan_locked')
                if state.get('task_contexts') and not state.get('testing_plan'):
                    raise ValueError('testing_plan_requires_new_workflow')
            # Each declared environment/app target runs the same selection. A
            # target that quietly carries fewer cases is a different scope, not
            # an environment variant, and must be rejected before dispatch.
            for key, ids in groups.items():
                if testing_plan:
                    from mino_nexus.contract.testing_plan import matrix_units
                    target = next(t for t in matrix if tuple(t.get(k, '') for k in ('app_id', 'platform', 'environment', 'surface', 'build', 'inputs_hash')) == key)
                    wanted = matrix_units(testing_plan, target) & set(selected_units)
                else:
                    wanted = set(selected_units)
                if set(ids) != wanted:
                    raise ValueError('workflow_target_matrix_incomplete')
            if state.get("target_matrix") and state["target_matrix"] != matrix:
                prior_matrix = state["target_matrix"]
                prior_targets = {
                    tuple(target.get(key, "") for key in ("app_id", "platform", "environment", "surface", "build", "inputs_hash"))
                    for target in prior_matrix
                }
                # A smoke workflow may be promoted to the full selection. Only
                # case coverage may grow then; changing or dropping the app,
                # environment, or target identity still requires a new workflow.
                if not promoting_to_full or not prior_targets <= set(groups):
                    raise ValueError("workflow_target_matrix_locked")
            state["target_matrix"] = deepcopy(matrix)
            if testing_plan:
                state['testing_plan'] = testing_plan
        matrix_environments = {str(target.get("environment") or "") for target in state.get("target_matrix", []) if target["case_ids"] or not state.get("testing_plan")}
        plan_value = args.get("reuse_plan")
        if plan_value is not None:
            plan_requirements = set()
            raw_plans = [plan_value] if isinstance(plan_value, dict) else plan_value if isinstance(plan_value, list) else []
            for raw_plan in raw_plans:
                if not isinstance(raw_plan, dict):
                    continue
                plan_source = raw_plan.get("source") if isinstance(raw_plan.get("source"), dict) else {}
                for candidate in (raw_plan.get("requirement"), plan_source.get("requirement_id")):
                    if isinstance(candidate, str) and candidate.strip():
                        plan_requirements.add(candidate.strip())
            if requirement_id and plan_requirements - {requirement_id}:
                raise ValueError("workflow_reuse_plan_requirement_mismatch")
            if not requirement_id and len(plan_requirements) == 1:
                requirement_id = next(iter(plan_requirements))
                state["requirement_id"] = requirement_id
            plans = reuse_plan_specs(
                plan_value, content_hash=str((state.get("source") or {}).get("content_hash") or ""),
                requirement_id=requirement_id, expected_units=expected_units,
                selected_units=selected_units, scope_kind=scope_kind,
                sheet_id=str((state.get("source") or {}).get("sheet_id") or ""),
                source_read_id=str(state.get("source_read_id") or ""),
                environment_units={env: sorted({cid for target in state["target_matrix"] if target["environment"] == env for cid in target["case_ids"]}) for env in matrix_environments} if state.get("testing_plan") else None)
            if set(plans) != matrix_environments:
                raise ValueError("workflow_reuse_plan_env_mismatch")
            record = {"envs": plans, "requirement_id": requirement_id, "recorded_at": now}
            prior_plan = state.get("reuse_plan")
            if prior_plan and prior_plan.get("envs") != plans and not promoting_to_full:
                old_plans = prior_plan.get('envs') or {}
                if not (old_plans.keys() == plans.keys() and all(
                    old == plans[env] or (old.get('scope') == 'batch' and plans[env]['scope'] in {'batch', 'full'}
                        and plans[env].get('script_revision') and old['source'] == plans[env]['source']
                        and old['cases'].items() <= plans[env]['cases'].items())
                    for env, old in old_plans.items())):
                    raise ValueError("workflow_reuse_plan_locked")
            state["reuse_plan"] = record
        state.update(time_limits)
        state["units"] = sorted(set(state["units"]) | set(units))
        state['execution_policy'] = options
        state['source_order'] = args.get('_source_order') or state.get('source_order') or list(expected_units)
        if args.get('_frozen_standards'):
            state['standards'] = deepcopy(args['_frozen_standards'])
        return state, summary(state, now)
    if not state:
        raise ValueError("Unknown workflow")
    if operation == "get":
        return state, summary(state, now)
    if operation == 'execution':
        from mino_nexus.contract.testing_lifecycle import update
        update(state, args.get('execution'), now)
        state.pop('_preparation_receipts', None)
        return state, summary(state, now)
    if operation == 'script-binding':
        from mino_nexus.contract.case_script_binding import update
        return state, {'binding': update(state, args, now), 'coverage': coverage(state)}
    if operation == 'plan':
        from mino_nexus.core.protocol import validate_verification_plan, execution_digest
        unit = args.get('unit')
        source = args.get('_canonical_source')
        if unit not in state.get('expected_units', []) or not source:
            raise ValueError('verification_plan_scope_invalid')
        plan = validate_verification_plan(args.get('verification_plan'), source['text'])
        previous = state.setdefault('verification_plans', {}).get(unit)
        if any(e['unit'] == unit for ctx in state.get('task_contexts', {}).values() for e in ctx['executions']) and previous != plan:
            raise ValueError('verification_plan_locked_after_admission')
        state['verification_plans'][unit] = plan
        return state, {'unit': unit, 'verification_plan': plan, 'plan_hash': execution_digest(plan)}
    if operation in {'calibration-review', 'calibration-change'}:
        from mino_nexus.contract.workflow_calibration import review, change
        actor = args.get('_calibration_actor')
        if not actor:
            raise ValueError('calibration_actor_required')
        result = (review if operation == 'calibration-review' else change)(state, args.get('review' if operation == 'calibration-review' else 'change'), now, actor)
        return state, {'calibration' if operation == 'calibration-review' else 'change': result, 'coverage': coverage(state)}
    if operation == 'calibration':
        from mino_nexus.contract.workflow_calibration import update
        return state, {'calibration': update(state, args.get('calibration'), now), 'coverage': coverage(state)}
    if operation == 'dependency':
        from mino_nexus.contract.workflow_dependencies import update
        result = update(state, args, now)
        return state, {'dependency': result, 'coverage': coverage(state)}
    if operation in {"draft", "answer", "context", "report"}:
        from mino_nexus.contract.workflow_delivery import update_delivery
        update_delivery(state, operation, args, now)
        result = summary(state, now)
        if operation == "report" and state.get("reports"):
            result["report_id"] = state["reports"][-1]["report_id"]
            result["final"] = state["reports"][-1]["final"]
        return state, result
    if operation == "start" and not state.get("source_read_id"):
        raise ValueError("Source not locked; draft cases from requirement, publish and read back before init")
    if operation == "finding":
        if not state.get("source_read_id"):
            raise ValueError("Source is not locked")
        stored = _store_finding(state, args.get("finding"), now)
        state["delivery_status"] = "in_progress"
        return state, {"finding": stored, "findings": deepcopy(state.get("findings", [])), "submitted": False}
    attempt_id = text(args.get("attempt_id"), "attempt_id", 128)
    attempt = next((a for a in state["attempts"] if a["attempt_id"] == attempt_id), None)
    evidence = facts(args.get("evidence", []))
    if operation == "start":
        unit, stage = text(args.get("unit"), "unit", 128), args.get("stage")
        action, blocker = text(args.get("action"), "action", 500), text(args.get("blocker", ""), "blocker", required=False)
        investigation_scope = args.get("investigation_scope")
        scope_hash = ""
        if investigation_scope is not None:
            from mino_nexus.contract.workflow_calibration import scope, key
            investigation_scope = scope(investigation_scope)
            scope_hash = key(investigation_scope)
            if not any(unit in t["case_ids"] and all(investigation_scope[k] == t[k] for k in ("app_id", "platform", "environment", "surface", "build")) for t in state.get("target_matrix", [])):
                raise ValueError("investigation_scope_target_mismatch")
        writes = args.get("writes", False)
        repair_script = args.get('repair_script', False)
        expected = state["expected_units"] if "expected_units" in state else state["units"]
        if unit not in expected or stage not in STAGES or type(writes) is not bool:
            raise ValueError("Invalid unit, stage or writes")
        if type(repair_script) is not bool or repair_script and (stage != 'authoring' or not evidence):
            raise ValueError('repair_script requires authoring and nonempty evidence')
        if attempt:
            if (attempt["unit"], attempt["stage"], attempt["action"], attempt["writes"], attempt.get('repair_script', False)) != (unit, stage, action, writes, repair_script):
                raise ValueError("Attempt ID already belongs to a different investigation")
            if attempt.get("investigation_scope_hash", "") != scope_hash:
                raise ValueError("Attempt scope differs")
            return state, {"allowed": False, "reason": "attempt_exists", "attempt": attempt, "next": "read_existing_attempt"}
        active = next((a for a in state["attempts"] if a["unit"] == unit and not a["outcome"]), None)
        if active:
            return state, {"allowed": False, "reason": "attempt_in_progress", "attempt_id": active["attempt_id"], "time_budget": time_budget(state, now),
                           "requires_visible_receipt": bool(time_budget(state, now)["overdue_attempts"]),
                           "next": "read_existing_attempt"}
        repairing = stage == 'authoring' and (repair_script or unit in _script_repair_attempts(state))
        unknown = [a for a in summary(state)["unresolved_writes"] if a["unit"] == unit]
        if (writes or repairing) and unknown:
            return state, {"allowed": False, "reason": "write_outcome_unknown", "attempts": unknown, "next": "reconcile_existing_task"}
        if repairing:
            rows = list((state.get('execution_receipts') or {}).get(unit, []))
            rows += [r for values in state.get('testing_run_receipts', {}).values() for r in values if r['unit'] == unit]
            if any(r.get('resource_isolated') or r.get('business_baseline_pending')
                   or r.get('execution_started') == 'unknown' for r in rows):
                return state, {'allowed': False, 'reason': 'write_outcome_unknown',
                               'next': 'reconcile_existing_task'}
            pending = sorted({r['task_id'] for r in rows if r.get('task_id')
                              and r.get('status') in {'pending', 'queued', 'running'}})
            if pending:
                return state, {'allowed': False, 'reason': 'formal_execution_in_progress',
                               'task_ids': pending, 'next': 'read_existing_task'}
        # A sealed source plus fully implemented scripts means design work is a
        # rerun, not a redesign. Only a declared change re-opens analysis for the
        # units it names; verified units never re-enter analysis.
        if stage in {"analysis", "authoring"} and not repair_script:
            progress = coverage(state)
            entries = [row for row in progress["next_actions"] if row["unit"] == unit]
            impacted = pending_impact_units(state)
            if not any(row["stage"] in {"analysis", "authoring"} for row in entries) and unit not in impacted:
                return state, {"allowed": False, "reason": "design_not_required",
                               "unit": unit, "stage": stage,
                               "next": "case_run" if progress["verification_missing"] else "report",
                               "coverage": progress,
                               "message": "用例范围已锁定且该用例脚本已齐备：直接 case_run 复用现有工作流，不要再进入分析或编写。需求变化先 agent_workflow_execution(action=impact) 登记影响，再只修订受影响用例；脚本缺陷只修脚本。"}
        timing = time_budget(state, now)
        stage_spent = next((row["used_sec"] for row in timing["stages"] if row["unit"] == unit and row["stage"] == stage), 0)
        over_reference = timing["exhausted"] or stage_spent >= timing["stage_limit_sec"]
        if over_reference and investigation_budget(state, "time_budget_policy") == "hard":
            return state, {"allowed": False, "reason": "investigation_time_budget_exhausted", "time_budget": timing, "next": "report_gap_continue_independent_units"}
        if investigation_scope is not None:
            from mino_nexus.contract.workflow_calibration import probe_gate
            denied = probe_gate(state, investigation_scope, stage, evidence, now)
            if denied:
                return state, denied
        used = len(state["attempts"])
        stage_used = sum(a["unit"] == unit and a["stage"] == stage for a in state["attempts"])
        over_total = used >= state["total_budget"]
        over_stage = stage_used >= state["stage_budget"]
        hard_total = investigation_budget(state, "total_budget")
        hard_stage = investigation_budget(state, "stage_budget")
        hit_total = hard_total is not None and used >= hard_total
        if hit_total or (hard_stage is not None and stage_used >= hard_stage):
            return state, {"allowed": False, "reason": "budget_exhausted", "used": used, "stage_used": stage_used,
                           "coverage": coverage(state),
                           "next": "report_coverage_gap_not_complete" if hit_total else "deliver_phase_and_continue_independent_units"}
        for prior in reversed(state["attempts"]):
            if (prior["unit"] == unit and prior["stage"] == stage and prior["outcome"] in {"blocked", "failed"}
                    and prior["action"] == action and (not blocker or prior["blocker"] == blocker)
                    and not set(evidence) - set(prior["evidence"])):
                return state, {"allowed": False, "reason": "repeated_blocker_without_evidence", "attempt_id": prior["attempt_id"],
                               "next": "change_approach_or_deliver_phase"}
        # A small first batch is only a delivery hint. The locked expected_units
        # remains authoritative, so later batches can start without a second init.
        state["delivery_status"] = "in_progress"
        state["units"] = sorted(set(state["units"]) | {unit})
        state["attempts"].append({"attempt_id": attempt_id, "unit": unit, "stage": stage, "action": action, "writes": writes,
                                  **({'repair_script': True} if repair_script else {}),
                                  **({"investigation_scope": investigation_scope, "investigation_scope_hash": scope_hash} if investigation_scope else {}),
                                  "blocker": blocker, "evidence": evidence, "task_id": "", "outcome": "", "write_outcome": "known",
                                  "disposition": "", "note": "", "started_at": now, "finished_at": ""})
        return state, {"allowed": True, "attempt_id": attempt_id, "stage_remaining": investigation_remaining(state, "stage_budget", stage_used + 1),
                       "total_remaining": investigation_remaining(state, "total_budget", used + 1),
                       "reference_stage_remaining": max(0, state["stage_budget"] - stage_used - 1),
                       "reference_total_remaining": max(0, state["total_budget"] - used - 1), "coverage": coverage(state),
                       "time_budget": time_budget(state, now), "budget_warning": "reference_time_exceeded" if over_reference else "",
                       "attempt_budget_warning": "reference_attempt_count_exceeded" if over_total or over_stage else "",
                       "next": "review_progress_then_perform_declared_investigation" if over_reference or over_total or over_stage else "perform_declared_investigation"}
    if not attempt:
        raise ValueError("Unknown attempt")
    if operation == "finish":
        attempt.setdefault("disposition", "")
        outcome, write_outcome = args.get("outcome"), args.get("write_outcome", "known")
        request = help_request(args.get("help_request"), state.get("expected_units", state["units"]), attempt["unit"])
        if request and outcome not in {"blocked", "deferred"}:
            raise ValueError("Help request requires blocked or deferred outcome")
        if _time(now) < _time(attempt["started_at"]):
            raise ValueError("Investigation finished before it started")
        blocker = text(args.get("blocker", ""), "blocker", required=False)
        task_id = text(args.get("task_id", ""), "task_id", 128, required=False)
        note = text(args.get("note", ""), "note", required=False)
        if outcome not in OUTCOMES or write_outcome not in {"known", "unknown"}:
            raise ValueError("Unsupported outcome")
        if outcome in {"blocked", "failed", "deferred"} and (not blocker or not evidence and not attempt.get("evidence")):
            raise ValueError("Blocked/failed investigation must name its concrete blocker")
        disposition = text(args.get("disposition", ""), "disposition", 64, required=False)
        if disposition and disposition not in DISPOSITIONS:
            raise ValueError("Unsupported disposition")
        if attempt["stage"] == "verification" and outcome == "complete" and not disposition:
            disposition = "verified"
        if attempt["stage"] == "verification" and outcome in {"failed", "blocked"} and disposition in {"", "verified"}:
            raise ValueError("Verification failure must name its disposition")
        finding = args.get("finding") if isinstance(args.get("finding"), dict) else {}
        if disposition in {"bug", "product_mismatch"} and any(
                wording_only_difference(str(finding.get(key, "")), str(finding.get("actual", ""))) for key in ("expected", "case_text")):
            raise ValueError("Spacing, case, or joined words are an accepted difference, not a defect")
        if disposition in {"bug", "accepted_difference"} and not isinstance(args.get("finding"), dict):
            raise ValueError("This disposition requires a review draft")
        if isinstance(args.get("finding"), dict) and args["finding"].get("kind") not in {disposition, None}:
            if disposition in {"bug", "accepted_difference"} and args["finding"].get("kind") != disposition:
                raise ValueError("Finding kind must match the disposition")
        evidence = sorted(set(evidence) | set(attempt["evidence"]))
        if outcome == "complete" and (not evidence or write_outcome == "unknown"):
            raise ValueError("Phase completion requires evidence and a known outcome")
        if write_outcome == "unknown" and (not attempt["writes"] or not task_id):
            raise ValueError("Unknown write outcome requires a writing attempt and its original task ID")
        values = {"outcome": outcome, "write_outcome": write_outcome, "blocker": blocker, "task_id": task_id,
                  "disposition": disposition, "note": note, "evidence": evidence}
        if request is not None or "help_request" in attempt:
            values["help_request"] = request
        if attempt["outcome"]:
            if any(attempt.get(k) != v for k, v in values.items()):
                raise ValueError("Finished attempt is immutable")
        else:
            attempt.update(values, finished_at=now)
            if attempt['stage'] == 'authoring' and outcome == 'complete' and any(
                    a['unit'] == attempt['unit'] and a.get('repair_script') for a in state['attempts']):
                attempt['repair_admission_sequence'] = max((c.get('sequence', 0)
                    for c in state.get('task_contexts', {}).values()), default=0)
        if isinstance(args.get("finding"), dict):
            _store_finding(state, args["finding"], now)
        from mino_nexus.contract.workflow_delivery import seal_report
        seal_report(state, now, final=not coverage(state)['delivery_blocked'])
        return state, {**deepcopy(attempt), "coverage": coverage(state), "time_budget": time_budget(state, now),
                       "requires_visible_receipt": True, "report_id": state["reports"][-1]["report_id"],
                       "delivery_status": state.get("delivery_status", "in_progress"),
                       "requires_report_delivery": state["reports"][-1]["final"]}
    if operation == "resolve":
        task_id = text(args.get("task_id"), "task_id", 128)
        if not evidence or attempt["write_outcome"] != "unknown" or task_id != attempt["task_id"]:
            raise ValueError("Reconcile the original task with concrete evidence")
        resolution = state["resolutions"].get(attempt_id)
        if resolution and resolution["evidence"] != evidence:
            raise ValueError("Existing reconciliation is immutable")
        resolution = resolution or {"attempt_id": attempt_id, "task_id": task_id, "evidence": evidence, "resolved_at": now}
        state["resolutions"][attempt_id] = resolution
        return state, deepcopy(resolution)
    raise ValueError("Unsupported operation")


def _execution_status_counts(expected, receipts):
    """Exclusive source-unit statuses; missing matrix receipts are not blockers."""
    counts = dict.fromkeys(('not_started', 'running', 'blocked', 'failed', 'passed'), 0)
    for unit in expected:
        rows = receipts.get(unit) or []
        statuses = {row.get('status') for row in rows}
        if statuses & {'failed', 'fail'}:
            status = 'failed'
        elif statuses & {'blocked', 'cancelled', 'declined'} or any(
                row.get('resource_isolated') or row.get('execution_started') == 'unknown' for row in rows):
            status = 'blocked'
        elif rows and all(row.get('status') in {'passed', 'pass'} for row in rows):
            status = 'passed'
        elif statuses & {'running', 'queued', 'accepted', 'passed', 'pass'} or any(row.get('executed') for row in rows):
            status = 'running'
        else:
            status = 'not_started'
        counts[status] += 1
    return counts
