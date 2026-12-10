#!/usr/bin/env python3
"""Disposable SQLite pool, nested business operations and shutdown checks."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

CHECKS = []


def build(size, overflow=0, timeout=0.2):
    from mino_nexus.core import database
    with (patch.object(database, 'POOL_SIZE', size),
          patch.object(database, 'POOL_MAX_OVERFLOW', overflow),
          patch.object(database, 'POOL_TIMEOUT_SEC', timeout)):
        return database._build_engine()


def check_pool():
    from sqlalchemy.exc import TimeoutError as PoolTimeout
    from sqlalchemy.pool import QueuePool
    from mino_nexus.core import database, sqlite_writer_observation
    from mino_nexus.core.sqlite_failure import is_contention

    trace = []

    class TracedConnection(sqlite3.Connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            statements = []
            trace.append(statements)
            self.set_trace_callback(statements.append)

    # A new independent database starts in the default rollback journal mode.
    with tempfile.TemporaryDirectory(prefix='nexus-pool-pragmas-') as folder:
        with (patch.object(database, 'data_dir', return_value=Path(folder)),
              patch.object(sqlite_writer_observation, 'configured_factory', return_value=TracedConnection)):
            engine = build(2, 1)
        try:
            assert isinstance(engine.pool, QueuePool) and engine.pool.size() == 2
            with engine.begin() as db:
                db.exec_driver_sql('CREATE TABLE fixture (id INTEGER PRIMARY KEY)')
            with ThreadPoolExecutor(max_workers=4) as workers:
                with ExitStack() as stack:
                    held = [stack.enter_context(engine.connect()) for _ in range(3)]
                    assert engine.pool.checkedout() == 3 and len(trace) == 3
                    for db in held:
                        assert db.exec_driver_sql('PRAGMA journal_mode').scalar_one() == 'wal'
                        assert db.exec_driver_sql('PRAGMA synchronous').scalar_one() == 1
                        assert db.exec_driver_sql('PRAGMA busy_timeout').scalar_one() == 30000

                    def exhaust():
                        start = time.monotonic()
                        try:
                            with engine.connect():
                                raise AssertionError('Pool exceeded its three-connection capacity')
                        except PoolTimeout as exc:
                            assert is_contention(exc)
                            return time.monotonic() - start

                    assert 0.18 <= workers.submit(exhaust).result(3) < 2.0
                    assert engine.pool.checkedout() == 3 and len(trace) == 3
                    held[0].exec_driver_sql('INSERT INTO fixture VALUES (1)')
                    held[0].close()  # Reset on return rolls back its abandoned transaction.

                    def reuse():
                        with engine.begin() as db:
                            assert db.exec_driver_sql('SELECT COUNT(*) FROM fixture').scalar_one() == 0
                            db.exec_driver_sql('INSERT INTO fixture VALUES (2)')

                    workers.submit(reuse).result(3)
                    assert len(trace) == 3 and engine.pool.checkedout() == 2

            assert engine.pool.checkedout() == 0
            for _ in range(10):
                with engine.connect() as db:
                    assert db.exec_driver_sql('SELECT id FROM fixture').scalar_one() == 2
            assert len(trace) == 3
            assert sum(log.count('PRAGMA journal_mode=WAL') for log in trace) == 1
            assert all(log.count('PRAGMA busy_timeout=30000') == log.count('PRAGMA synchronous=NORMAL') == 1
                       for log in trace)
        finally:
            engine.dispose()
    CHECKS.extend(('connection_budget_and_explicit_pool_timeout', 'physical_pragmas_once_and_rollback_on_reuse'))


def check_nested_paths():
    from sqlalchemy.orm import sessionmaker
    from mino_nexus.assistant import agent_tasks, assistant_reports, requirement_board
    from mino_nexus.casework import case_sources, case_store, run_store
    from mino_nexus.core import database, ids
    from mino_nexus.core.schema_contract import initialize_current_schema
    from mino_nexus.models.auth import User
    from mino_nexus.models.case import ProjectCase
    from mino_nexus.models.project import App, Project
    from mino_nexus.platform.identity import execution_user

    engine = build(1)
    initialize_current_schema(engine, database.Base.metadata)
    owner, project, app = 'pool-owner', 'pool-project', 'pool-app'
    factory = sessionmaker(bind=engine, expire_on_commit=True, autoflush=False)
    try:
        with (patch.object(database, 'engine', engine), patch.object(database, 'SessionLocal', factory),
              patch.object(database, '_ready', True)):
            with database.session_scope() as db:
                db.add_all([User(user_id=owner, username=owner), Project(id=project, name='pool fixture', created_by=owner),
                            App(id=app, project_id=project, name='pool fixture', platforms='web',
                                env={'automation': {'qa_process': {'requirements': [{'id':'imported', 'title':'Fixture'}]}}}),
                            ProjectCase(project_id=project, case_id='reserved-id', name='already stored')])

            assistant_reports.configure(owner, 'https://fixture.invalid')
            board = agent_tasks.create(owner, 'pool-task', 'Pool fixture', '')
            assert board['board_url'] == 'https://fixture.invalid/testing/agents?agentTask=pool-task'
            assert agent_tasks.get(owner, 'pool-task')['board_url'] == board['board_url']
            assert agent_tasks.listing(owner, detail='summary')['items'][0]['task_id'] == 'pool-task'
            assert agent_tasks.mutate(owner, 'pool-task', 'heartbeat', {})['revision'] == board['revision']
            CHECKS.append('agent_board_and_live_projection_use_one_connection')

            agent_tasks.create(owner, 'pool-requirement', 'Bound requirement', project)
            bound = requirement_board.bind(owner, 'pool-requirement', 'imported', app, 'web', 'fixture-env')
            assert bound['target']['requirement_id'] == 'imported'
            with (database.session_scope() as db,
                  patch.dict(os.environ, {'MINO_WORKBENCH_PUBLIC_URL': 'https://fixture.invalid'})):
                task = run_store.to_task_json({'run_id': 'run', 'app_id': app}, db=db)
                assert task['app_name'] == 'pool fixture' and f'/projects/{project}/apps/{app}/tasks/run' in task['report_url']
            CHECKS.append('requirement_materialization_and_task_readback_reuse_session')

            # ID collision checks also see the uncommitted case inserted earlier in this import.
            candidates = iter(('reserved-id', 'source-a', 'source-a', 'source-b'))
            real_prefixed = ids.prefixed

            def next_id(prefix, *args, **kwargs):
                return next(candidates) if prefix == 'case' else real_prefixed(prefix, *args, **kwargs)

            with execution_user(owner):
                source = case_sources.save(project, SimpleNamespace(kind='upload', configuration={'app_id': app,
                    'columns': {'external_case_no': 0, 'steps_raw': 1, 'expected_raw': 2}}))
                with patch.object(ids, 'prefixed', side_effect=next_id):
                    receipt = case_sources.refresh(project, source['source_id'], expected_generation=1,
                        table=[['ID', 'Steps', 'Expected'], ['A', 'Open', 'Shown'], ['B', 'Close', 'Hidden']])
                assert receipt['complete'] and receipt['changed_case_ids'] == ['source-a', 'source-b'], receipt
                assert case_store.get_case(project, 'source-a')['expected_raw'] == 'Shown'
            CHECKS.append('source_import_reuses_transaction_and_sees_uncommitted_case_ids')

            # More incoming workers than connections; each business operation needs only one lease.
            pending = threading.Barrier(6)

            def update(number):
                pending.wait(3)
                task = f'pool-parallel-{number}'
                agent_tasks.create(owner, task, 'Parallel projection', '')
                return agent_tasks.get(owner, task)['task_id']

            with ThreadPoolExecutor(max_workers=6) as workers:
                results = list(workers.map(update, range(6)))
            assert len(set(results)) == 6 and engine.pool.checkedout() == 0
            CHECKS.append('concurrent_business_scopes_complete_with_one_physical_connection')
    finally:
        engine.dispose()


def check_busy_override():
    from sqlalchemy.orm import sessionmaker
    from mino_nexus.core import database

    engine = build(1)
    factory = sessionmaker(bind=engine)
    try:
        def read_timeout():
            with engine.connect() as db:
                return db.exec_driver_sql("PRAGMA busy_timeout").scalar_one()

        with engine.connect() as db:
            database.override_sqlite_busy_timeout(db, 900)
            database.override_sqlite_busy_timeout(db, 0)
            assert db.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 0
        assert read_timeout() == 30000

        with factory() as db:
            database.override_sqlite_busy_timeout(db.connection(), 200)
            db.commit()
        assert read_timeout() == 30000

        with factory() as db:
            database.override_sqlite_busy_timeout(db.connection(), 200)
            db.rollback()
        assert read_timeout() == 30000
    finally:
        engine.dispose()
    CHECKS.append('lease_local_busy_timeout_restored_on_close_commit_and_rollback')


def fork_read(engine, value):
    with engine.connect() as db:
        value.send((os.getpid(), db.info['pid'], db.exec_driver_sql('SELECT COUNT(*) FROM shutdown_fixture').scalar_one()))
    value.close()
    engine.dispose()


def check_fork_and_shutdown():
    from mino_nexus.core import database

    engine = build(2)
    try:
        with engine.begin() as db:
            db.exec_driver_sql('CREATE TABLE shutdown_fixture (id INTEGER PRIMARY KEY)')
            db.exec_driver_sql('INSERT INTO shutdown_fixture VALUES (1)')

        if 'fork' in multiprocessing.get_all_start_methods():
            context = multiprocessing.get_context('fork')
            receive, send = context.Pipe(duplex=False)
            child = context.Process(target=fork_read, args=(engine, send))
            child.start()
            send.close()
            try:
                assert receive.poll(5)
                pid, actual, value = receive.recv()
                assert pid == actual != os.getpid() and value == 1
            finally:
                receive.close()
                child.join(5)
                if child.is_alive():
                    child.terminate()
                    child.join(3)
            assert child.exitcode == 0
            with engine.connect() as db:
                assert db.info['pid'] == os.getpid()
            CHECKS.append('child_replaces_inherited_pool_parent_stays_live')

        with patch.object(database, 'engine', engine):
            old_pool = engine.pool
            with engine.connect() as reader:
                reader.exec_driver_sql('BEGIN')
                assert reader.exec_driver_sql('SELECT COUNT(*) FROM shutdown_fixture').scalar_one() == 1
                with engine.begin() as writer:
                    writer.exec_driver_sql('INSERT INTO shutdown_fixture VALUES (2)')
                start = time.monotonic()
                assert not database.close_database()
                assert time.monotonic() - start < 2.5
                assert old_pool.checkedin() == 0
                assert reader.exec_driver_sql('SELECT COUNT(*) FROM shutdown_fixture').scalar_one() == 1
            assert database.close_database()
            wal = Path(str(database.DB_PATH) + '-wal')
            assert not wal.exists() or wal.stat().st_size == 0
            with engine.connect() as db:
                assert db.exec_driver_sql('PRAGMA integrity_check').scalar_one() == 'ok'
                assert db.exec_driver_sql('SELECT COUNT(*) FROM shutdown_fixture').scalar_one() == 2
        CHECKS.extend(('busy_checkpoint_does_not_interrupt_checked_out_reader', 'dispose_checkpoint_and_recovery'))
    finally:
        engine.dispose()


def check_shutdown_deadline():
    from mino_nexus.core import database

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def slow_close():
        assert threading.current_thread().daemon
        entered.set()
        release.wait(4)
        finished.set()
        return False

    try:
        with (patch.object(database, 'DATABASE_CLOSE_TIMEOUT_SEC', 0.1),
              patch.object(database, 'close_database', side_effect=slow_close)):
            start = time.monotonic()
            try:
                asyncio.run(database.close_database_on_shutdown())
            except TimeoutError:
                assert entered.is_set() and not finished.is_set() and time.monotonic() - start < 2
            else:
                raise AssertionError('Shutdown waited for the blocked SQLite close')
    finally:
        release.set()
    assert finished.wait(3)
    CHECKS.append('shutdown_deadline_does_not_join_blocked_dbapi_close')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='nexus-sqlite-pool-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        from mino_nexus import models  # noqa: F401 - register full fixture schema
        check_pool()
        check_nested_paths()
        check_busy_override()
        check_fork_and_shutdown()
        check_shutdown_deadline()
    print(json.dumps({'ok': True, 'checks': CHECKS}))
