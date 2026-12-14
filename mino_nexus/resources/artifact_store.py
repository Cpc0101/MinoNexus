from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryFile
from typing import BinaryIO
from uuid import uuid4

from sqlalchemy import text

from mino_nexus.core.database import ensure_store_schema, session_scope, table_columns
from mino_nexus.core.log import SLog
from mino_nexus.core.paths import data_dir
from mino_nexus.resources import s3_store

MAX_ARTIFACT_SIZE = 64 * 1024 * 1024
ALLOWED_MIME_TYPES = frozenset({
    "image/png", "image/jpeg", "application/zip", "application/json", "text/html", "text/plain",
})
_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_SCHEMA = text("""
CREATE TABLE IF NOT EXISTS fabric_artifacts (
    run_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    name TEXT NOT NULL,
    mime TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, artifact_id)
)
""")
_LOCK = threading.RLock()
_COLUMNS = {
    "storage_backend": "TEXT NOT NULL DEFAULT 'local'",
    "storage_key": "TEXT NOT NULL DEFAULT ''",
    "status": "TEXT NOT NULL DEFAULT 'ready'",
    "expires_at": "TEXT",
    "evicted_at": "TEXT",
}


def _validate_id(value: str) -> str:
    if not _ID.fullmatch(value):
        raise ValueError("Invalid artifact or run ID")
    return value


def resolve_artifact_path(artifact: dict) -> Path:
    run_id = _validate_id(artifact["run_id"])
    artifact_id = _validate_id(artifact["artifact_id"])
    configured = os.environ.get("MINO_ARTIFACT_DIR")
    root = (Path(configured).expanduser() if configured else data_dir() / "artifacts").resolve()
    path = root / run_id / artifact_id
    if path.resolve() != path:
        raise ValueError("Invalid artifact path")
    return path


_READY_DBS: set[str] = set()


def _ensure_schema():
    ensure_store_schema(_READY_DBS, _migrate)


def _migrate(db):
    db.execute(_SCHEMA)
    columns = table_columns(db, "fabric_artifacts")
    for name, definition in _COLUMNS.items():
        if name not in columns:
            db.execute(text(f"ALTER TABLE fabric_artifacts ADD COLUMN {name} {definition}"))
    db.execute(text("""
        CREATE INDEX IF NOT EXISTS idx_fabric_local_ready ON fabric_artifacts(expires_at, size)
        WHERE storage_backend='local' AND status='ready'
    """))
    db.execute(text("""
        CREATE INDEX IF NOT EXISTS idx_fabric_pending ON fabric_artifacts(created_at)
        WHERE status='pending'
    """))
    db.execute(text("""
        CREATE INDEX IF NOT EXISTS idx_fabric_remote_ready ON fabric_artifacts(created_at)
        WHERE storage_backend='s3' AND status='ready'
    """))


def _max_bytes():
    return max(0, int(os.environ.get("MINO_ARTIFACT_MAX_BYTES") or 2 * 1024**3))


def _ttl_days(trace=False):
    name = "MINO_ARTIFACT_TRACE_TTL_DAYS" if trace else "MINO_ARTIFACT_TTL_DAYS"
    return max(0, int(os.environ.get(name) or (3 if trace else 7)))


def _remote_ttl_days(trace=False):
    # Read via s3_store so the values may also live in the mounted cos-artifacts.env.
    value = s3_store.setting("TRACE_TTL_DAYS" if trace else "TTL_DAYS")
    return max(0, int(value or (30 if trace else 90)))


def _remote_prune_interval():
    return max(60, int(s3_store.setting("PRUNE_INTERVAL_SECONDS") or 3600))


def _used(db):
    return db.execute(text("""
        SELECT COALESCE(SUM(size), 0) FROM fabric_artifacts
        WHERE storage_backend='local' AND status='ready'
    """)).scalar_one()


def storage_status() -> dict:
    configured = s3_store.is_configured()
    _ensure_schema()
    with session_scope() as db:
        return dict(backend="s3" if configured else "local",
                    relay_mode="direct" if (configured and s3_store.allow_direct_client_access()) else "server_proxy",
                    local_used_bytes=_used(db), local_max_bytes=_max_bytes(),
                    ttl_days=_ttl_days(), trace_ttl_days=_ttl_days(True),
                    s3_ttl_days=_remote_ttl_days(), s3_trace_ttl_days=_remote_ttl_days(True),
                    s3_configured=configured)


