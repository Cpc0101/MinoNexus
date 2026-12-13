"""运行快照合并规则。只修改传入文档，不查库、不发布状态。"""
from __future__ import annotations

from copy import deepcopy

from mino_nexus.contract.execution_report import LIVE_TASK_STATUSES, refresh_task_statistics, task_is_live

_FROZEN_RUN_FIELDS = (
    "owner_user_id", "plugin_user_id", "client_request_id", "request_digest", "derived_from",
    "workflow_binding", "sheet_result_binding", "quality_binding", "revision",
    "expected_build", "source_context", "debug_origin", "execution_kind", "workspace",
    "debug_app_key", "debug_node_id", "debug_start_request", "case_inputs", "case_matrix",
    "requested_total", "skipped_cases", "coverage", "sns", "device_targets", "platforms_by_sn",
    "environment_baseline_digest", "execution_policy", "execution_selection", "retry_contract",
    "bundle_queue_rank",
)
_FROZEN_CASE_FIELDS = (
    "execution_contract", "execution_target_id", "expected_build", "inputs",
    "matrix_variant_id", "script_path", "case_id", "sn", "execution_unit_id",
    "frozen_identity", "source_revision_id", "v5_publication", "retry_count", "retry_of",
    "retry_of_execution_unit_id", "attempt_deadline_at", "scout_admission_deadline_at",
    "admission_account_id", "admission_account_slots", "admission_account_filters",
    "runtime_account_selectors", "dynamic_account_retry", "bundle_order",
    "account_requirements",
)
CHECKPOINT_KEY = 'worker_checkpoint'


def initial_checkpoint(doc):
    doc.pop(CHECKPOINT_KEY, None)
    if (doc.get('execution_kind', 'case') == 'case' and doc.get('owner_user_id')
            and doc.get('cases') and any(case.get('script_path') for case in doc['cases'])
            and all(case.get('status') in {None, 'pending'}
                    and not case.get('attempt_id') and not case.get('started_at')
                    for case in doc['cases'])
            and not any(entry.get('mode') == 'bundle' for entry in (doc.get('resource_queue') or {}).values())):
        # Created in the original request/admission transaction, before any job.
        doc[CHECKPOINT_KEY] = dict(contract=1, generation=0, phase='unstarted', token='', units=[])


def merge_write_safety(old: dict | None, new: dict | None) -> dict:
    # Settled receipts cannot be regressed by a stale run projection; isolation is sticky.
    rank = {"pending": 0, "settled": 1, "isolated": 2, "recovered": 3}
    values = dict((old or {}).get("write_safety") or {})
    for key, value in ((new or {}).get("write_safety") or {}).items():
        if isinstance(value, dict) and rank.get(value.get("state"), -1) >= rank.get((values.get(key) or {}).get("state"), -1):
            previous = values.get(key) or {}
            identity_fields = ("action_ref", "sn", "node_id", "scout_process_generation", "capability_id", "record_ref", "attempt_id")
            if any(field in previous and field in value and previous[field] != value[field]
                   for field in identity_fields):
                continue  # Never attach another action's proof to this ledger key.
            merged = dict(value)
            # Stop evidence binds the immutable action, not the age of a task snapshot.
            # A stale isolated projection must not erase a persisted proof.
            if previous:
                for field in identity_fields:
                    if field in previous:
                        merged[field] = previous[field]
            if previous.get("stop_confirmed") is True and previous.get("recovery"):
                merged["stop_confirmed"] = True
                merged["recovery"] = previous["recovery"]
                if merged.get("state") == "isolated":
                    merged["reason_code"] = "resource_reset_verification_required"
            values[key] = merged
    return values


def merge_receipts(old, new):
    # Receipt identity is immutable; stale task projections cannot remove or replace it.
    return {**deepcopy((new or {}).get("write_reconciliation") or {}),
            **deepcopy((old or {}).get("write_reconciliation") or {})}


def _restore_frozen_fields(doc: dict, frozen: dict, status: str) -> None:
    preserved_scout_summary = False
    if "resource_queue" in frozen:
        doc["resource_queue"] = deepcopy(frozen["resource_queue"])
        if task_is_live(doc):
            doc["status"] = status
    if frozen.get("cancel_requested"):
        doc["cancel_requested"] = True
    for field in _FROZEN_RUN_FIELDS:
        if field in frozen:
            doc[field] = deepcopy(frozen[field])
    before = {case.get("execution_unit_id"): case for case in frozen.get("cases") or []}
    incoming = {case.get("execution_unit_id"): case for case in doc.get("cases") or []}
    if before and all(before) and set(before) != set(incoming):
        raise ValueError("run_execution_selection_immutable")
    for case in doc.get("cases") or []:
        original_case = before.get(case.get("execution_unit_id")) or {}
        if original_case.get("reason_code") == "record_manually_closed":
            case.clear()
            case.update(deepcopy(original_case))
            continue
        if original_case.get("dynamic_account_retry") and case.get("report_run_id") != original_case.get("report_run_id"):
            case.clear()
            case.update(deepcopy(original_case))
        if (case.get("report_run_id") == original_case.get("report_run_id")
                and original_case.get("record_source") == "scout"
                and int(original_case.get("summary_version") or 0) > int(case.get("summary_version") or 0)):
            case.clear()
            case.update(deepcopy(original_case))
            preserved_scout_summary = True
        for field in _FROZEN_CASE_FIELDS:
            if field in original_case:
                case[field] = deepcopy(original_case[field])
    if preserved_scout_summary:
        refresh_task_statistics(doc)


def merge_committed_state(doc: dict, previous) -> None:
    """终态以持久化版本为准，仍须吸收晚到的写保护和对账回执。"""
    if previous is not None and CHECKPOINT_KEY in previous.payload:
        doc[CHECKPOINT_KEY] = deepcopy(previous.payload[CHECKPOINT_KEY])
    elif previous is not None:
        doc.pop(CHECKPOINT_KEY, None)
    guards = merge_write_safety(previous.payload if previous else None, doc)
    reconciliations = merge_receipts(previous.payload if previous else None, doc)
    if previous is not None:
        _restore_frozen_fields(doc, previous.payload, previous.status)
    if previous is not None and previous.status not in LIVE_TASK_STATUSES:
        frozen = deepcopy(previous.payload)
        doc.clear()
        doc.update(frozen)
    if guards:
        doc["write_safety"] = guards
    if reconciliations:
        doc["write_reconciliation"] = reconciliations
