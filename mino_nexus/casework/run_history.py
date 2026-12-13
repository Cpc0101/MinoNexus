"""只读历史索引与用例最近一次结果。仅访问已持久化记录，不叠加运行中缓存。"""
from __future__ import annotations

import json
import re
from typing import Any

from mino_nexus.platform.identity import current_user_id

_THUMB_RE = re.compile(r'"thumb"\s*:\s*"(?!/static/)(?:[^"\\]|\\.)*"')


def parse_payload(raw: Any) -> dict[str, Any]:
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


def fetch_payloads(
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
        doc = parse_payload(raw)
        if doc.get("run_id"):
            by_id[str(rid)] = doc
    return [by_id[rid] for rid in ids if rid in by_id]


def count_runs(*, app_id: str = "", status: str = "") -> int:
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


def distinct_app_ids() -> list[str]:
    from sqlalchemy import text

    from mino_nexus.core.database import engine, ensure_db

    ensure_db()
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT DISTINCT app_id FROM app_regression_runs WHERE app_id != '' AND (:owner = '' OR owner_user_id = :owner)"), {"owner": current_user_id()}
        ).fetchall()
    return [str(r[0]) for r in rows if r and r[0]]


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
            case = parse_payload(row["case_json"])
            state = result(case)
            latest[row["case_id"]] = {"status": {"passed": "pass", "failed": "fail", "pending": "running"}.get(state, state),
                "reason": str(row["reason"] or ""), "at": row["at"] or "", "task_id": row["task_id"],
                "attempt_id": case.get("attempt_id") or "", "session_id": case.get("session_id") or "", "source_hash": case.get("source_hash") or ""}
        return latest
