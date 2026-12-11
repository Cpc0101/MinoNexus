"""用例运行库。任务中心与 GET /case-runner/run 共用，落 app_regression_runs。"""
from __future__ import annotations

from contextlib import contextmanager
from mino_nexus.core.callback_scope import callback_boundary
from mino_nexus.action_space.scheme import normalize_action_scheme

import copy
from mino_nexus.platform.identity import current_user_id, require_user_id
import json
import re

from mino_nexus.core.case_text import line_text, looks_like_engine_step, spec_lines  # noqa: F401,E402
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Optional

_LOCK = threading.RLock()
_RESOURCE_CHANGED = threading.Condition(_LOCK)
_RESOURCE_EPOCH = 0
_LIVE: dict[str, dict[str, Any]] = {}
_CANCEL = set()


def _notify_resource_changed_locked() -> None:
    global _RESOURCE_EPOCH
    _RESOURCE_EPOCH += 1
    _RESOURCE_CHANGED.notify_all()


def resource_change_epoch() -> int:
    return _RESOURCE_EPOCH


def wait_resource_change_since(epoch: int, timeout: float) -> None:
    with _RESOURCE_CHANGED:
        if _RESOURCE_EPOCH == epoch:
            _RESOURCE_CHANGED.wait(timeout=timeout)

@contextmanager
def locked():
    # Every callback acquires its authenticated node fence before the run lock;
    # session_scope may re-enter the same fence inside the critical section.
    with callback_boundary(), _LOCK:
        yield


_CASE_TERMINAL = {
    "pass", "fail", "blocked", "declined", "skipped", "skip", "cancelled",
    "untestable", "unverifiable", "unexecutable",
    "product_fail", "tool_blocked", "env_blocked", "unverified",
}

_TASK_LIVE = frozenset({"running", "queued"})


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


_KEEP_RUNS = 400
_TRIM_INTERVAL_SEC = 60.0
_TRIM_NEXT_AT = 0.0
_TRIM_BATCH = 100
_TRIM_CURSOR = 0
_TRIM_SWEEP_LOCK = threading.Lock()
_THUMB_RE = re.compile(r'"thumb"\s*:\s*"(?!/static/)(?:[^"\\]|\\.)*"')


