#!/usr/bin/env python3
"""Controlled writer exclusion at the background entry; disposable SQLite only."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='case-worker-lock-') as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        from mino_nexus.core import sqlite_writer_observation as observation
        rows = []
        observer = observation.Observation(60, sink=rows.append)
        with patch.object(observation, 'configured_factory', return_value=observation.connection_factory(observer)):
            import mino_nexus.startup
            from mino_nexus.core import database
            database.rebind_sqlite_to_data_dir()
        from sqlalchemy import event
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.casework import run_store
        from mino_nexus.loop import case_exec
        from mino_nexus.platform.identity import execution_user
        # Set the fixture timeout on each physical connection before warming the pool.
        event.listen(database.engine, 'connect', lambda c, _: c.execute('PRAGMA busy_timeout=150'))
        database.ensure_db()
        assert database.DB_PATH.parent.resolve() == Path(root).resolve()
        attempts = []
        event.listen(database.engine, 'before_cursor_execute',
                     lambda c, cur, sql, p, ctx, many: attempts.append(sql) if sql == 'BEGIN IMMEDIATE' else None)
        results = {}
        for label in ('short', 'persistent', 'continuous'):
            rid = 'fixture-' + label
            doc = dict(run_id=rid, owner_user_id='fixture-owner', status='queued', cases=[dict(case_id='fixture-case', execution_unit_id='fixture-unit', sn='', status='pending')], total=1,
                       resource_queue={'fixture-group': dict(state='waiting', sns=[''], queued_at=1,
                                                            deadline_at=1)}, sn='', sns=[])
            # An expired queue exercises the real admission transaction and its
            # commit, but cannot reserve or contact any device/Scout.
            with database.session_scope() as db:
                db.add(AppRegressionRun(run_id=rid, owner_user_id='fixture-owner', status='queued', payload=doc))
            run_store._LIVE.clear()
            observer.drain()
            holder = sqlite3.connect(str(database.DB_PATH), timeout=0, check_same_thread=False)
            holder.execute('BEGIN IMMEDIATE')
            holder.execute("INSERT INTO device_reservations VALUES ('fixture-holder', 'fixture-holder')")
            failed = []
            release = threading.Event()
            first_begin = threading.Event()
            def begin_requested(c, cur, sql, p, ctx, many):
                if sql == 'BEGIN IMMEDIATE' and not first_begin.is_set():
                    first_begin.set()
                    if label == 'short':
                        threading.Timer(.06, release.set).start()
            event.listen(database.engine, 'before_cursor_execute', begin_requested)
            def unlock():
                assert release.wait(3)
                holder.rollback()
                holder.close()
            unlocker = threading.Thread(target=unlock)
            unlocker.start()
            original = case_exec._worker_failure
            def failure(exc):
                failed.append(original(exc))
                if label != 'continuous':
                    release.set()
                    unlocker.join(3)
                return failed[-1]
            before = len(attempts)
            started = time.monotonic()
            with patch.object(case_exec, '_worker_failure', side_effect=failure), \
                 patch.object(case_exec, 'persist_run_finish'), patch.object(case_exec, 'emit_testing_task'), \
                 patch.object(run_store, 'wait_for_resource_group', wraps=run_store.wait_for_resource_group) as admission:
                case_exec._run_in_background(run_id=rid, package='', playbook={}, provider_id='')
            event.remove(database.engine, 'before_cursor_execute', begin_requested)
            assert first_begin.is_set() and admission.call_count == 1
            release.set()
            unlocker.join(3)
            elapsed = time.monotonic() - started
            with execution_user('fixture-owner'):
                result = run_store.get(rid)
            if label == 'short':
                assert not failed and not result.get('error'), result
                assert result['resource_queue']['fixture-group']['state'] == 'expired'
            elif label == 'continuous':
                assert len(failed) == 1 and result['status'] == 'queued', result
                assert 'sqlite_code=5' in failed[0] and 'holder=unknown' in failed[0]
                assert not result.get('error')  # Writer exclusion also prevents error persistence.
            else:
                assert len(failed) == 1 and result['status'] not in {'running', 'queued'}, result
                assert 'sqlite_code=5' in result['error'] and 'casework/run_schedule.py:' in result['error']
                assert 'holder=unknown' in result['error']
                assert result['resource_queue']['fixture-group']['state'] == 'waiting'
            assert elapsed < 2, elapsed
            assert not unlocker.is_alive()
            # Calling the same terminal task again is a no-op, not a replay.
            settled = len(attempts)
            if label != 'continuous':
                case_exec._run_in_background(run_id=rid, package='', playbook={}, provider_id='')
                assert len(attempts) == settled
            with database.session_scope() as db:
                from sqlalchemy import text
                assert db.execute(text('SELECT count(*) FROM session_meta')).scalar_one() == 0
                assert db.execute(text('SELECT count(*) FROM scout_record_index')).scalar_one() == 0
            results[label] = dict(elapsed_ms=round(elapsed * 1000), failed=len(failed),
                                  begin_statements=len(attempts) - before, status=result['status'])
        observer.drain()
        assert any(r['event'] == 'statement_error' for r in rows)
        assert 'fixture-owner' not in json.dumps(rows)
        # Diagnostics are exception-local, not a last-writer or ContextVar cache.
        assert case_exec._worker_failure(ValueError('other')) == 'ValueError: other'
        unrelated = case_exec._worker_failure(sqlite3.OperationalError('PRIVATE_SQL_PARAMETER'))
        assert 'locations=unknown' in unrelated and 'PRIVATE' not in unrelated
        print(json.dumps(dict(status='passed', scenarios=results, production_access=False)))


if __name__ == '__main__':
    main()
