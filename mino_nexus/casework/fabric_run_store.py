from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone

from sqlalchemy import inspect as sa_inspect, text

from mino_nexus.core.database import ensure_store_schema, session_scope, table_columns

_REQUEST_FIELDS = (
    "client_request_id", "project_id", "app_id", "env_name", "repo_url", "revision",
    "platform", "device_id", "base_url", "bundle_id", "app_path", "desktop_driver",
    "account_id", "parent_run_id", "requirement_uid", "stage_tag",
)
_JSON_COLUMNS = {"cases_json": "cases", "summary_json": "summary", "result_json": "result",
                 "workflow_json": "workflow_binding"}
_UPDATABLE = frozenset({
    "status", "framework_status", "fabric_lease_id", "fabric_job_id",
    "upload_token_hash", "summary", "result", "error_message", "finished_at",
})
_SCHEMA = text("""
CREATE TABLE IF NOT EXISTS fabric_runs (
    run_id TEXT PRIMARY KEY NOT NULL,
    client_request_id TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    app_id TEXT,
    env_name TEXT,
    repo_url TEXT NOT NULL,
    revision TEXT NOT NULL,
    platform TEXT NOT NULL,
    device_id TEXT NOT NULL,
    cases_json TEXT NOT NULL,
    timeout_seconds INTEGER NOT NULL DEFAULT 3600,
    base_url TEXT,
    bundle_id TEXT,
    app_path TEXT,
    desktop_driver TEXT,
    account_id TEXT,
    parent_run_id TEXT,
    requirement_uid TEXT,
    stage_tag TEXT,
    notify_lark INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    framework_status TEXT,
    fabric_lease_id TEXT,
    fabric_job_id TEXT,
    upload_token_hash TEXT NOT NULL,
    summary_json TEXT,
    result_json TEXT,
    error_message TEXT,
    workflow_json TEXT,
    secrets_fetched_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE (owner_user_id, client_request_id)
)
""")
_MIGRATIONS = (
    ("timeout_seconds", "ALTER TABLE fabric_runs ADD COLUMN timeout_seconds INTEGER NOT NULL DEFAULT 3600"),
    ("app_id", "ALTER TABLE fabric_runs ADD COLUMN app_id TEXT"),
    ("env_name", "ALTER TABLE fabric_runs ADD COLUMN env_name TEXT"),
    ("account_id", "ALTER TABLE fabric_runs ADD COLUMN account_id TEXT"),
    ("notify_lark", "ALTER TABLE fabric_runs ADD COLUMN notify_lark INTEGER NOT NULL DEFAULT 1"),
    ("app_path", "ALTER TABLE fabric_runs ADD COLUMN app_path TEXT"),
    ("desktop_driver", "ALTER TABLE fabric_runs ADD COLUMN desktop_driver TEXT"),
    ("workflow_json", "ALTER TABLE fabric_runs ADD COLUMN workflow_json TEXT"),
    ("secrets_fetched_at", "ALTER TABLE fabric_runs ADD COLUMN secrets_fetched_at TEXT"),
    ("requirement_uid", "ALTER TABLE fabric_runs ADD COLUMN requirement_uid TEXT"),
    ("stage_tag", "ALTER TABLE fabric_runs ADD COLUMN stage_tag TEXT"),
)
_INDEX = text("""
CREATE INDEX IF NOT EXISTS idx_fabric_runs_owner_created ON fabric_runs (owner_user_id, created_at)
""")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


_READY_DBS: set[str] = set()


def _ensure_schema():
    ensure_store_schema(_READY_DBS, _migrate)


def _migrate(db):
    db.execute(_SCHEMA)
    existing = table_columns(db, "fabric_runs")
    for column, ddl in _MIGRATIONS:
        if column not in existing:
            db.execute(text(ddl))
    db.execute(_INDEX)


def _public(row) -> dict | None:
    if row is None:
        return None
    run = dict(row)
    run.pop("upload_token_hash", None)
    run["notify_lark"] = bool(run.get("notify_lark", 1))
    for column, key in _JSON_COLUMNS.items():
        value = run.pop(column, None)
        run[key] = json.loads(value) if value is not None else None
    return run


