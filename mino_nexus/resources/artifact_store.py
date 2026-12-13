"""Filesystem artifact bytes with SQLite metadata."""
from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO
from uuid import uuid4

from sqlalchemy import text

from mino_nexus.core.database import session_scope
from mino_nexus.core.paths import data_dir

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


def save_artifact(run_id: str, case_id: str, name: str, mime: str, sha256: str,
                  file: BinaryIO) -> dict:
    if not re.fullmatch(r"[a-fA-F0-9]{64}", sha256):
        raise ValueError("Invalid SHA-256")
    if mime not in ALLOWED_MIME_TYPES:
        raise ValueError("Unsupported artifact MIME type")
    if not name.strip() or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError("Invalid artifact name")

    artifact = dict(run_id=run_id, artifact_id=uuid4().hex, case_id=case_id, name=name,
                    mime=mime, sha256=sha256.lower(), created_at=datetime.now(timezone.utc).isoformat())
    path = resolve_artifact_path(artifact)
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    staging = None
    published = False
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            staging = Path(stream.name)
            while chunk := file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_ARTIFACT_SIZE:
                    raise ValueError("Artifact exceeds 64 MiB")
                digest.update(chunk)
                stream.write(chunk)
        if digest.hexdigest() != artifact["sha256"]:
            raise ValueError("SHA-256 mismatch")
        artifact["size"] = size
        with session_scope() as db:
            db.execute(_SCHEMA)
            db.execute(text("""
                INSERT INTO fabric_artifacts
                    (run_id, artifact_id, case_id, name, mime, sha256, size, created_at)
                VALUES (:run_id, :artifact_id, :case_id, :name, :mime, :sha256, :size, :created_at)
            """), artifact)
            staging.replace(path)
            published = True
    except Exception:
        if published:
            path.unlink(missing_ok=True)
        raise
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)
    return artifact


def list_artifacts(run_id: str) -> list[dict]:
    with session_scope() as db:
        db.execute(_SCHEMA)
        rows = db.execute(text("""
            SELECT * FROM fabric_artifacts WHERE run_id = :run_id ORDER BY created_at, artifact_id
        """), {"run_id": _validate_id(run_id)}).mappings()
        return [dict(row) for row in rows]


def get_artifact(run_id: str, artifact_id: str) -> dict | None:
    params = {"run_id": _validate_id(run_id), "artifact_id": _validate_id(artifact_id)}
    with session_scope() as db:
        db.execute(_SCHEMA)
        row = db.execute(text("""
            SELECT * FROM fabric_artifacts WHERE run_id = :run_id AND artifact_id = :artifact_id
        """), params).mappings().first()
        return dict(row) if row is not None else None
