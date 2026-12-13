"""单次任务写入：请求回执、准入、任务及后续工作共享同一个提交边界。"""
from __future__ import annotations

import copy
from typing import Any

from mino_nexus.casework.run_merge import initial_checkpoint, merge_committed_state
from mino_nexus.contract.execution_report import LIVE_TASK_STATUSES, task_is_live


def slim_doc(doc: dict[str, Any]) -> dict[str, Any]:
    """落库前去掉 engine_steps 里的截图，避免单条任务涨到几十 MB。"""
    for case in doc.get("cases") or []:
        if not isinstance(case, dict):
            continue
        steps = case.get("engine_steps")
        if not isinstance(steps, list):
            continue
        for step in steps:
            if not isinstance(step, dict):
                continue
            thumb = str(step.get("thumb") or "")
            if thumb.startswith("/static/"):
                continue
            if thumb:
                step["thumb"] = ""
    return doc


def run_row(row: dict) -> Any:
    from mino_nexus.models.run import AppRegressionRun

    return AppRegressionRun(
        run_id=str(row["run_id"]),
        owner_user_id=str(row.get("owner_user_id") or row.get("plugin_user_id") or ""),
        app_id=str(row.get("app_id") or ""),
        run_type=str(row.get("run_type") or "manual"),
        sn=str(row.get("sn") or ""),
        platform=str(row.get("platform") or "android"),
        status=str(row.get("status") or ""),
        total=float(row.get("total") or 0),
        passed=float(row.get("passed") or 0),
        failed=float(row.get("failed") or 0),
        error=str(row.get("error") or ""),
        payload=dict(row),
        started_at=str(row.get("started_at") or ""),
        finished_at=row.get("finished_at"),
    )


def _reuse_or_register_request(db, doc: dict) -> bool:
    """命中同一身份的同一请求时，原地换回首次提交的任务，不再准入。"""
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.run_admission import RunAdmission

    receipt = db.query(RunAdmission).filter_by(
        owner_user_id=doc["owner_user_id"], request_id=doc["client_request_id"],
    ).one_or_none()
    if receipt:
        if receipt.request_digest != doc.get("request_digest"):
            raise ValueError("run_request_conflict")
        original = db.get(AppRegressionRun, receipt.run_id)
        if original is None:
            raise ValueError("run_receipt_target_missing")
        doc.clear()
        doc.update(copy.deepcopy(original.payload))
        return True
    from mino_nexus.core.ids import prefixed

    db.add(RunAdmission(
        id=prefixed("admission"), owner_user_id=doc["owner_user_id"],
        request_id=doc["client_request_id"], request_digest=doc["request_digest"], run_id=doc["run_id"],
    ))
    return False


def _finalize_budget(db, doc: dict) -> None:
    from collections import Counter
    from mino_nexus.models.device_reservation import DeviceReservation
    from mino_nexus.contract.batch_policy import finalize_admitted_budget
    from mino_nexus.contract.step_pointer import compute_case_wall_budget_sec

    db.flush()
    reservations = db.query(DeviceReservation).filter_by(run_id=doc['run_id']).all()
    lanes = Counter()
    for row in reservations:
        if row.resource_key.startswith('web:') and ':lane:' in row.resource_key:
            lanes[row.resource_key[4:].rsplit(':lane:', 1)[0]] += 1
    finalize_admitted_budget(doc, lanes, compute_case_wall_budget_sec)


def upsert_run(doc: dict[str, Any], *, cancel_attempts: bool = False) -> None:
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.resources.device_admission import admit_in_transaction

    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        previous = db.get(AppRegressionRun, str(doc.get("run_id") or ""))
        if previous is None and doc.get("client_request_id") and _reuse_or_register_request(db, doc):
            return
        merge_committed_state(doc, previous)
        admit_in_transaction(db, doc)
        if previous is None:
            initial_checkpoint(doc)
            if doc.get("execution_policy"):
                _finalize_budget(db, doc)
        if doc.get('workflow_binding'):
            from mino_nexus.casework.workflow_gate import register_task
            register_task(doc['owner_user_id'], doc, db=db)
        from mino_nexus.casework.task_sheet_outbox import register as register_sheet_outbox
        register_sheet_outbox(db, doc)
        was_cancelled = bool((previous.payload if previous else {}).get("cancel_requested"))
        was_live = previous is None or previous.status in LIVE_TASK_STATUSES
        db.merge(run_row(doc))
        if cancel_attempts and task_is_live(doc):
            from mino_nexus.resources.scout_record_store import request_cancel_in_transaction

            request_cancel_in_transaction(db, doc["run_id"], doc["owner_user_id"])
        if doc.get("durable_reconciliation"):
            from mino_nexus.resources.run_reconciliation import ensure_in_transaction
            ensure_in_transaction(db, doc, wake=bool(doc.get("cancel_requested") and
                                                     (cancel_attempts or not was_cancelled)))
            if was_live and not task_is_live(doc) and doc.get("cases"):
                from mino_nexus.resources.allure_report_work import ensure_in_transaction as ensure_report
                ensure_report(db, doc)