def create_run(run_id: str, owner_user_id: str, request_digest: str,
               upload_token_hash: str, payload: dict) -> tuple[dict, bool]:
    values = {field: payload.get(field) for field in _REQUEST_FIELDS}
    values.update(run_id=run_id, owner_user_id=owner_user_id, request_digest=request_digest,
                  upload_token_hash=upload_token_hash, cases_json=json.dumps(payload["cases"]),
                  timeout_seconds=payload.get("timeout_seconds", 3600),
                  notify_lark=1 if payload.get("notify_lark", True) else 0,
                  workflow_json=json.dumps(payload["workflow_binding"]) if payload.get("workflow_binding") else None,
                  timestamp=now())
    _ensure_schema()
    with session_scope() as db:
        result = db.execute(text("""
            INSERT INTO fabric_runs (
                run_id, owner_user_id, client_request_id, request_digest, upload_token_hash,
                project_id, app_id, env_name, repo_url, revision, platform, device_id,
                cases_json, timeout_seconds, base_url, bundle_id, app_path, desktop_driver,
                account_id, parent_run_id, requirement_uid, stage_tag, notify_lark, workflow_json, status, created_at, updated_at
            ) VALUES (
                :run_id, :owner_user_id, :client_request_id, :request_digest, :upload_token_hash,
                :project_id, :app_id, :env_name, :repo_url, :revision, :platform, :device_id,
                :cases_json, :timeout_seconds, :base_url, :bundle_id, :app_path, :desktop_driver,
                :account_id, :parent_run_id, :requirement_uid, :stage_tag, :notify_lark, :workflow_json, 'starting', :timestamp, :timestamp
            ) ON CONFLICT (owner_user_id, client_request_id) DO NOTHING
        """), values)
        row = _by_request(db, owner_user_id, payload["client_request_id"])
        return _public(row), result.rowcount == 1


def _by_request(db, owner_user_id, client_request_id):
    return db.execute(text("""
        SELECT * FROM fabric_runs WHERE owner_user_id = :owner AND client_request_id = :request
    """), {"owner": owner_user_id, "request": client_request_id}).mappings().first()


def get_run_by_client_request_id(owner_user_id: str, client_request_id: str) -> dict | None:
    _ensure_schema()
    with session_scope() as db:
        return _public(_by_request(db, owner_user_id, client_request_id))


def get_run(run_id: str, *, db=None) -> dict | None:
    if db is not None:
        if not sa_inspect(db.connection()).has_table("fabric_runs"):
            return None
        row = db.execute(text("SELECT * FROM fabric_runs WHERE run_id = :run_id"),
                         {"run_id": run_id}).mappings().first()
        return _public(row)
    _ensure_schema()
    with session_scope() as own_db:
        row = own_db.execute(text("SELECT * FROM fabric_runs WHERE run_id = :run_id"),
                             {"run_id": run_id}).mappings().first()
        return _public(row)


def list_in_flight_runs() -> list[dict]:
    _ensure_schema()
    with session_scope() as db:
        rows = db.execute(text("""
            SELECT * FROM fabric_runs
            WHERE status IN ('starting', 'queued', 'running', 'cancelling')
            ORDER BY created_at ASC, run_id ASC
        """)).mappings()
        return [_public(row) for row in rows]


def list_queued_runs() -> list[dict]:
    _ensure_schema()
    with session_scope() as db:
        rows = db.execute(text("""
            SELECT * FROM fabric_runs
            WHERE status = 'queued'
            ORDER BY created_at ASC, run_id ASC
        """)).mappings()
        return [_public(row) for row in rows]


def list_runs(owner_user_id: str, project_id: str | None = None, limit: int | None = None) -> list[dict]:
    query = "SELECT * FROM fabric_runs WHERE owner_user_id = :owner"
    params: dict = {"owner": owner_user_id}
    if project_id is not None:
        query += " AND project_id = :project"
        params["project"] = project_id
    query += " ORDER BY created_at DESC, run_id"
    if limit is not None:
        bounded = max(1, min(int(limit), 200))
        query += " LIMIT :limit"
        params["limit"] = bounded
    _ensure_schema()
    with session_scope() as db:
        rows = db.execute(text(query), params).mappings()
        return [_public(row) for row in rows]


def update_run(run_id: str, *, expected_status: str, **changes) -> dict | None:
    if not changes or changes.keys() - _UPDATABLE:
        raise ValueError("Invalid Fabric run update")
    values = dict(changes, updated_at=now())
    for column, key in _JSON_COLUMNS.items():
        if key in values:
            value = values.pop(key)
            values[column] = json.dumps(value) if value is not None else None
    assignments = ", ".join(f"{column} = :{column}" for column in values)
    _ensure_schema()
    with session_scope() as db:
        row = db.execute(text(f"""
            UPDATE fabric_runs SET {assignments}
            WHERE run_id = :run_id AND status = :expected_status
            RETURNING *
        """), dict(values, run_id=run_id, expected_status=expected_status)).mappings().first()
        return _public(row)


def verify_upload_token(run_id: str, token: str) -> bool:
    if not token:
        return False
    _ensure_schema()
    with session_scope() as db:
        stored = db.execute(text("""
            SELECT upload_token_hash FROM fabric_runs WHERE run_id = :run_id
            AND status IN ('starting', 'running', 'cancelling')
        """), {"run_id": run_id}).scalar_one_or_none()
    return stored is not None and hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), stored)


def verify_callback_token(run_id: str, token: str) -> bool:
    if not token:
        return False
    _ensure_schema()
    with session_scope() as db:
        stored = db.execute(text("""
            SELECT upload_token_hash FROM fabric_runs WHERE run_id = :run_id
        """), {"run_id": run_id}).scalar_one_or_none()
    return stored is not None and hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), stored)


