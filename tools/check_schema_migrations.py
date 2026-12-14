from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import mino_nexus.models  # noqa: F401  registers metadata
from mino_nexus.core.database import Base, _build_engine
from mino_nexus.core import schema_migrations as migrations
from mino_nexus.core.schema_contract import initialize_current_schema
from sqlalchemy import inspect


def _tables(engine) -> set[str]:
    with engine.connect() as conn:
        return set(inspect(conn).get_table_names())


def _version(engine) -> int:
    with engine.connect() as conn:
        return int(conn.exec_driver_sql("PRAGMA user_version").scalar() or 0)


def main() -> int:
    expected = set(Base.metadata.tables)
    baseline = json.loads((ROOT / "tools/schema_baseline.json").read_text(encoding="utf-8"))
    baseline_tables = set(baseline["tables"])
    added = sorted(expected - baseline_tables)
    unmigrated = [name for name in added if name not in migrations.ADDITIVE_TABLES]
    if unmigrated:
        print(json.dumps({"ok": False, "reason": "added_table_without_additive_migration",
                          "tables": unmigrated}, ensure_ascii=False))
        return 1

    checks: list[str] = []
    with tempfile.TemporaryDirectory(prefix="nexus-schema-check-") as tmp:
        old = os.environ.get("MINO_NEXUS_DEV_DATA_DIR")
        os.environ["MINO_NEXUS_DEV_DATA_DIR"] = tmp
        try:
            engine = _build_engine()

            initialize_current_schema(engine, Base.metadata)
            assert _tables(engine) == expected, "empty database did not get every table"
            assert _version(engine) == migrations.SCHEMA_VERSION, "empty database version"
            checks.append("empty database gets full schema")

            with engine.begin() as conn:
                for name in reversed(added):
                    conn.exec_driver_sql(f'DROP TABLE "{name}"')
                conn.exec_driver_sql(
                    f"PRAGMA user_version = {migrations.SCHEMA_VERSION - 1}")
                conn.exec_driver_sql(
                    "INSERT INTO projects (id, name, created_at, updated_at) "
                    "VALUES ('p-baseline','baseline',0,'0')")
            initialize_current_schema(engine, Base.metadata)
            assert _tables(engine) == expected, "added tables were not recreated"
            with sqlite3.connect(engine.url.database) as conn:
                assert conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 1, "rows lost"
            checks.append("deployed-release database gains new tables and keeps rows")

            with engine.begin() as conn:
                conn.exec_driver_sql('DROP TABLE "defect_creation_claims"')
            initialize_current_schema(engine, Base.metadata)
            assert "defect_creation_claims" in _tables(engine), "same-generation table was not recreated"
            checks.append("same-generation database repairs missing additive tables")

            with sqlite3.connect(engine.url.database) as conn:
                assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "integrity"
            checks.append("integrity check")
        finally:
            if old is None:
                os.environ.pop("MINO_NEXUS_DEV_DATA_DIR", None)
            else:
                os.environ["MINO_NEXUS_DEV_DATA_DIR"] = old

    print(json.dumps({"ok": True, "checks": checks, "schema_version": migrations.SCHEMA_VERSION,
                      "added_since_baseline": added}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