def _parse_payload(raw: Any) -> dict[str, Any]:
    """Drop legacy inline thumbnails before parsing; keep persisted static references."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if raw is None:
        return {}
    text_payload = raw if isinstance(raw, str) else str(raw)
    if not text_payload:
        return {}
    if len(text_payload) > 200_000 and '"thumb"' in text_payload:
        text_payload = _THUMB_RE.sub('"thumb":""', text_payload)
    try:
        data = json.loads(text_payload)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _slim_doc(doc: dict[str, Any]) -> dict[str, Any]:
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


def _fetch_payloads(
    *,
    limit: int,
    offset: int = 0,
    app_id: str = "",
    status: str = "",
    run_id: str = "",
) -> list[dict[str, Any]]:
    """先按索引列取出 run_id，再只读这一页的 payload。避免排序时把历史截图整表拉进内存。"""
    from sqlalchemy import text

    from mino_nexus.core.database import engine, ensure_db

    ensure_db()
    where = " WHERE 1=1"
    params: dict[str, Any] = {}
    if current_user_id():
        where += " AND owner_user_id = :owner"
        params["owner"] = current_user_id()
    if run_id:
        where += " AND run_id = :run_id"
        params["run_id"] = run_id
    if app_id:
        where += " AND app_id = :app_id"
        params["app_id"] = app_id
    if status:
        where += " AND status = :status"
        params["status"] = status
    with engine.connect() as conn:
        if run_id:
            id_rows = conn.execute(
                text(f"SELECT run_id FROM app_regression_runs{where}"),
                params,
            ).fetchall()
        else:
            params["limit"] = max(0, int(limit))
            params["offset"] = max(0, int(offset))
            id_rows = conn.execute(
                text(
                    "SELECT run_id FROM app_regression_runs"
                    f"{where} ORDER BY started_at DESC LIMIT :limit OFFSET :offset"
                ),
                params,
            ).fetchall()
        ids = [str(r[0]) for r in id_rows if r and r[0]]
        if not ids:
            return []
        binds = {f"id{i}": rid for i, rid in enumerate(ids)}
        placeholders = ", ".join(f":id{i}" for i in range(len(ids)))
        payload_rows = conn.execute(
            text(f"SELECT run_id, payload FROM app_regression_runs WHERE run_id IN ({placeholders})"),
            binds,
        ).fetchall()
    by_id: dict[str, dict[str, Any]] = {}
    for rid, raw in payload_rows:
        doc = _parse_payload(raw)
        if doc.get("run_id"):
            by_id[str(rid)] = doc
    return [by_id[rid] for rid in ids if rid in by_id]


def _count_runs(*, app_id: str = "", status: str = "") -> int:
    from sqlalchemy import text

    from mino_nexus.core.database import engine, ensure_db

    ensure_db()
    sql = "SELECT COUNT(*) FROM app_regression_runs WHERE 1=1"
    params: dict[str, Any] = {}
    if current_user_id():
        sql += " AND owner_user_id = :owner"
        params["owner"] = current_user_id()
    if app_id:
        sql += " AND app_id = :app_id"
        params["app_id"] = app_id
    if status:
        sql += " AND status = :status"
        params["status"] = status
    with engine.connect() as conn:
        return int(conn.execute(text(sql), params).scalar() or 0)


def _distinct_app_ids() -> list[str]:
    from sqlalchemy import text

    from mino_nexus.core.database import engine, ensure_db

    ensure_db()
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT DISTINCT app_id FROM app_regression_runs WHERE app_id != '' AND (:owner = '' OR owner_user_id = :owner)"), {"owner": current_user_id()}
        ).fetchall()
    return [str(r[0]) for r in rows if r and r[0]]


def _upsert_run(doc: dict[str, Any], *, cancel_attempts: bool = False) -> None:
    from mino_nexus.core.database import session_scope

    from sqlalchemy import text
    from mino_nexus.resources.device_admission import admit_in_transaction
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.casework.run_write_safety import merge
        previous = db.get(AppRegressionRun, str(doc.get("run_id") or ""))
        if previous is None and doc.get("client_request_id"):
            from mino_nexus.models.run_admission import RunAdmission
            receipt = db.query(RunAdmission).filter_by(owner_user_id=doc["owner_user_id"], request_id=doc["client_request_id"]).one_or_none()
            if receipt:
                if receipt.request_digest != doc.get("request_digest"):
                    raise ValueError("run_request_conflict")
                original = db.get(AppRegressionRun, receipt.run_id)
                if original is None:
                    raise ValueError("run_receipt_target_missing")
                doc.clear()
                doc.update(copy.deepcopy(original.payload))
                return
            from mino_nexus.core.ids import prefixed
            db.add(RunAdmission(id=prefixed("admission"), owner_user_id=doc["owner_user_id"],
                request_id=doc["client_request_id"], request_digest=doc["request_digest"], run_id=doc["run_id"]))
        from mino_nexus.casework.worker_checkpoint import initial, KEY
        if previous is not None and KEY in previous.payload:
            doc[KEY] = copy.deepcopy(previous.payload[KEY])
        elif previous is not None:
            doc.pop(KEY, None)
        guards = merge(previous.payload if previous else None, doc)
        from mino_nexus.casework.write_reconciliation import merge_receipts
        reconciliations = merge_receipts(previous.payload if previous else None, doc)
        if previous is not None:
            frozen = previous.payload
            preserved_scout_summary = False
            if "resource_queue" in frozen:
                doc["resource_queue"] = copy.deepcopy(frozen["resource_queue"])
                if task_is_live(doc):
                    doc["status"] = previous.status
            if frozen.get("cancel_requested"):
                doc["cancel_requested"] = True
            for field in ("owner_user_id", "plugin_user_id", "client_request_id", "request_digest", "derived_from",
                          "workflow_binding", "sheet_result_binding", "quality_binding", "revision", "expected_build", "source_context", "debug_origin", "execution_kind", "workspace", "debug_app_key", "debug_node_id", "debug_start_request", "case_inputs", "case_matrix", "requested_total", "skipped_cases", "coverage", "sns", "device_targets", "platforms_by_sn",
                          "environment_baseline_digest", "execution_policy", "execution_selection", "retry_contract", "bundle_queue_rank"):
                if field in frozen:
                    doc[field] = copy.deepcopy(frozen[field])
            before = {case.get("execution_unit_id"): case for case in frozen.get("cases") or []}
            incoming = {case.get("execution_unit_id"): case for case in doc.get("cases") or []}
            if before and all(before) and set(before) != set(incoming):
                raise ValueError("run_execution_selection_immutable")
            for case in doc.get("cases") or []:
                original_case = before.get(case.get("execution_unit_id")) or {}
                if original_case.get("reason_code") == "record_manually_closed":
                    case.clear()
                    case.update(copy.deepcopy(original_case))
                    continue
                if original_case.get("dynamic_account_retry") and case.get("report_run_id") != original_case.get("report_run_id"):
                    case.clear()
                    case.update(copy.deepcopy(original_case))
                if (case.get("report_run_id") == original_case.get("report_run_id")
                        and original_case.get("record_source") == "scout"
                        and int(original_case.get("summary_version") or 0) > int(case.get("summary_version") or 0)):
                    case.clear()
                    case.update(copy.deepcopy(original_case))
                    preserved_scout_summary = True
                for field in ("execution_contract", "execution_target_id", "expected_build", "inputs", "matrix_variant_id", "script_path", "case_id", "sn", "execution_unit_id", "frozen_identity", "source_revision_id", "v5_publication", "retry_count", "retry_of", "retry_of_execution_unit_id", "attempt_deadline_at", "scout_admission_deadline_at", "admission_account_id", "admission_account_slots", "admission_account_filters", "runtime_account_selectors", "dynamic_account_retry", "bundle_order", "account_requirements"):
                    if field in original_case:
                        case[field] = copy.deepcopy(original_case[field])
            if preserved_scout_summary:
                _recompute(doc)
        if previous is not None and previous.status not in _TASK_LIVE:
            frozen = copy.deepcopy(previous.payload)
            doc.clear()
            doc.update(frozen)
        if guards:
            doc["write_safety"] = guards
        if reconciliations:
            doc["write_reconciliation"] = reconciliations
        admit_in_transaction(db, doc)
        if previous is None:
            initial(doc)
        if previous is None and doc.get('execution_policy'):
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
        if doc.get('workflow_binding'):
            from mino_nexus.casework.workflow_gate import register_task
            register_task(doc['owner_user_id'], doc, db=db)
        from mino_nexus.casework.task_sheet_outbox import register as register_sheet_outbox
        register_sheet_outbox(db, doc)
        was_cancelled = bool((previous.payload if previous else {}).get("cancel_requested"))
        was_live = previous is None or previous.status in _TASK_LIVE
        db.merge(_run_row(doc))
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


def trim_history() -> None:
    """Advisory bounded cleanup, invoked by the existing policy worker, never put."""
    global _TRIM_NEXT_AT
    if not _TRIM_SWEEP_LOCK.acquire(blocking=False):
        return
    try:
        current = time.monotonic()
        if current < _TRIM_NEXT_AT:
            return
        _TRIM_NEXT_AT = current + _TRIM_INTERVAL_SEC
        try:
            _trim_runs()
        finally:
            _TRIM_NEXT_AT = time.monotonic() + _TRIM_INTERVAL_SEC
    finally:
        _TRIM_SWEEP_LOCK.release()


def _retention_refs(conn, ids):
    from sqlalchemy import text
    binds = {f'id{i}': rid for i, rid in enumerate(ids)}
    keys = ', '.join(':' + key for key in binds)
    refs = {str(r[0]) for r in conn.execute(text(f'SELECT run_id FROM run_admissions WHERE run_id IN ({keys})'), binds)}
    refs.update(str(r[0]) for r in conn.execute(text(f"SELECT json_extract(payload, '$.derived_from') FROM app_regression_runs WHERE json_extract(payload, '$.derived_from') IN ({keys})"), binds))
    refs.update(str(r[0]) for r in conn.execute(text(f"SELECT tasks.key FROM agent_workflows, json_each(state, '$.task_contexts') AS tasks WHERE tasks.key IN ({keys})"), binds))
    refs.update(str(r[0]) for r in conn.execute(text(f"""
        SELECT s.target_id FROM assistant_subscriptions s JOIN app_regression_runs r
          ON r.run_id=s.target_id AND r.owner_user_id=s.user_id
        WHERE s.kind='run_done' AND s.status IN ('active','uncertain','blocked') AND s.target_id IN ({keys})
    """), binds))
    refs.update(str(r[0]) for r in conn.execute(text(f"""
        SELECT w.task_id FROM allure_report_work w JOIN app_regression_runs r
          ON r.run_id=w.task_id AND r.owner_user_id=w.owner_user_id
        WHERE w.state IN ('pending','retry','running','partial') AND w.task_id IN ({keys})
    """), binds))
    return refs


def _retention_unresolved(raw, json_kind):
    # Missing legacy metadata and explicit non-objects are not deletion evidence.
    if json_kind != 'object':
        return True
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(value, dict):
            return True
        # run_write_safety.merge defines the ledger states; only these terminal
        # states settle entries. Empty objects contain no recorded write intent.
        return any(not isinstance(entry, dict)
                   or entry.get('state') not in {'settled', 'recovered'}
                   for entry in value.values())
    except (ValueError, TypeError, AttributeError):
        return True


def _trim_runs(keep: int = _KEEP_RUNS) -> None:
    from sqlalchemy import text
    from mino_nexus.core.database import engine, ensure_db, override_sqlite_busy_timeout
    global _TRIM_CURSOR
    ensure_db()
    order = "SELECT run_id FROM app_regression_runs WHERE status NOT IN ('running', 'queued') ORDER BY started_at ASC, run_id ASC LIMIT :extra"
    with engine.connect() as conn:
        total = int(conn.execute(text('SELECT COUNT(*) FROM app_regression_runs')).scalar() or 0)
        extra = total - int(keep)
        if extra <= 0:
            _TRIM_CURSOR = 0
            return
        offset = _TRIM_CURSOR if _TRIM_CURSOR < extra else 0
        rows = conn.execute(text("SELECT run_id, json_extract(payload, '$.write_safety'), json_type(payload, '$.write_safety') FROM app_regression_runs WHERE status NOT IN ('running', 'queued') ORDER BY started_at ASC, run_id ASC LIMIT :limit OFFSET :offset"),
            {'limit': min(_TRIM_BATCH, extra - offset), 'offset': offset}).fetchall()
        _TRIM_CURSOR = offset + len(rows) if rows and offset + len(rows) < extra else 0
        if not rows:
            return
        refs = _retention_refs(conn, [str(row[0]) for row in rows])
        ids = [str(row[0]) for row in rows if str(row[0]) not in refs and not _retention_unresolved(row[1], row[2])]
        if not ids:
            return
        # End the read snapshot before taking an independent immediate transaction.
        conn.rollback()
        override_sqlite_busy_timeout(conn, 0)
        conn.commit()
        if not _LOCK.acquire(blocking=False):
            return
        try:
            # Maintenance must not wait for a writer while holding the run lock.
            conn.execute(text('BEGIN IMMEDIATE'))
            current_extra = int(conn.execute(text('SELECT COUNT(*) FROM app_regression_runs')).scalar() or 0) - int(keep)
            if current_extra <= 0:
                conn.rollback()
                return
            binds = {f'id{i}': rid for i, rid in enumerate(ids)}
            keys = ', '.join(':' + key for key in binds)
            fresh = conn.execute(text(f"SELECT run_id, json_extract(payload, '$.write_safety'), json_type(payload, '$.write_safety') FROM app_regression_runs WHERE run_id IN ({keys}) AND run_id IN ({order})"), {**binds, 'extra': current_extra}).fetchall()
            refs = _retention_refs(conn, [str(row[0]) for row in fresh]) if fresh else set()
            deleted = [str(row[0]) for row in fresh if str(row[0]) not in refs and not _retention_unresolved(row[1], row[2])]
            if deleted:
                values = {f'd{i}': rid for i, rid in enumerate(deleted)}
                placeholders = ', '.join(':' + key for key in values)
                conn.execute(text(f'DELETE FROM app_regression_runs WHERE run_id IN ({placeholders})'), values)
            conn.commit()
            for rid in deleted:
                _LIVE.pop(rid, None)
            if _TRIM_CURSOR:
                _TRIM_CURSOR = max(0, _TRIM_CURSOR - len(deleted))
        finally:
            _LOCK.release()


def _run_row(row: dict) -> Any:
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


_RUN_ID_LOCK = threading.Lock()
_LAST_RUN_ID = ""


def new_run_id() -> str:
    global _LAST_RUN_ID
    from mino_nexus.core.ids import task_id

    with _RUN_ID_LOCK:
        for _ in range(20):
            rid = task_id()
            if rid != _LAST_RUN_ID and get(rid) is None:
                _LAST_RUN_ID = rid
                return rid
            time.sleep(0.001)
    raise RuntimeError("run_id_exhausted")


def report_run_id(run_id: str, case_id: str, *, sn: str = "", coverage: str = "once") -> str:
    """Session / stream 主键：有机型绑定时带 sn，避免多机并行写同一条 log。"""
    rid = str(run_id or "").strip()
    cid = str(case_id or "").strip()
    device = str(sn or "").strip()
    if not cid:
        return rid
    if device:
        return f"{rid}::{cid}::{device}"
    return f"{rid}::{cid}"





def _run_case_meta(raw: dict[str, Any]) -> dict[str, Any]:
    """任务快照只带跑起来要读的编译结果。操作阶段不再现场编译。"""
    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    kept: dict[str, Any] = {}
    plans = meta.get("step_program_keys")
    if isinstance(plans, dict):
        kept["step_program_keys"] = plans
    auto = meta.get("ui_automation")
    if isinstance(auto, dict):
        kept["ui_automation"] = auto
    return kept


def seed_case(run_id: str, raw: dict[str, Any], index: int, *, sn: str = "", coverage: str = "once") -> dict[str, Any]:
    from mino_nexus.casework.run_comparison import frozen_identity
    cid = str(raw.get("case_id") or "").strip()
    if not cid:
        raise ValueError("case_id_required")
    steps = spec_lines(raw.get("steps"))
    expected = spec_lines(raw.get("expected"))
    steps_raw = str(raw.get("steps_raw") or "").strip() or "\n".join(
        f"{i + 1}. {t}" for i, t in enumerate(steps)
    )
    expected_raw = str(raw.get("expected_raw") or "").strip() or "\n".join(
        f"{i + 1}. {t}" for i, t in enumerate(expected)
    )
    title = str(raw.get("title") or raw.get("name") or "").strip() or cid
    return {
        "case_id": cid,
        "execution_unit_id": "unit" + uuid.uuid5(uuid.NAMESPACE_URL, f"{run_id}:{cid}:{sn}:{index}").hex,
        "frozen_identity": frozen_identity(raw),
        "source_revision_id": raw.get("source_revision_id") or "",
        "name": title,
        "title": title,
        "sn": sn,
        "status": "pending",
        "report_run_id": ("matrix" + uuid.uuid5(uuid.NAMESPACE_URL, f"{run_id}:{cid}:{sn}:{raw['matrix_variant_id']}").hex
                          if raw.get("matrix_variant_id") else report_run_id(run_id, cid, sn=sn, coverage=coverage)),
        "matrix_variant_id": str(raw.get("matrix_variant_id") or ""),
        **({"quality_case_revision": dict(raw["quality_case_revision"])} if raw.get("quality_case_revision") else {}),
        "summary": "",
        "elapsed_ms": 0,
        "hitl": False,
        "module": str(raw.get("module") or "").strip(),
        "precondition": str(raw.get("precondition") or "").strip(),
        "steps": steps,
        "expected": expected,
        "steps_raw": steps_raw,
        "expected_raw": expected_raw,
        "engine_steps": [],
        "platform": str(raw.get("platform") or "").strip(),
        "web_capabilities": [str(x) for x in (raw.get("web_capabilities") or [])],
        "script_path": str(raw.get("script_path") or "").strip(),
        "requirement_id": str(raw.get("requirement_id") or "").strip(),
        "point_ids": [str(x).strip() for x in (raw.get("point_ids") or []) if str(x).strip()],
        "steps_parsed": [str(x) for x in (raw.get("steps_parsed") or []) if str(x).strip()],
        "expected_parsed": [str(x) for x in (raw.get("expected_parsed") or []) if str(x).strip()],
        "meta": _run_case_meta(raw),
        "error": "",
        "project_id": raw.get("project_id", ""),
        "resource_key": copy.deepcopy(raw.get("resource_key")),
        "case_scene": copy.deepcopy(raw.get("case_scene")),
        "inputs": copy.deepcopy(raw.get("inputs") or {}),
        "account_requirements": copy.deepcopy(raw.get("account_requirements")),
        "account_template_id": str(raw.get("account_template_id") or raw.get("template_id") or ""),
        "v5_publication": copy.deepcopy(raw.get("v5_publication")),
        "v5_plan_state": raw.get("v5_plan_state", "draft"),
        "wall_budget_sec": raw.get("wall_budget_sec", 0),
    }


def _recompute(doc: dict[str, Any]) -> dict[str, Any]:
    cases = [c for c in (doc.get("cases") or []) if isinstance(c, dict)]
    from mino_nexus.contract.execution_report import task_report
    report = task_report(doc)
    doc["statistics"] = report
    execution, formal = report["execution_units"], report["formal"]
    doc.update(total=execution["total"], completed=execution["completed"],
               executed=execution["executed"], not_run=execution["not_run"],
               execution_unknown=execution["execution_unknown"],
               **{key: formal[key] for key in ("passed", "failed", "blocked", "declined", "cancelled", "skipped", "unverified")})
    for terminal in ("product_fail", "tool_blocked", "env_blocked"):
        doc[terminal] = sum(1 for c in cases if c.get("status") == terminal)
    completed = execution["completed"]
    current = ""
    for c in cases:
        if c.get("status") == "running":
            current = str(c.get("case_id") or "")
            break
    doc["current_case_id"] = current
    total = doc["total"]
    doc["progress"] = min(100, int(completed / total * 100 + 0.5)) if total else 0
    doc["pass_rate"] = formal["pass_rate"]
    return doc


def _report_url(doc: dict[str, Any], *, db=None) -> str:
    from urllib.parse import quote
    from mino_nexus.core.public_endpoints import workbench_base
    origin = workbench_base()
    if not origin:
        return ""
    project = str(doc.get("project_id") or "")
    if not project and doc.get("app_id"):
        from mino_nexus.resources.project_store import require_app
        try:
            project = str(require_app(doc["app_id"], db=db).get("project_id") or "")
        except (KeyError, ValueError, PermissionError):
            return ""
    if not project or not doc.get("app_id"):
        return ""
    return origin + "/testing/projects/" + quote(project, safe="") + "/apps/" + quote(str(doc["app_id"]), safe="") + "/tasks/" + quote(str(doc.get("run_id") or ""), safe="")


def to_task_json(doc: dict[str, Any] | None, *, include_cases: bool = True, db=None) -> dict[str, Any]:
    from mino_nexus.casework.run_write_safety import unresolved
    from mino_nexus.resources.device_admission import only_resource_waits, public_account_waits, public_dispatch_waits, public_waits

    from mino_nexus.core.nexus_time import timestamp
    doc = copy.deepcopy(doc or {})
    for field in ("created_at", "started_at", "finished_at"):
        if doc.get(field):
            doc[field] = timestamp(doc[field])
    doc = _recompute(doc)
    if not doc.get("app_name") and doc.get("app_id"):
        from mino_nexus.resources.project_store import find_app
        app = find_app(str(doc["app_id"]), db=db)
        if app:
            doc["app_name"] = app["name"]
    sns = [str(x).strip() for x in (doc.get("sns") or []) if str(x).strip()]
    sn = str(doc.get("sn") or (sns[0] if sns else ""))
    if sn and sn not in sns:
        sns.insert(0, sn)
    waits = [*public_waits(doc), *public_account_waits(doc), *public_dispatch_waits(doc)]
    task = {
        "task_id": doc.get("run_id") or doc.get("task_id") or "",
        "client_request_id": doc.get("client_request_id") or "",
        "execution_kind": doc.get("execution_kind", "case"),
        **({"workspace": doc.get("workspace", "")} if doc.get("execution_kind") == "debug" else {}),
        "derived_from": doc.get("derived_from") or "",
        "execution_policy": copy.deepcopy(doc.get("execution_policy") or {}),
        "run_id": doc.get("run_id") or "",
        "app_id": doc.get("app_id") or "",
        "app_name": doc.get("app_name") or "",
        "project_id": doc.get("project_id") or "",
        "source_context": copy.deepcopy(doc.get("source_context") or {}),
        "debug_origin": copy.deepcopy(doc.get("debug_origin") or {}),
        "workflow_binding": copy.deepcopy(doc.get("workflow_binding") or {}),
        "report_url": _report_url(doc, db=db),
        "cancel_requested": bool(doc.get("cancel_requested")),
        "execution_pending": task_is_live(doc),
        "waiting_resources": waits,
        "resource_wait_only": only_resource_waits(doc, waits),
        "run_type": doc.get("run_type") or "manual",
        "sn": sn,
        "sns": sns,
        "coverage": doc.get("coverage") or "once",
        "platform": doc.get("platform") or "android",
        "platforms_by_sn": dict(doc.get("platforms_by_sn") or {}),
        "env_profile": doc.get("env_profile") or "",
        "env_surface": doc.get("env_surface") or "",
        "action_scheme": normalize_action_scheme(doc.get("action_scheme")),
        "resource_isolated": bool(unresolved(doc) or doc.get("resource_isolated")
                                  or any(case.get("resource_isolated") for case in doc.get("cases") or [])
                                  or any(wait.get("verification_state") == "timed_out" for wait in waits)),
        "resource_resolution": copy.deepcopy(doc.get("resource_resolution")),
        "isolation_exit": copy.deepcopy(doc.get("isolation_exit")),
        "package": doc.get("package") or "",
        "requirement_id": doc.get("requirement_id") or "",
        "release_id": doc.get("release_id") or "",
        "slot_id": doc.get("slot_id") or "",
        "status": doc.get("status") or "running",
        "total": doc.get("total") or 0,
        "requested_total": doc.get("requested_total", doc.get("total") or 0),
        "skipped_cases": copy.deepcopy(doc.get("skipped_cases") or []),
        "execution_selection": copy.deepcopy(doc.get("execution_selection") or {}),
        "completed": doc.get("completed") or 0,
        "passed": doc.get("passed") or 0,
        "failed": doc.get("failed") or 0,
        "blocked": doc.get("blocked") or 0,
        "declined": doc.get("declined") or 0,
        "skipped": doc.get("skipped") or 0,
        "revision": doc.get("revision") or "",
        "repo_url": doc.get("repo_url") or "",
        "repo_branch": doc.get("repo_branch") or "",
        "untestable": doc.get("untestable") or 0,
        "progress": doc.get("progress") or 0,
        "pass_rate": doc.get("pass_rate"),
        "statistics": copy.deepcopy(doc["statistics"]),
        "result_status": doc["statistics"]["result_status"],
        "executed": doc["executed"], "not_run": doc["not_run"],
        "execution_unknown": doc["execution_unknown"],
        "cancelled": doc["cancelled"], "unverified": doc["unverified"],
        "error": doc.get("error") or "",
        "provider_name": doc.get("provider_name") or "",
        "model_name": doc.get("model_name") or "",
        "started_at": doc.get("started_at") or "",
        "finished_at": doc.get("finished_at") or None,
        "busy": task_is_live(doc),
        "current_case_id": doc.get("current_case_id") or "",
        "title": doc.get("title") or "",
        "engine": doc.get("engine") or "agent",
        "execution_mode": doc.get("execution_mode") or "",
        "boot_ms": int(doc.get("boot_ms") or 0),
        "boot_phases": list(doc.get("boot_phases") or []),
        "allure_report": copy.deepcopy(doc.get("allure_report") or {}),
        "case_matrix": copy.deepcopy(doc.get("case_matrix") or {}),
    }
    cases = [c for c in (doc.get("cases") or []) if isinstance(c, dict)]
    if any(c.get("record_source") == "scout" for c in cases):
        from mino_nexus.resources.scout_record_store import for_task
        from mino_nexus.platform.identity import execution_user
        with execution_user(str(doc.get("owner_user_id") or doc.get("plugin_user_id") or "")):
            index = {row["session_id"]: row for row in for_task(str(doc.get("run_id") or ""))}
        for case in cases:
            record = index.get(case.get("session_id"))
            if record:
                case.update(status_sync_at=record["updated_at"], summary_version=record["summary_version"],
                            detail_availability=record["summary"].get("detail_availability", "pending"))
    if include_cases:
        task["cases"] = [_public_case(c) for c in cases]
    else:
        # 列表也要带用例名/状态，否则执行批次只能显示任务号。
        task["cases"] = [_case_brief(c) for c in cases]
    if not task["title"] and cases:
        names = [str(c.get("name") or c.get("case_id") or "").strip() for c in cases]
        names = [n for n in names if n]
        if len(names) == 1:
            task["title"] = names[0]
        elif names:
            task["title"] = f"{names[0]} 等 {len(cases)} 条"
    if include_cases:
        from mino_nexus.contract.case_receipts import project
        task["observability"] = project(task)
    return task


_CASE_BRIEF_KEYS = (
    "case_id", "name", "title", "sn", "status", "summary", "report_run_id", "matrix_variant_id",
    "session_id", "duration_ms", "attempt_id", "record_source", "record_node_id",
    "detail_availability", "status_sync_at", "summary_version", "assertions", "source_coverage",
    "phases", "elapsed_ms", "module", "platform", "hitl", "test_report", "run_purpose",
    "execution_started", "started_at", "finished_at", "sealed", "last_event_seq", "reason_code", "source_hash", "contract_hash", "source_text_hash", "case_body_started", "execution_evidence", "script_path", "revision",
    "failure_stage", "case_step", "session_state", "session_age_ms", "command", "active_command",
)


def _case_display_title(case: dict[str, Any]) -> str:
    return str(case.get("title") or case.get("name") or case.get("case_id") or "").strip()


def _case_brief(case: dict[str, Any]) -> dict[str, Any]:
    out = {k: case.get(k) for k in _CASE_BRIEF_KEYS}
    out["title"] = _case_display_title(case)
    out["elapsed_ms"] = int(case.get("elapsed_ms") or 0)
    out["hitl"] = bool(case.get("hitl"))
    duration = case.get("duration_ms")
    out["duration_ms"] = int(duration) if isinstance(duration, int) else None
    out["session_id"] = str(case.get("session_id") or "") or None
    return out


def _public_case(case: dict[str, Any]) -> dict[str, Any]:
    """详情接口：保留用例原文，执行轨迹单独放 engine_steps。"""
    row = dict(case)
    row.pop("runtime_account_selectors", None)
    row["title"] = _case_display_title(row)
    leaked = [x for x in (row.get("steps") or []) if looks_like_engine_step(x)]
    if leaked and not row.get("engine_steps"):
        row["engine_steps"] = leaked
    if leaked:
        row["steps"] = spec_lines(row.get("steps"))
    row.setdefault("engine_steps", [])
    return row


def put(doc: dict[str, Any], *, cancel_attempts: bool = False) -> dict[str, Any]:
    started = time.perf_counter()
    doc = _slim_doc(_recompute(doc))
    rid = str(doc.get("run_id") or "")
    prepared = time.perf_counter()
    with locked():
        acquired = time.perf_counter()
        _upsert_run(doc, cancel_attempts=cancel_attempts)
        persisted = time.perf_counter()
        _cache_committed_locked(str(doc.get("run_id") or rid), doc)
        if not task_is_live(doc) or doc.get("cancel_requested"):
            _notify_resource_changed_locked()
        trimmed = time.perf_counter()
    from mino_nexus.core.wait_signals import signals
    signals.publish(("run", str(doc.get("owner_user_id") or ""), str(doc.get("run_id") or rid)))
    result = copy.deepcopy(doc)
    finished = time.perf_counter()
    if finished - started >= 0.1:
        from mino_nexus.core.log import SLog
        SLog.i("RunStore", f"PERF run={rid} prepare_ms={(prepared-started)*1000:.2f} "
            f"lock_ms={(acquired-prepared)*1000:.2f} persist_ms={(persisted-acquired)*1000:.2f} "
            f"trim_ms={(trimmed-persisted)*1000:.2f} copy_ms={(finished-trimmed)*1000:.2f}")
    return result


def _cache_committed_locked(run_id: str, doc: dict) -> None:
    # Terminal receipts and verdicts remain in SQLite; only active documents need an overlay.
    if task_is_live(doc):
        _LIVE[run_id] = doc
    else:
        _LIVE.pop(run_id, None)


def wait_for_resource_group(run_id: str, group: str, *, wait=True) -> dict[str, Any] | None:
    """Claim a queued group without changing its task or execution unit identity."""
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.resources.device_admission import claim_waiting_group
    from mino_nexus.resources.run_budget import remaining
    from mino_nexus.resources.queue_deadline import expired, mark_expired, wait_seconds

    while True:
        with locked():
            doc = get(run_id)
            if not task_is_live(doc) or cancel_requested(run_id):
                return None
            entry = (doc.get("resource_queue") or {}).get(group)
            if entry is None or entry.get("mode") == "bundle" or entry["state"] == "reserved":
                return doc
            if entry["state"] != "waiting":
                return None
            policy = doc.get("execution_policy") or {}
            if policy.get("run_wall_budget_sec") and remaining(doc) == 0 and not expired(doc, entry):
                return None
            with session_scope() as db:
                db.execute(text("BEGIN IMMEDIATE"))
                row = db.get(AppRegressionRun, run_id)
                if row is None or row.owner_user_id != require_user_id() or row.status not in _TASK_LIVE:
                    return None
                current = copy.deepcopy(row.payload)
                if current.get("cancel_requested"):
                    return None
                current_entry = current["resource_queue"][group]
                timed_out = current_entry["state"] == "expired" or (
                    current_entry["state"] == "waiting" and expired(current, current_entry))
                if timed_out:
                    mark_expired(current_entry)
                acquired = not timed_out and claim_waiting_group(db, current, group)
                timed_out = current_entry["state"] == "expired"
                if acquired:
                    # An implicit batch execution budget must not be used up by time waiting for a device.
                    policy = current.get("execution_policy") or {}
                    if not policy.get("run_wall_budget_sec") and policy.get("batch_budget_seconds"):
                        policy["batch_deadline_at"] = max(float(policy.get("batch_deadline_at") or 0),
                                                         time.time() + policy["batch_budget_seconds"])
                    row.status = current["status"]
                changed = current != row.payload
                if changed:
                    row.payload = current
            if changed:
                _cache_committed_locked(run_id, current)
                _notify_resource_changed_locked()
            if timed_out:
                return None
            if acquired:
                return current
            if not wait:
                return None
            epoch = _RESOURCE_EPOCH
            delay = wait_seconds(current, current_entry)
        wait_resource_change_since(epoch, delay)


def notify_resource_change() -> None:
    with _RESOURCE_CHANGED:
        _notify_resource_changed_locked()


def wait_resource_change(timeout=2) -> None:
    with _RESOURCE_CHANGED:
        _RESOURCE_CHANGED.wait(timeout=timeout)


def resume_account_execution_budget(run_id: str) -> None:
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.resources.run_budget import remaining

    with locked():
        with session_scope() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            row = db.get(AppRegressionRun, run_id)
            if row is None or row.owner_user_id != require_user_id() or row.status not in _TASK_LIVE:
                return
            doc = copy.deepcopy(row.payload)
            policy = doc.get("execution_policy") or {}
            if policy.get("run_wall_budget_sec") or not policy.get("batch_budget_seconds") or remaining(doc) != 0:
                return
            policy["batch_deadline_at"] = time.time() + policy["batch_budget_seconds"]
            row.payload = doc
        _cache_committed_locked(run_id, doc)


def release_finished_resource_group(run_id: str, group: str) -> None:
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.device_reservation import DeviceReservation
    from mino_nexus.models.execution_resource import ExecutionResource
    from mino_nexus.models.resource_ops import DeviceResourceLease
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.records.write_state import unresolved
    from mino_nexus.resources.device_admission import _reservation_in_group, public_waits
    from mino_nexus.resources.scout_record_store import release_evidence_confirmed, view

    with locked():
        with session_scope() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            row = db.get(AppRegressionRun, run_id)
            if row is None or row.owner_user_id != require_user_id() or row.status not in _TASK_LIVE:
                return
            doc = copy.deepcopy(row.payload)
            entry = (doc.get("resource_queue") or {}).get(group)
            if not entry or entry["state"] != "reserved":
                return
            sns = entry["sns"]
            if any(str(case.get("status") or "pending") not in _CASE_TERMINAL
                   for case in doc.get("cases") or [] if case.get("sn") in sns):
                return
            if any(not write.get("sn") or write["sn"] in sns for write in unresolved(doc)):
                return
            if db.query(ExecutionResource).filter(ExecutionResource.run_id == run_id,
                    ExecutionResource.sn.in_(sns), ExecutionResource.state != "released").first():
                return
            if db.query(DeviceResourceLease).filter(DeviceResourceLease.run_id == run_id,
                    DeviceResourceLease.sn.in_(sns)).first():
                return
            for record in db.query(ScoutRecord).filter(ScoutRecord.task_id == run_id, ScoutRecord.sn.in_(sns)):
                if not release_evidence_confirmed(view(record)):
                    return
            for reservation in db.query(DeviceReservation).filter_by(run_id=run_id):
                if _reservation_in_group(reservation.resource_key, group):
                    db.delete(reservation)
            entry["state"] = "released"
            if not any(item["state"] == "reserved" for item in doc["resource_queue"].values()) and public_waits(doc):
                row.status = doc["status"] = "queued"
            row.payload = doc
        _cache_committed_locked(run_id, doc)
        _notify_resource_changed_locked()



def get(run_id: str) -> Optional[dict[str, Any]]:
    rid = str(run_id or "").strip()
    if not rid:
        return None
    with locked():
        if rid in _LIVE:
            doc = _LIVE[rid]
            if current_user_id() and doc.get("owner_user_id") != current_user_id():
                return None
            return copy.deepcopy(doc)
    rows = _fetch_payloads(limit=1, run_id=rid)
    return copy.deepcopy(rows[0]) if rows else None


def get_persisted(db, run_id: str, *, owner_user_id: str) -> Optional[dict[str, Any]]:
    """Read a committed task within the caller's DB snapshot, without a cache lock."""
    from mino_nexus.models.run import AppRegressionRun

    row = db.get(AppRegressionRun, str(run_id or "").strip())
    return copy.deepcopy(row.payload) if row and row.owner_user_id == owner_user_id else None


