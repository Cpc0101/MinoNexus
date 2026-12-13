"""Durable Fabric run state and per-run upload credentials."""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone

from sqlalchemy import text

from mino_nexus.core.database import ensure_store_schema, session_scope

_REQUEST_FIELDS = (
    "client_request_id", "project_id", "repo_url", "revision", "platform",
    "device_id", "base_url", "bundle_id", "parent_run_id",
)
_JSON_COLUMNS = {"cases_json": "cases", "summary_json": "summary", "result_json": "result"}
_UPDATABLE = frozenset({
    "status", "framework_status", "fabric_lease_id", "fabric_job_id",
    "summary", "result", "error_message", "finished_at",
})
_SCHEMA = text("""
CREATE TABLE IF NOT EXISTS fabric_runs (
    run_id TEXT PRIMARY KEY NOT NULL,
    client_request_id TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    repo_url TEXT NOT NULL,
    revision TEXT NOT NULL,
    platform TEXT NOT NULL,
    device_id TEXT NOT NULL,
    cases_json TEXT NOT NULL,
    timeout_seconds INTEGER NOT NULL DEFAULT 3600,
    base_url TEXT,
    bundle_id TEXT,
    parent_run_id TEXT,
    status TEXT NOT NULL,
    framework_status TEXT,
    fabric_lease_id TEXT,
    fabric_job_id TEXT,
    upload_token_hash TEXT NOT NULL,
    summary_json TEXT,
    result_json TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE (owner_user_id, client_request_id)
)
""")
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
    if "timeout_seconds" not in {row.name for row in db.execute(text("PRAGMA table_info(fabric_runs)"))}:
        db.execute(text("ALTER TABLE fabric_runs ADD COLUMN timeout_seconds INTEGER NOT NULL DEFAULT 3600"))
    db.execute(_INDEX)


def _public(row) -> dict | None:
    if row is None:
        return None
    run = dict(row)
    run.pop("upload_token_hash", None)
    for column, key in _JSON_COLUMNS.items():
        value = run.pop(column)
        run[key] = json.loads(value) if value is not None else None
    return run


def create_run(run_id: str, owner_user_id: str, request_digest: str,
               upload_token_hash: str, payload: dict) -> tuple[dict, bool]:
    values = {field: payload.get(field) for field in _REQUEST_FIELDS}
    values.update(run_id=run_id, owner_user_id=owner_user_id, request_digest=request_digest,
                  upload_token_hash=upload_token_hash, cases_json=json.dumps(payload["cases"]),
                  timeout_seconds=payload.get("timeout_seconds", 3600), timestamp=now())
    _ensure_schema()
    with session_scope() as db:
        result = db.execute(text("""
            INSERT INTO fabric_runs (
                run_id, owner_user_id, client_request_id, request_digest, upload_token_hash,
                project_id, repo_url, revision, platform, device_id, cases_json, timeout_seconds,
                base_url, bundle_id, parent_run_id, status, created_at, updated_at
            ) VALUES (
                :run_id, :owner_user_id, :client_request_id, :request_digest, :upload_token_hash,
                :project_id, :repo_url, :revision, :platform, :device_id, :cases_json, :timeout_seconds,
                :base_url, :bundle_id, :parent_run_id, 'starting', :timestamp, :timestamp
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


def get_run(run_id: str) -> dict | None:
    _ensure_schema()
    with session_scope() as db:
        row = db.execute(text("SELECT * FROM fabric_runs WHERE run_id = :run_id"),
                         {"run_id": run_id}).mappings().first()
        return _public(row)


def list_in_flight_runs() -> list[dict]:
    _ensure_schema()
    with session_scope() as db:
        rows = db.execute(text("""
            SELECT * FROM fabric_runs WHERE status IN ('starting', 'running', 'cancelling')
        """)).mappings()
        return [_public(row) for row in rows]


def list_runs(owner_user_id: str, project_id: str | None = None) -> list[dict]:
    query = "SELECT * FROM fabric_runs WHERE owner_user_id = :owner"
    if project_id is not None:
        query += " AND project_id = :project"
    _ensure_schema()
    with session_scope() as db:
        rows = db.execute(text(query + " ORDER BY created_at DESC, run_id"),
                          {"owner": owner_user_id, "project": project_id}).mappings()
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