def _remove_stale_pending(db) -> list[str]:
    cutoff = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    stale = db.execute(text("""
        DELETE FROM fabric_artifacts WHERE status='pending' AND created_at <= :cutoff
        RETURNING storage_backend, storage_key
    """), {"cutoff": cutoff})
    return [key for backend, key in stale if backend == "s3" and key]


def _delete_stale_objects(stale_keys: list[str]):
    for key in stale_keys:
        with suppress(RuntimeError, OSError, ValueError):
            s3_store.delete_object(key)


def _prune(db, reserve_bytes: int, stale_keys: list[str]) -> dict:
    limit = _max_bytes()
    if reserve_bytes < 0:
        raise ValueError("Negative storage reservation")
    now = datetime.now(UTC).isoformat()
    stale_keys.extend(_remove_stale_pending(db))
    count = freed = 0

    def evict(row):
        nonlocal count, freed
        path = resolve_artifact_path(row)
        path.unlink(missing_ok=True)
        with suppress(OSError):
            path.parent.rmdir()
        db.execute(text("""
            UPDATE fabric_artifacts SET status='evicted', evicted_at=:now
            WHERE run_id=:run_id AND artifact_id=:artifact_id
        """), {**row, "now": now})
        count += 1
        freed += row["size"]

    expired = db.execute(text("""
        SELECT run_id, artifact_id, size FROM fabric_artifacts
        WHERE storage_backend='local' AND status='ready' AND expires_at <= :now
    """), {"now": now}).mappings().all()
    for row in expired:
        evict(row)
    total = _used(db)
    if total + reserve_bytes > limit:
        candidates = db.execute(text("""
            SELECT run_id, artifact_id, size FROM fabric_artifacts
            WHERE storage_backend='local' AND status='ready'
            ORDER BY CASE WHEN mime='application/zip' THEN 0 ELSE 1 END, created_at, artifact_id
        """)).mappings().all()
        for row in candidates:
            evict(row)
            total -= row["size"]
            if total + reserve_bytes <= limit:
                break
    return dict(evicted_count=count, freed_bytes=freed, remaining_bytes=total, max_bytes=limit)


def prune_local_artifacts(reserve_bytes: int = 0) -> dict:
    _ensure_schema()
    stale_keys = []
    with _LOCK, session_scope(immediate=True) as db:
        result = _prune(db, reserve_bytes, stale_keys)
    _delete_stale_objects(stale_keys)
    return result


_REMOTE_PRUNE_LOCK = threading.Lock()
_REMOTE_PRUNE_STATE = {"last": None}


def _remote_cutoff(now: datetime, trace: bool) -> str:
    days = _remote_ttl_days(trace)
    # 0 = keep forever: "" sorts before every ISO timestamp, so nothing matches.
    return (now - timedelta(days=days)).isoformat() if days else ""


def prune_remote_artifacts(batch: int = 500) -> dict:
    """Delete expired COS objects and mark their rows evicted (bounded batch).

    Rows written before remote TTLs existed have no expires_at; they fall back to
    created_at + the current TTL for their MIME type.
    """
    if not s3_store.is_configured():
        return dict(evicted_count=0, failed_count=0, freed_bytes=0, skipped="s3_not_configured")
    _ensure_schema()
    now = datetime.now(UTC)
    stamp = now.isoformat()
    with session_scope(immediate=True) as db:
        stale_keys = _remove_stale_pending(db)
        rows = db.execute(text("""
            SELECT run_id, artifact_id, size, storage_key FROM fabric_artifacts
            WHERE storage_backend='s3' AND status='ready' AND (
                (expires_at IS NOT NULL AND expires_at <= :now)
                OR (expires_at IS NULL AND mime = 'application/zip' AND created_at <= :trace_cutoff)
                OR (expires_at IS NULL AND mime != 'application/zip' AND created_at <= :cutoff))
            ORDER BY created_at, artifact_id LIMIT :batch
        """), {"now": stamp, "batch": max(1, batch),
               "cutoff": _remote_cutoff(now, False), "trace_cutoff": _remote_cutoff(now, True)}).mappings().all()
    _delete_stale_objects(stale_keys)
    deleted, failed, freed = [], 0, 0
    for row in rows:
        try:
            if row["storage_key"]:
                s3_store.delete_object(row["storage_key"])
        except (RuntimeError, OSError, ValueError):
            failed += 1  # keep row ready; retried next round
            continue
        deleted.append(dict(run_id=row["run_id"], artifact_id=row["artifact_id"], now=stamp))
        freed += row["size"]
    if deleted:
        with session_scope(immediate=True) as db:
            for item in deleted:
                db.execute(text("""
                    UPDATE fabric_artifacts SET status='evicted', evicted_at=:now
                    WHERE run_id=:run_id AND artifact_id=:artifact_id AND status='ready'
                """), item)
    return dict(evicted_count=len(deleted), failed_count=failed, freed_bytes=freed,
                more=len(rows) >= max(1, batch))