def debug_formal_runs(session_id: str) -> dict:
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.platform.identity import require_user_id
    owner = require_user_id()
    where = "owner_user_id=:owner AND json_extract(payload, '$.debug_origin.session_id')=:session"
    with session_scope() as db:
        total = db.execute(text("SELECT COUNT(*) FROM app_regression_runs WHERE " + where), {"owner": owner, "session": session_id}).scalar()
        rows = db.execute(text("SELECT payload FROM app_regression_runs WHERE " + where + " ORDER BY started_at DESC LIMIT 200"), {"owner": owner, "session": session_id}).fetchall()
    return {"total": total, "truncated": total > len(rows), "items": [to_task_json(_parse_payload(row[0])) for row in rows]}


def list_runs(
    *,
    limit: int = 30,
    app_id: str = "",
    status: str = "",
    offset: int = 0,
) -> list[dict[str, Any]]:
    cap = max(0, int(limit or 30))
    off = max(0, int(offset or 0))
    want_app = str(app_id or "").strip()
    want_status = str(status or "").strip().lower()
    rows = _fetch_payloads(limit=cap, offset=off, app_id=want_app, status=want_status)
    by_id = {str(row["run_id"]): row for row in rows if row.get("run_id")}
    owner = current_user_id()
    with locked():
        for rid, live in _LIVE.items():
            if (owner and live.get("owner_user_id") != owner
                    or want_app and str(live.get("app_id") or "") != want_app
                    or want_status and str(live.get("status") or "") != want_status):
                continue
            if rid in by_id or off == 0:
                by_id[rid] = live
        page = sorted(by_id.values(), key=lambda doc: str(doc.get("started_at") or ""), reverse=True)
        return copy.deepcopy(page[:cap] if off == 0 else page)


