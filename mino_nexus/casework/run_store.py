"""用例运行库。任务中心与 GET /case-runner/run 共用，落 app_regression_runs。"""
from __future__ import annotations

import copy
import json
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Optional

from mino_nexus.casework import run_schedule
from mino_nexus.casework.run_history import (
    count_runs as _count_runs, distinct_app_ids as _distinct_app_ids,
    fetch_payloads as _fetch_payloads, parse_payload as _parse_payload,
    last_case_results,  # noqa: F401
)
from mino_nexus.casework.run_schedule import CASE_TERMINAL as _CASE_TERMINAL  # noqa: F401
from mino_nexus.casework.run_transaction import (
    run_row as _run_row,  # noqa: F401
    slim_doc as _slim_doc,
    upsert_run as _upsert_run,
)
from mino_nexus.casework.run_projection import (
    _CASE_BRIEF_KEYS, _case_brief, _case_display_title, _public_case, _report_url,  # noqa: F401
    app_summary, to_task_json,
)

from mino_nexus.contract.execution_report import refresh_task_statistics as _recompute, task_is_live
from mino_nexus.core.callback_scope import callback_boundary
from mino_nexus.core.case_text import line_text, looks_like_engine_step, spec_lines  # noqa: F401
from mino_nexus.platform.identity import current_user_id, require_user_id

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


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


_KEEP_RUNS = 400
_TRIM_INTERVAL_SEC = 60.0
_TRIM_NEXT_AT = 0.0
_TRIM_BATCH = 100
_TRIM_CURSOR = 0
_TRIM_SWEEP_LOCK = threading.Lock()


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
    from mino_nexus.resources.run_budget import remaining
    from mino_nexus.resources.queue_deadline import expired, wait_seconds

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
            claim = run_schedule.claim_waiting(run_id, group)
            if claim is None:
                return None
            if claim.changed:
                _cache_committed_locked(run_id, claim.doc)
                _notify_resource_changed_locked()
            if claim.timed_out:
                return None
            if claim.acquired:
                return claim.doc
            if not wait:
                return None
            epoch = _RESOURCE_EPOCH
            delay = wait_seconds(claim.doc, claim.entry)
        wait_resource_change_since(epoch, delay)


def notify_resource_change() -> None:
    with _RESOURCE_CHANGED:
        _notify_resource_changed_locked()


def wait_resource_change(timeout=2) -> None:
    with _RESOURCE_CHANGED:
        _RESOURCE_CHANGED.wait(timeout=timeout)


def resume_account_execution_budget(run_id: str) -> None:
    with locked():
        doc = run_schedule.resume_account_execution_budget(run_id)
        if doc is not None:
            _cache_committed_locked(run_id, doc)


def release_finished_resource_group(run_id: str, group: str) -> None:
    with locked():
        doc = run_schedule.release_finished_resource_group(run_id, group)
        if doc is not None:
            _cache_committed_locked(run_id, doc)
            _notify_resource_changed_locked()


def invalidate_cached_run(run_id: str) -> None:
    """Discard a live overlay after direct DB commits or a new reconciliation claim."""
    with locked():
        _LIVE.pop(run_id, None)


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
        out.append(app_summary(aid, rows))
    return out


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