def prune_remote_artifacts_if_due() -> dict | None:
    """Throttled entry for the maintenance loop; never blocks a concurrent run."""
    if not _REMOTE_PRUNE_LOCK.acquire(blocking=False):
        return None
    try:
        last = _REMOTE_PRUNE_STATE["last"]
        if last is not None and time.monotonic() - last < _remote_prune_interval():
            return None
        result = prune_remote_artifacts()
        if result.get("evicted_count") or result.get("failed_count"):
            SLog.i("ArtifactStore", f"COS retention: evicted={result['evicted_count']} "
                                    f"failed={result['failed_count']} freed_bytes={result['freed_bytes']}")
        # Drain a backlog quickly (next tick) instead of waiting a full interval.
        _REMOTE_PRUNE_STATE["last"] = None if result.get("more") else time.monotonic()
        return result
    finally:
        _REMOTE_PRUNE_LOCK.release()


def validate_upload(run_id: str, name: str, mime: str, sha256: str, size: int):
    _validate_id(run_id)
    if not re.fullmatch(r"[a-fA-F0-9]{64}", sha256):
        raise ValueError("Invalid SHA-256")
    if mime not in ALLOWED_MIME_TYPES:
        raise ValueError("Unsupported artifact MIME type")
    if not name.strip() or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError("Invalid artifact name")
    if not 0 <= size <= MAX_ARTIFACT_SIZE:
        raise ValueError("Artifact size must be between 0 and 64 MiB")


def _artifact(run_id, case_id, name, mime, sha256, size, *, remote):
    now = datetime.now(UTC)
    artifact_id = uuid4().hex
    key = s3_store.object_key(run_id, artifact_id, name) if remote else ""
    trace = mime == "application/zip"
    days = _remote_ttl_days(trace) if remote else _ttl_days(trace)
    expires = (now + timedelta(days=days)).isoformat() if (days or not remote) else None
    return dict(run_id=run_id, artifact_id=artifact_id, case_id=case_id, name=name, mime=mime,
                sha256=sha256.lower(), size=size, created_at=now.isoformat(), status="ready",
                storage_backend="s3" if remote else "local", storage_key=key,
                expires_at=expires, evicted_at=None)


def _insert(db, artifact):
    db.execute(text("""
        INSERT INTO fabric_artifacts
            (run_id, artifact_id, case_id, name, mime, sha256, size, created_at,
             storage_backend, storage_key, status, expires_at, evicted_at)
        VALUES (:run_id, :artifact_id, :case_id, :name, :mime, :sha256, :size, :created_at,
                :storage_backend, :storage_key, :status, :expires_at, :evicted_at)
    """), artifact)


def _save_local(artifact, stream):
    path = resolve_artifact_path(artifact)
    size = artifact["size"]
    with _LOCK:
        if size > _max_bytes():
            raise ValueError("Artifact exceeds local storage quota")
        created = False
        try:
            while True:
                reservation = prune_local_artifacts(reserve_bytes=size)
                with session_scope(immediate=True) as db:
                    if _used(db) + size > reservation["max_bytes"]:
                        continue
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as output:
                        created = True
                        shutil.copyfileobj(stream, output)
                    _insert(db, artifact)
                    return
        except Exception:
            if created:
                path.unlink(missing_ok=True)
            raise