def _task_summaries(app_id: str, status: str, limit: int, offset: int) -> list[dict[str, Any]]:
    # Select one owned page before loading payloads. Use the same projection as
    # task detail so cancellation, requested scope and late record availability
    # cannot disappear from summary=true; this does not read any Scout evidence.
    rows = _fetch_payloads(limit=limit, offset=offset, app_id=app_id, status=status)
    return [to_task_json(row, include_cases=False) for row in rows]


def last_case_results(app_id: str, case_ids: list[str] | None = None) -> dict[str, dict[str, Any]]:
    from sqlalchemy import bindparam, text
    from mino_nexus.core.database import engine, ensure_db

    ensure_db()
    if case_ids == []:
        return {}
    case_filter = " AND json_extract(item.value, '$.case_id') IN :case_ids" if case_ids is not None else ""
    statement = text(f"""
        WITH history AS (
            SELECT json_extract(item.value, '$.case_id') AS case_id,
                   COALESCE(json_extract(item.value, '$.status'), json_extract(item.value, '$.overall_status')) AS status,
                   COALESCE(json_extract(item.value, '$.fail_reason'), json_extract(item.value, '$.failure'),
                            json_extract(item.value, '$.error'), json_extract(item.value, '$.summary'), '') AS reason,
                   json_extract(item.value, '$.finished_at') AS at,
                   item.value AS case_json, run.run_id AS task_id,
                   ROW_NUMBER() OVER (PARTITION BY json_extract(item.value, '$.case_id')
                                      ORDER BY run.started_at DESC, run.run_id DESC) AS position
            FROM app_regression_runs AS run, json_each(run.payload, '$.cases') AS item
            WHERE run.app_id = :app_id AND (:owner = '' OR run.owner_user_id = :owner)
              AND COALESCE(json_extract(run.payload, '$.source_context.purpose'), '') != 'prepare'
              AND COALESCE(json_extract(item.value, '$.run_purpose'), json_extract(item.value, '$.test_report.run_purpose'), 'regression') IN ('regression', 'verification') {case_filter}
        )
        SELECT case_id, status, reason, at, case_json, task_id FROM history WHERE position = 1 AND case_id IS NOT NULL
    """)
    params: dict[str, Any] = {"app_id": app_id, "owner": current_user_id()}
    if case_ids is not None:
        statement = statement.bindparams(bindparam("case_ids", expanding=True))
        params["case_ids"] = list(dict.fromkeys(case_ids))
    with engine.connect() as conn:
        from mino_nexus.contract.execution_report import result
        latest = {}
        for row in conn.execute(statement, params).mappings():
            case = _parse_payload(row["case_json"])
            state = result(case)
            latest[row["case_id"]] = {"status": {"passed": "pass", "failed": "fail", "pending": "running"}.get(state, state),
                "reason": str(row["reason"] or ""), "at": row["at"] or "", "task_id": row["task_id"],
                "attempt_id": case.get("attempt_id") or "", "session_id": case.get("session_id") or "", "source_hash": case.get("source_hash") or ""}
        return latest