def consume_secrets(run_id: str, token: str) -> dict | None:
    """Atomically mark the run's secrets as delivered; returns the run only on the first valid fetch."""
    if not verify_upload_token(run_id, token):
        raise PermissionError("Invalid Fabric upload token")
    _ensure_schema()
    with session_scope() as db:
        row = db.execute(text("""
            UPDATE fabric_runs SET secrets_fetched_at = :at, updated_at = :at
            WHERE run_id = :run_id AND secrets_fetched_at IS NULL
            AND status IN ('starting', 'running')
            RETURNING *
        """), {"run_id": run_id, "at": now()}).mappings().first()
        return _public(row)


_CASE_PASS_STATES = frozenset({"pass", "passed", "success", "succeeded"})
_CASE_FAIL_STATES = frozenset({"fail", "failed", "failure", "error", "timed_out", "timeout"})


def _extract_case_outcomes(run: dict) -> dict[str, dict[str, str]]:
    run_status = str(run.get("status") or "").strip().lower()
    framework = str(run.get("framework_status") or "").strip().lower()
    result = run.get("result")
    raw_cases = result.get("cases") if isinstance(result, dict) else None
    outcomes: dict[str, dict[str, str]] = {}

    def _record(cid: str, raw_state: str, error: str = "") -> None:
        key = cid.strip()
        state = raw_state.strip().lower().replace("-", "_")
        if not key:
            return
        if state in _CASE_PASS_STATES and framework in {"passed", "completed", "failed"}:
            outcomes[key] = {"status": "passed", "error": ""}
        elif state in _CASE_FAIL_STATES:
            outcomes[key] = {"status": "failed", "error": error.strip()[:400]}

    if isinstance(raw_cases, list):
        has_dicts = any(isinstance(item, dict) for item in raw_cases)
        if has_dicts:
            for item in raw_cases:
                if not isinstance(item, dict):
                    continue
                cid = str(item.get("case_id") or item.get("id") or "")
                raw_state = str(item.get("status") or item.get("outcome") or "")
                err = str(item.get("error") or item.get("message") or item.get("fail_reason") or "")
                _record(cid, raw_state, err)
        elif run_status == "passed" and framework in {"passed", "completed"}:
            for item in raw_cases:
                if isinstance(item, str) and item.strip():
                    outcomes[item.strip()] = {"status": "passed", "error": ""}
    elif isinstance(raw_cases, dict):
        for cid, value in raw_cases.items():
            if not isinstance(cid, str):
                continue
            if isinstance(value, dict):
                raw_state = str(value.get("status") or value.get("outcome") or "")
                err = str(value.get("error") or value.get("message") or value.get("fail_reason") or "")
                _record(cid, raw_state, err)
            elif isinstance(value, str):
                _record(cid, value)
    return outcomes


def record_case_results(project_id: str, run: dict) -> int:
    pid = str(project_id or "").strip()
    if not pid or not isinstance(run, dict):
        return 0
    outcomes = _extract_case_outcomes(run)
    if not outcomes:
        return 0
    from mino_nexus.models.case import ProjectCase

    finished_at = str(run.get("finished_at") or now())
    updated = 0
    with session_scope() as db:
        rows = (
            db.query(ProjectCase)
            .filter(ProjectCase.project_id == pid, ProjectCase.case_id.in_(list(outcomes)))
            .all()
        )
        for row in rows:
            outcome = outcomes.get(row.case_id)
            if not outcome:
                continue
            extra = dict(row.extra or {}) if isinstance(row.extra, dict) else {}
            extra["last_fabric_run"] = {
                "run_id": str(run.get("run_id") or ""),
                "status": outcome["status"],
                "run_status": str(run.get("status") or ""),
                "platform": str(run.get("platform") or ""),
                "device_id": str(run.get("device_id") or ""),
                "revision": str(run.get("revision") or ""),
                "finished_at": finished_at,
                "error": outcome["error"],
            }
            row.extra = extra
            updated += 1
    return updated


def last_case_results(app_id: str, case_ids: list[str]) -> dict[str, dict]:
    aid = str(app_id or "").strip()
    ids = [str(cid or "").strip() for cid in (case_ids or []) if str(cid or "").strip()]
    if not aid or not ids:
        return {}
    from mino_nexus.models.case import ProjectCase
    from mino_nexus.resources import project_store as ps

    app = ps.find_app(aid)
    pid = str((app or {}).get("project_id") or "").strip()
    if not pid:
        return {}
    out: dict[str, dict] = {}
    with session_scope() as db:
        rows = (
            db.query(ProjectCase)
            .filter(ProjectCase.project_id == pid, ProjectCase.case_id.in_(ids))
            .all()
        )
        for row in rows:
            extra = row.extra if isinstance(row.extra, dict) else {}
            last = extra.get("last_fabric_run")
            if isinstance(last, dict) and last.get("status"):
                out[row.case_id] = {
                    "status": str(last.get("status") or ""),
                    "reason": str(last.get("error") or ""),
                    "at": str(last.get("finished_at") or ""),
                    "run_id": str(last.get("run_id") or ""),
                }
    return out
