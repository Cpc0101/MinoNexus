"""SQLite 迁移。新表只补不改；已下线的 trace / baseline / 用例评审表会删除。

页面入口层（nav_page_*）和用例页面引用（nav_case_*）各一组新表。
迁移在严格 schema 校验之前执行；迁移失败必须直接拒绝启动，
不能带着半套表继续跑。
"""
from __future__ import annotations

from sqlalchemy import inspect
from sqlalchemy.engine import Engine

SCHEMA_VERSION = 22

NAV_ENTRY_TABLES = (
    "nav_page_entries",
    "nav_page_entry_evidence",
    "nav_page_gaps",
)

NAV_CASE_TABLES = (
    "nav_case_page_refs",
)

CASE_SCRIPT_TABLES = (
    "case_scripts",
    "case_platform_scripts",
    "project_script_repos",
    "project_repo_apps",
)

OAUTH_TABLES = (
    "oauth_clients",
    "oauth_requests",
    "oauth_codes",
    "oauth_tokens",
    "oauth_refresh_rotations",
)

ACCOUNT_DATA_TABLES = ("pool_account_data", "pool_account_data_requests")
WEB_AUTH_TABLES = ("web_auth_snapshots",)
ASSET_TABLES = ("asset_storages", "asset_blobs", "test_assets", "asset_preparations")
DEFECT_TABLES = ("defect_creation_claims",)
RECONCILIATION_TABLES = ("run_reconciliation", "allure_report_work")

QUALITY_TABLES = ('product_features', 'project_requirements', 'requirement_revisions',
    'document_revisions', 'requirement_documents', 'case_revisions', 'case_source_snapshots',
    'knowledge_revisions', 'quality_baselines', 'quality_baseline_cases',
    'quality_context_packs', 'quality_context_reads', 'quality_evaluations', 'workflow_reports', 'workflow_wakes', 'workflow_sheet_writebacks', 'task_sheet_results',
    'quality_standards', 'quality_standard_defaults', 'quality_artifacts', 'native_deliveries')

# Additive tables must include every table introduced after the deployed baseline.
# Existing databases repair them in place before strict schema validation.
ADDITIVE_TABLES = NAV_ENTRY_TABLES + NAV_CASE_TABLES + CASE_SCRIPT_TABLES + OAUTH_TABLES + ("scout_record_index", "project_members", "agent_workflows", "agent_tasks", "agent_task_events") + ACCOUNT_DATA_TABLES + WEB_AUTH_TABLES + ASSET_TABLES + DEFECT_TABLES + QUALITY_TABLES + RECONCILIATION_TABLES

RETIRED_TABLES = (
    "m_case_run_trace",
    "m_case_baseline",
    "case_review_records",
)


def _user_version(conn) -> int:
    return int(conn.exec_driver_sql("PRAGMA user_version").scalar() or 0)


def _backup_before_account_scope(engine: Engine) -> None:
    """追加账号字段前生成 SQLite 一致备份，不覆盖历史备份。"""
    database = engine.url.database
    if not database or database == ":memory:":
        return
    from pathlib import Path
    import sqlite3
    import tempfile

    with engine.connect() as conn:
        if _user_version(conn) >= SCHEMA_VERSION or "pool_accounts" not in inspect(conn).get_table_names():
            return
        if {"app_ids", "envs"} <= {column["name"] for column in inspect(conn).get_columns("pool_accounts")}:
            return
        path = Path(database)
        with tempfile.NamedTemporaryFile(prefix=f"{path.name}.pre-schema-{SCHEMA_VERSION}-", suffix=".backup", dir=path.parent, delete=False) as file:
            backup_path = Path(file.name)
        try:
            destination = sqlite3.connect(backup_path)
            try:
                conn.connection.driver_connection.backup(destination)
            finally:
                destination.close()
        except BaseException:
            backup_path.unlink(missing_ok=True)
            raise


def apply_additive_migrations(engine: Engine, metadata) -> None:
    """把旧库补到当前版本。新表只创建；已下线表直接删除。"""
    _backup_before_account_scope(engine)
    with engine.begin() as conn:
        version = _user_version(conn)
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"database_schema_newer; db_user_version={version}; "
                f"code_user_version={SCHEMA_VERSION}"
            )
        present = set(inspect(conn).get_table_names())
        for name in RETIRED_TABLES:
            if name in present:
                conn.exec_driver_sql(f'DROP TABLE "{name}"')
        if version < SCHEMA_VERSION:
            if "assistant_notification_delivery" in present:
                columns = {column["name"] for column in inspect(conn).get_columns("assistant_notification_delivery")}
                if "plan_hash" not in columns:
                    conn.exec_driver_sql("ALTER TABLE assistant_notification_delivery ADD COLUMN plan_hash VARCHAR NOT NULL DEFAULT ''")
                    # The old pending state did not distinguish an expired claim from an interrupted send.
                    conn.exec_driver_sql("UPDATE assistant_notification_delivery SET state='uncertain', "
                                         "last_error='legacy_delivery_outcome_unknown', lease_until=0, lease_token='' "
                                         "WHERE state='pending' AND coalesce(attempts, 0)>0")
                    if "assistant_subscriptions" in present:
                        conn.exec_driver_sql("UPDATE assistant_subscriptions SET status='uncertain' WHERE status='active' AND EXISTS "
                                             "(SELECT 1 FROM assistant_notification_delivery d WHERE d.subscription_id=assistant_subscriptions.id "
                                             "AND d.owner_user_id=assistant_subscriptions.user_id AND d.target_id=assistant_subscriptions.target_id "
                                             "AND d.state='uncertain')")
            if "pool_accounts" in present:
                columns = {column["name"] for column in inspect(conn).get_columns("pool_accounts")}
                if "app_ids" not in columns:
                    conn.exec_driver_sql("ALTER TABLE pool_accounts ADD COLUMN app_ids JSON NOT NULL DEFAULT '[]'")
                if "envs" not in columns:
                    conn.exec_driver_sql("ALTER TABLE pool_accounts ADD COLUMN envs JSON")
                    conn.exec_driver_sql("UPDATE pool_accounts SET envs = json_array(COALESCE(NULLIF(env, ''), 'test'))")
            for name in ADDITIVE_TABLES:
                if name in present:
                    continue
                table = metadata.tables.get(name)
                if table is None:
                    raise RuntimeError(f"schema_model_not_registered:{name}")
                table.create(bind=conn, checkfirst=True)
            if "case_sources" in inspect(conn).get_table_names():
                columns = {column["name"] for column in inspect(conn).get_columns("case_sources")}
                if "requirement_id" not in columns:
                    conn.exec_driver_sql(
                        "ALTER TABLE case_sources ADD COLUMN requirement_id VARCHAR NOT NULL DEFAULT ''"
                    )
                conn.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_case_sources_requirement_id "
                    "ON case_sources (requirement_id)"
                )
            conn.exec_driver_sql(f"PRAGMA user_version = {SCHEMA_VERSION}")
            version = SCHEMA_VERSION
        # Same-generation databases may lack additive tables; newer generations
        # are rejected above rather than downgraded or stripped of new data.
        for name in ASSET_TABLES + DEFECT_TABLES + QUALITY_TABLES + RECONCILIATION_TABLES + ("oauth_refresh_rotations",):
            metadata.tables[name].create(bind=conn, checkfirst=True)
        missing = [name for name in ADDITIVE_TABLES if name not in inspect(conn).get_table_names()]
        if missing:
            raise RuntimeError("schema_incomplete:" + ",".join(missing))