def list_tasks(app_id: str = "", status: str = "", limit: int = 50, offset: int = 0, summary: bool = False) -> dict[str, Any]:
    want = str(status or "").strip().lower()
    offset = max(0, int(offset or 0))
    limit = max(0, int(limit or 50))
    total = _count_runs(app_id=app_id, status=want)
    if summary:
        tasks = _task_summaries(app_id, want, min(limit, 200), offset)
    else:
        rows = list_runs(limit=limit, offset=offset, app_id=app_id, status=want)
        tasks = [to_task_json(r, include_cases=False) for r in rows]
    return {
        "items": tasks,
        "total": total,
        "limit": limit,
        "offset": offset,
        "app_id": app_id,
        "status": want,
    }


def summary_for_apps(app_ids: list[str]) -> list[dict[str, Any]]:
    ids = [a for a in app_ids if a]
    if not ids:
        ids = _distinct_app_ids()
    out = []
    for aid in ids:
        rows = list_runs(limit=max(1, _count_runs(app_id=aid)), app_id=aid)
        running = [r for r in rows if task_is_live(r)]
        latest = rows[0] if rows else {}
        task = to_task_json(latest, include_cases=False) if latest else {}
        out.append({
            "app_id": aid,
            "running_count": len(running),
            "latest_task_id": task.get("task_id") or "",
            "status": task.get("status") or "",
            "completed": task.get("completed") or 0,
            "total": task.get("total") or 0,
            "started_at": task.get("started_at"),
            "pass_rate": task.get("pass_rate"),
            "last_status": task.get("status") or "",
            "last_task_id": task.get("task_id") or "",
            "last_started_at": task.get("started_at"),
            "last_pass_rate": task.get("pass_rate"),
            "statistics": task.get("statistics"),
            "result_status": task.get("result_status"),
            "total_count": len(rows),
        })
    return out