def save_artifact(run_id: str, case_id: str, name: str, mime: str, sha256: str,
                  file: BinaryIO) -> dict:
    validate_upload(run_id, name, mime, sha256, 0)
    digest = hashlib.sha256()
    size = 0
    with TemporaryFile() as stream:
        while chunk := file.read(64 * 1024):
            size += len(chunk)
            if size > MAX_ARTIFACT_SIZE:
                raise ValueError("Artifact exceeds 64 MiB")
            digest.update(chunk)
            stream.write(chunk)
        if digest.hexdigest() != sha256.lower():
            raise ValueError("SHA-256 mismatch")
        stream.seek(0)
        remote = s3_store.is_configured()
        artifact = _artifact(run_id, case_id, name, mime, sha256, size, remote=remote)
        if not remote:
            _save_local(artifact, stream)
            return artifact
        s3_store.put_object(artifact["storage_key"], stream, size, mime, artifact["sha256"])
    _ensure_schema()
    with session_scope(immediate=True) as db:
        _insert(db, artifact)
    return artifact


def create_presigned_upload(run_id: str, case_id: str, name: str, mime: str,
                            sha256: str, size: int) -> dict:
    validate_upload(run_id, name, mime, sha256, size)
    if not s3_store.is_configured():
        raise ValueError("S3 storage is not configured")
    artifact = _artifact(run_id, case_id, name, mime, sha256, size, remote=True)
    artifact["status"] = "pending"
    upload = s3_store.presign_put(artifact["storage_key"], mime)
    _ensure_schema()
    with session_scope(immediate=True) as db:
        stale_keys = _remove_stale_pending(db)
        _insert(db, artifact)
    _delete_stale_objects(stale_keys)
    return {"artifact": artifact, "upload": upload}


def commit_presigned_upload(run_id: str, artifact_id: str) -> dict:
    artifact = get_artifact(run_id, artifact_id)
    if not artifact:
        raise LookupError("Fabric artifact not found")
    if artifact["status"] == "ready":
        return artifact
    if artifact["status"] != "pending" or artifact["storage_backend"] != "s3":
        raise ValueError("Artifact is not pending")
    obj = s3_store.head_object(artifact["storage_key"])
    if obj is None or obj["content_length"] != artifact["size"]:
        raise ValueError("Uploaded object missing or size mismatch")
    with session_scope() as db:
        updated = db.execute(text("""
            UPDATE fabric_artifacts SET status='ready'
            WHERE run_id=:run_id AND artifact_id=:artifact_id AND status='pending'
        """), artifact)
    if not updated.rowcount:
        current = get_artifact(run_id, artifact_id)
        if not current or current["status"] != "ready":
            raise LookupError("Fabric artifact expired")
        return current
    artifact["status"] = "ready"
    return artifact


def list_artifacts(run_id: str) -> list[dict]:
    _ensure_schema()
    with session_scope() as db:
        rows = db.execute(text("""
            SELECT * FROM fabric_artifacts WHERE run_id = :run_id AND status IN ('ready', 'evicted')
            ORDER BY created_at, artifact_id
        """), {"run_id": _validate_id(run_id)}).mappings()
        return [dict(row) for row in rows]


def get_artifact(run_id: str, artifact_id: str) -> dict | None:
    params = {"run_id": _validate_id(run_id), "artifact_id": _validate_id(artifact_id)}
    _ensure_schema()
    with session_scope() as db:
        row = db.execute(text("""
            SELECT * FROM fabric_artifacts WHERE run_id = :run_id AND artifact_id = :artifact_id
        """), params).mappings().first()
        return dict(row) if row is not None else None


def read_artifact_bytes(run_id: str, artifact_id: str) -> bytes:
    artifact = get_artifact(run_id, artifact_id)
    if not artifact or artifact["status"] != "ready":
        raise FileNotFoundError(artifact_id)
    limit = 4 * 1024 * 1024
    if artifact["size"] > limit:
        raise ValueError("Artifact exceeds 4 MiB")
    stream = (s3_store.open_object(artifact["storage_key"]) if artifact["storage_backend"] == "s3"
              else resolve_artifact_path(artifact).open("rb"))
    with stream:
        data = stream.read(limit + 1)
    if len(data) > limit or hashlib.sha256(data).hexdigest() != artifact["sha256"]:
        raise ValueError("Invalid artifact size or digest")
    return data