def task_is_live(doc: dict[str, Any] | None) -> bool:
    return str((doc or {}).get("status") or "") in _TASK_LIVE


def request_receipt(request_id: str) -> dict[str, Any] | None:
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.run_admission import RunAdmission
    from mino_nexus.platform.identity import require_user_id
    with session_scope() as db:
        row = db.query(RunAdmission).filter_by(owner_user_id=require_user_id(), request_id=request_id).one_or_none()
        return {"request_id": row.request_id, "run_id": row.run_id} if row else None


def _run_matches_sn(row: dict[str, Any], sn: str) -> bool:
    want = str(sn or "").strip()
    if not want:
        return False
    sns = [str(x) for x in (row.get("sns") or [])]
    return want == str(row.get("sn") or "") or want in sns


def running_index() -> dict[str, list[str]]:
    """Read all running reservations, including cold rows absent from the live overlay."""
    from sqlalchemy import select

    from mino_nexus.core.database import ensure_db, session_scope
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.resources.device_admission import target_is_reserved

    run = AppRegressionRun
    query = select(run.run_id, run.payload["sn"].as_string(), run.payload["sns"], run.payload["resource_queue"]).where(
        run.status == "running", run.payload["status"].as_string() == "running")
    if owner := current_user_id():
        query = query.where(run.owner_user_id == owner)
    idx: dict[str, list[str]] = {}
    ensure_db()
    with session_scope() as db:
        for rid, head, targets, resource_queue in db.execute(query.order_by(run.started_at.desc(), run.run_id)):
            sns = dict.fromkeys(str(sn).strip() for sn in [head or "", *(targets or [])] if str(sn).strip())
            for sn in sns:
                if target_is_reserved({"resource_queue": resource_queue}, sn):
                    idx.setdefault(sn, []).append(rid)
    return idx


def running_run_ids_for_sn(sn: str, *, limit: int = 400) -> list[str]:
    """Nexus 侧在途任务（不依赖 Scout active_runs 上报）。"""
    want = str(sn or "").strip()
    if not want:
        return []
    return running_index().get(want, [])[: max(0, int(limit or 0)) or 400]


def running_run_ids_for_sns(sns: tuple[str, ...]) -> list[str]:
    if not sns:
        return []
    index = running_index()
    return list(dict.fromkeys(rid for sn in sns for rid in index.get(sn, ())[:400]))


def busy_task_for_sn(sn: str) -> str:
    ids = running_run_ids_for_sn(sn, limit=80)
    return ids[0] if ids else ""


def request_cancel(run_id: str) -> dict[str, Any]:
    doc = get(run_id)
    if not doc:
        return {"ok": False, "code": 404, "reason": "任务不存在"}
    if not task_is_live(doc):
        return {"ok": True, "already": True, "code": 200}
    with locked():
        _CANCEL.add(run_id)
    return {"ok": True, "code": 200}


def cancel_requested(run_id: str) -> bool:
    with locked():
        if run_id in _CANCEL:
            return True
    return bool((get(run_id) or {}).get("cancel_requested"))


def task_cancelled(run_id: str) -> bool:
    """用户取消或任务已非 running：agent / RouterProxy / DisplayGuard 应立刻停调度。"""
    rid = str(run_id or "").strip()
    if not rid:
        return False
    if cancel_requested(rid):
        return True
    doc = get(rid)
    if not doc:
        return False
    return not task_is_live(doc)


def clear_cancel(run_id: str) -> None:
    with locked():
        _CANCEL.discard(run_id)


def cancel_run(run_id: str, *, reason: str = "已取消", release: bool = True) -> dict[str, Any]:
    """Persist cancel intent or close a run with no admitted Scout attempts."""

    with locked():
        return _cancel_run_locked(run_id, reason=reason, release=release)


def _cancel_run_locked(run_id: str, *, reason: str, release: bool) -> dict[str, Any]:
    rows = _fetch_payloads(limit=1, run_id=run_id) if run_id else []
    doc = rows[0] if rows else None
    if not doc:
        return {"ok": False, "code": 404, "reason": "任务不存在"}
    if not task_is_live(doc):
        clear_cancel(run_id)
        return {"ok": True, "already": True, "code": 200, "doc": doc}
    from mino_nexus.resources.scout_record_store import for_task
    records = for_task(run_id)
    if records or not release:
        changed = False
        if not doc.get("cancel_requested"):
            doc["cancel_requested"] = True
            changed = True
        if not doc.get("cancel_reason"):
            doc["cancel_reason"] = reason
            changed = True
        admitted_units, legacy_units = set(), set()
        for row in records:
            unit = (row.get("payload") or {}).get("execution_unit_id")
            if unit:
                admitted_units.add(unit)
            else:
                legacy_units.add((row["case_id"], row["sn"]))
        for case in doc.get("cases") or []:
            already_admitted = (case.get("execution_unit_id") in admitted_units
                                or (case.get("case_id"), case.get("sn")) in legacy_units)
            if case.get("status") == "pending" and not already_admitted:
                case.update(status="cancelled", reason_code="task_cancelled", execution_started="no",
                            summary=doc["cancel_reason"])
                changed = True
        uncancelled_records = any(not row.get("cancel_requested") for row in records)
        if not changed and not uncancelled_records:
            _CANCEL.add(run_id)
            return {"ok": True, "code": 202, "pending": True, "already": True, "doc": copy.deepcopy(doc)}
        out = put(doc, cancel_attempts=True)
        _CANCEL.add(run_id)
        return {"ok": True, "code": 202, "pending": True, "doc": out}
    finished = finish(run_id, status="cancelled", error=reason)
    return {"ok": True, "code": 200, "doc": finished}


def reconcile_stale_running_runs(*, reason: str = "Nexus 重启，任务中断", run_id: str = "") -> list[str]:
    """Keep completed units; recover only units that never started."""
    done: list[str] = []
    seen: set[str] = set()
    from mino_nexus.platform.identity import execution_user
    from contextlib import nullcontext
    from mino_nexus.casework.execution_policy import remaining
    for state in ("running", "queued"):
        offset = 0
        snapshots = []
        while True:
            rows = _fetch_payloads(limit=80, offset=offset, status=state, run_id=run_id)
            if not rows:
                break
            snapshots.extend(rows)
            if run_id:
                break
            offset += len(rows)
        for row in snapshots:
            with execution_user(row["owner_user_id"]) if row.get("owner_user_id") else nullcontext():
                rid = str(row["run_id"])
                from mino_nexus.casework.worker_checkpoint import current
                if current(row):
                    # New coordinators recover inside the owned_job gate, not here.
                    done.append(rid)
                    continue
                if rid in seen:
                    continue
                seen.add(rid)
                if any(case.get("dynamic_account_retry") for case in row.get("cases") or []):
                    from mino_nexus.casework.dynamic_account_requeue import recover_unsubmitted
                    row = recover_unsubmitted(rid) or row
                from mino_nexus.resources.scout_record_store import for_task
                records = {record["session_id"] for record in for_task(rid)}
                if records and "resource_queue" not in row:
                    # The independent Scout worker and its receipt survive this server restart.
                    continue
                resumable = False
                for case in row.get("cases") or []:
                    prior = str(case.get("status") or "pending")
                    if case.get("report_run_id") in records:
                        resumable = True
                        continue
                    queue = row.get("resource_queue")
                    entries = queue.values() if isinstance(queue, dict) else ()
                    if (prior == "pending" and row.get("owner_user_id") and case.get("dynamic_account_retry")
                            and any(entry.get("mode") == "bundle" and entry.get("state") in {"waiting", "expired"}
                                    and case.get("sn") in entry.get("sns", []) for entry in entries)):
                        # The queue worker owns both admission deadlines, including time spent offline.
                        resumable = True
                        continue
                    if prior == "pending" and case.get("dynamic_account_retry") and any(
                            entry.get("state") == "reserved" and (entry.get("bundle_claim") or {}).get("execution_unit_id")
                            == case.get("execution_unit_id") for entry in entries):
                        # A claim that failed the atomic no-dispatch check is not an unstarted queue entry.
                        prior = "running"
                    from mino_nexus.resources.queue_deadline import expired
                    if prior == "pending" and row.get("owner_user_id") and isinstance(queue, dict) and any(
                            case.get("sn") in entry["sns"] and (entry["state"] == "expired"
                                or (entry["state"] == "waiting" and expired(row, entry))) for entry in queue.values()):
                        # Resume the queue worker to project the persisted admission timeout, never replay.
                        resumable = True
                        continue
                    waiting = isinstance(queue, dict) and any(
                        case.get("sn") in entry["sns"] and entry["state"] == "waiting" for entry in queue.values())
                    implicit_wait = waiting and not (row.get("execution_policy") or {}).get("run_wall_budget_sec")
                    if (prior == "pending" and row.get("owner_user_id")
                            and (not case.get("script_path") or waiting)
                            and (implicit_wait or remaining(row) not in {None, 0})):
                        resumable = True
                        continue
                    if prior == "pending" and case.get("script_path"):
                        # Pending status/budget without a queue or original
                        # admission checkpoint is not a durable no-send proof.
                        prior = "running"
                    if prior in {"pending", "queued", "running"}:
                        case.update(status="blocked", reason_code="nexus_restarted",
                                    execution_started="no" if prior == "pending" else "unknown",
                                    summary=reason)
                    if prior in {"queued", "running"}:
                        guards = row.setdefault("write_safety", {})
                        if not any(g.get("sn") == case.get("sn") and g.get("state") in {"pending", "isolated"} for g in guards.values()):
                            guards["restart:" + str(case.get("execution_unit_id") or case.get("report_run_id"))] = {
                                "state": "isolated", "sn": case.get("sn") or row.get("sn"),
                                "reason_code": "restart_stop_and_reset_evidence_required", "stop_confirmed": False}
                row["interruption"] = {"reason_code": "nexus_restarted", "at": _now(),
                                       "automatic_replay": False, "resume_unstarted": resumable}
                row["status"] = "running"
                put(row)
                if not resumable:
                    finish(rid, status="failed", error=reason)
                done.append(rid)
    return done


def patch_case(run_id: str, case_id: str, *, target_sn: str | None = None,
               execution_unit_id: str = "", **fields: Any) -> dict[str, Any]:
    """Select the exact execution unit; never update the first duplicate case."""
    with locked():
        rows = _fetch_payloads(limit=1, run_id=run_id)
        doc = copy.deepcopy(rows[0]) if rows else None
        if not doc:
            raise KeyError(run_id)
        if not task_is_live(doc):
            return doc
        matches = [case for case in doc.get("cases") or []
                   if str(case.get("case_id")) == str(case_id)
                   and (target_sn is None or str(case.get("sn") or "") == target_sn)
                   and (not execution_unit_id or case.get("execution_unit_id") == execution_unit_id)]
        if len(matches) != 1:
            raise ValueError("execution_unit_ambiguous" if matches else "execution_unit_not_found")
        if (fields.get("record_source") == "scout" and matches[0].get("session_id") == fields.get("session_id")
                and int(matches[0].get("summary_version") or 0) > int(fields.get("summary_version") or 0)):
            return doc  # A delayed projection cannot regress a newer durable summary.
        changes = {k: v for k, v in fields.items() if v is not None or k in {"command", "active_command"}}
        if all(k in matches[0] and matches[0][k] == v for k, v in changes.items()):
            _cache_committed_locked(run_id, copy.deepcopy(doc))
            return doc
        matches[0].update(changes)
        return put(doc)


def refresh_scout_case(record: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """Refresh a closed task's exact terminal attempt without reopening its verdict."""
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.platform.identity import require_user_id
    from mino_nexus.resources.scout_record_store import TERMINAL
    allowed = {
        "execution_kind", "debug_state", "workspace_hash", "debug_origin_matched",
        "session_state", "session_age_ms", "command", "active_command",
        "summary", "reason_code", "failure_stage", "elapsed_ms", "execution_started",
        "started_at", "finished_at", "sealed", "last_event_seq", "run_purpose", "revision",
        "assertions", "source_coverage", "source_hash", "contract_hash", "source_text_hash", "case_body_started", "execution_evidence", "resource_isolated", "test_report", "phases",
        "data_outputs", "data_missing", "resource_resolution", "session_id", "attempt_id",
        "scout_admission_wait", "tested_build", "accepted_differences", "attempt_deadline_at",
        "host_instance_id", "image_digest",
        "record_node_id", "record_source", "detail_availability", "status_sync_at", "summary_version", "status",
    }
    if set(fields) - allowed:
        raise ValueError("record_projection_fields_invalid")
    owner = require_user_id()
    with locked():
        with session_scope() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            run = db.get(AppRegressionRun, record["task_id"])
            indexed = db.get(ScoutRecord, record["session_id"])
            if (run is None or indexed is None or run.owner_user_id != owner
                    or indexed.owner_user_id != owner or indexed.task_id != run.run_id
                    or indexed.attempt_id != record["attempt_id"] or indexed.node_id != record["node_id"]):
                raise PermissionError("record_projection_identity_mismatch")
            doc = copy.deepcopy(run.payload)
            if task_is_live(doc) or not doc.get("finished_at"):
                raise ValueError("record_projection_task_not_closed")
            if (indexed.status not in TERMINAL or fields.get("status") != indexed.status
                    or fields.get("summary_version") != indexed.summary_version
                    or fields.get("session_id") != indexed.session_id
                    or fields.get("attempt_id") != indexed.attempt_id
                    or fields.get("record_node_id") != indexed.node_id
                    or fields.get("record_source") != "scout"):
                raise ValueError("record_projection_stale")
            matches = [case for case in doc.get("cases") or []
                       if case.get("case_id") == indexed.case_id and case.get("sn") == indexed.sn
                       and case.get("session_id") == indexed.session_id
                       and case.get("attempt_id") == indexed.attempt_id
                       and case.get("record_source") == "scout"]
            if len(matches) != 1 or matches[0].get("status") != indexed.status:
                raise ValueError("record_terminal_projection_conflict")
            case = matches[0]
            if int(case.get("summary_version") or 0) > indexed.summary_version:
                return doc
            case.update(copy.deepcopy(fields))
            summary = indexed.summary or {}
            if (summary.get("resource_isolated") is True or summary.get("execution_started") == "unknown"
                    or summary.get("state") == "interrupted"):
                doc.setdefault("write_safety", {}).setdefault("scout:" + indexed.attempt_id, {
                    "state": "isolated", "sn": indexed.sn, "attempt_id": indexed.attempt_id,
                    "case_id": str(case.get("case_id") or ""),
                    "execution_unit_id": str(case.get("execution_unit_id") or ""),
                    "reason_code": "write_outcome_unknown", "stop_confirmed": False,
                })
            # No admission, resource release, status recomputation, or finish timestamp change.
            run.payload = copy.deepcopy(doc)
        _cache_committed_locked(record["task_id"], doc)
        from mino_nexus.core.wait_signals import signals
        signals.publish(("run", record["owner_user_id"], record["task_id"]))
        return copy.deepcopy(doc)


def _session_status_for_close(case_status: str) -> str:
    st = str(case_status or "").strip().lower()
    if st == "pass":
        return "pass"
    if st in ("cancelled",):
        return "cancelled"
    if st in ("blocked",):
        return "blocked"
    if st in ("unverifiable",):
        return "unverifiable"
    if st in ("skip", "skipped"):
        return "skip"
    if st in ("fail", "failed"):
        return "fail"
    return st or "unknown"


def _close_open_sessions(doc: dict[str, Any], *, summary: str = "") -> None:
    from mino_nexus.records.eventlog.writer import force_close_session

    rid = str(doc.get("run_id") or "")
    for case in doc.get("cases") or []:
        if not isinstance(case, dict) or case.get("record_source") == "scout":
            continue
        sid = str(case.get("report_run_id") or "").strip()
        if not sid:
            cid = str(case.get("case_id") or "")
            sid = report_run_id(rid, cid) if cid else ""
        if not sid:
            continue
        cst = str(case.get("status") or "")
        force_close_session(
            session_id=sid,
            status=_session_status_for_close(cst),
            summary=str(case.get("summary") or summary or "")[:2000],
            step_count=len(case.get("engine_steps") or []),
        )



def finish(run_id: str, *, status: str = "done", error: str = "", reason_code: str = "",
           retired_workers: list[dict[str, Any]] | None = None, release: bool = True,
           terminal_records_confirmed: bool = False) -> dict[str, Any]:

    with locked():
        out, changed = _finish_locked(run_id, status, error, reason_code, retired_workers,
                                      terminal_records_confirmed)
        if changed and release:
            from mino_nexus.casework.run_resource_release import release_run_resource_holdings

            release_run_resource_holdings(out)
        return out


def _finish_locked(run_id, status, error, reason_code, retired_workers, terminal_records_confirmed):
    rows = _fetch_payloads(limit=1, run_id=run_id) if run_id else []
    doc = rows[0] if rows else None
    if not doc:
        raise KeyError(run_id)
    if not task_is_live(doc):
        clear_cancel(run_id)
        return doc, False
    from mino_nexus.resources.scout_record_store import for_task, release_evidence_confirmed, TERMINAL
    records = for_task(run_id)
    # A retired worker generation can never report again; its attempt row is
    # already marked terminal with sealed=false, so it no longer blocks the run.
    retired_ids = {str(item.get("session_id") or "") for item in (retired_workers or [])}
    pending_records = [row for row in records
                       if row["status"] not in TERMINAL and row["session_id"] not in retired_ids]
    if pending_records:
        return _cancel_run_locked(run_id, reason=error or "等待 Scout 确认停止", release=False)["doc"], False
    if retired_workers:
        doc["retired_workers"] = [dict(item) for item in retired_workers]
    # `terminal_records_confirmed` means every attempt row already carries a sealed
    # terminal summary: the worker has reported and cannot still be running, so a
    # missing Web lane receipt only keeps isolation, not the run itself, open.
    if (doc.get("execution_kind") == "debug" and doc.get("cancel_requested")
            and not retired_ids and not terminal_records_confirmed):
        if not records or any(not release_evidence_confirmed(row) for row in records):
            return _cancel_run_locked(run_id, reason=error or "等待 Scout 确认停止", release=False)["doc"], False
    if doc.get("cancel_requested"):
        status = "cancelled"
        error = doc.get("cancel_reason") or error
    if status == "cancelled":
        for case in doc.get("cases") or []:
            if str(case.get("status") or "") in ("pending", "running"):
                case["status"] = "cancelled"
                case["summary"] = case.get("summary") or error or "任务已取消"
                if reason_code:
                    case["reason_code"] = reason_code
    elif status == "failed":
        # 单条失败不应把队列里未跑条目标成 cancelled；仅收口异常退出时仍挂起的行。
        for case in doc.get("cases") or []:
            if str(case.get("status") or "") in ("pending", "running"):
                case["status"] = "blocked" if case.get("started_at") else "skipped"
                case["execution_started"] = case.get("execution_started") or "no"
                case["summary"] = case.get("summary") or error or "任务异常结束，本条未执行"
                case.setdefault("reason_code", "batch_aborted")
    from mino_nexus.contract.execution_report import outcome
    result = outcome(doc.get("cases") or [], doc)
    doc["status"] = "cancelled" if status == "cancelled" else result if result != "running" else "unverified"
    doc["error"] = error or doc.get("error") or ""
    if reason_code:
        doc["reason_code"] = reason_code
    doc["finished_at"] = _now()
    _close_open_sessions(doc, summary=error or "")
    out = put(doc)
    clear_cancel(run_id)
    return out, True


from mino_nexus.contract.runs import register_runs  # noqa: E402

register_runs(get=get, task_is_live=task_is_live, running_run_ids_for_sn=running_run_ids_for_sn,
              running_run_ids_for_sns=running_run_ids_for_sns)


def begin_report_generation(run_id: str) -> int:
    """Reserve a monotonically increasing report publication generation."""
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.core.database import session_scope
    from sqlalchemy import text
    with locked():
        with session_scope() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            run = db.get(AppRegressionRun, run_id)
            if run is None or run.owner_user_id != require_user_id():
                raise KeyError(run_id)
            payload = copy.deepcopy(run.payload)
            generation = int(payload.get("allure_generation", 0)) + 1
            payload["allure_generation"] = generation
            run.payload = payload
        _cache_committed_locked(run_id, copy.deepcopy(payload))
    return generation


def patch_report_index(run_id: str, index: dict[str, Any], *, generation: int | None = None, work=None) -> dict[str, Any]:
    """Only bounded report references may change after a task's verdict is sealed."""
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.core.database import session_scope
    allowed = {"status", "reason_code", "location", "report_id", "task_id", "kind", "allure_version", "sealed",
               "expected_count", "missing_units", "source_count", "html_sha256", "html_size_bytes", "archive_sha256",
               "archive_size_bytes", "node_id", "anchor_session_id", "unavailable_attempts"}
    if not isinstance(index, dict) or set(index) - allowed or len(json.dumps(index).encode()) > 32768:
        raise ValueError("report_index_invalid")
    from sqlalchemy import text
    if work is not None and (work['task_id'], work['owner_user_id'], work['generation']) != (
            run_id, require_user_id(), generation):
        raise PermissionError("report_owner_mismatch")
    with locked():
        with session_scope() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            run = db.get(AppRegressionRun, run_id)
            if run is None or run.owner_user_id != require_user_id():
                raise KeyError(run_id)
            payload = copy.deepcopy(run.payload)
            previous = payload.get("allure_report") or {}
            superseded = generation is not None and generation != payload.get("allure_generation")
            downgrade = previous.get("sealed") and (not index.get("sealed") or
                len(index.get("missing_units", [])) > len(previous.get("missing_units", [])))
            if not superseded and not downgrade:
                payload["allure_report"] = copy.deepcopy(index)
                run.payload = payload
            if work is not None:
                from mino_nexus.resources.allure_report_work import settle_in_transaction
                settle_in_transaction(db, work, payload.get("allure_report") or index)
        _cache_committed_locked(run_id, copy.deepcopy(payload))
    return payload
