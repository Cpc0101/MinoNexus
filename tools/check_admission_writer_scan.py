#!/usr/bin/env python3
"""Real two-connection SQLite admission checks in a disposable data directory."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='nexus-writer-scan-') as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        from sqlalchemy import event
        from mino_nexus.core import database
        from mino_nexus.casework import run_store
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.models.run_admission import RunAdmission
        from mino_nexus.models.device_reservation import DeviceReservation
        from mino_nexus.resources import device_admission
        database.ensure_db()
        assert database.DB_PATH.parent.resolve() == Path(root).resolve()
        # Synthetic stress envelope, not a claim about current production counts.
        count = 4000
        payload = {'cases': [], 'resource_queue': {}, 'padding': 'x' * 16384}
        with database.session_scope() as db:
            db.bulk_insert_mappings(AppRegressionRun, [dict(run_id=f'live-{i}', status='running', payload=payload)
                                                      for i in range(count)])
            db.bulk_insert_mappings(DeviceReservation, [dict(resource_key=f'device:live-{i}', run_id=f'live-{i}')
                                                        for i in range(count)])
        from mino_nexus.records.write_state import protected

        def original_reap(db, *, keep_run_id=''):
            removed = 0
            for row in db.query(DeviceReservation).all():
                if keep_run_id and row.run_id == keep_run_id:
                    continue
                holder = db.get(AppRegressionRun, row.run_id)
                if holder is not None and str(holder.status or '') in {'running', 'queued'}:
                    continue
                try:
                    if protected(row.run_id, db=db) and not row.resource_key.startswith('web:'):
                        continue
                except Exception:
                    continue
                db.delete(row)
                removed += 1
            return removed

        # Compare candidate selection against the original on real NULL/missing/live
        # holders, protected terminal writes, and the keep-run exclusion.
        with database.session_scope() as db:
            for rid, status in [('null-state', None), ('empty-state', ''), ('queued-state', 'queued'),
                                ('protected-state', 'done'), ('terminal-state', 'done'), ('keep-state', 'done')]:
                db.add(AppRegressionRun(run_id=rid, status=status, payload={
                    'write_safety': {'x': {'state': 'isolated'}} if rid == 'protected-state' else {}}))
                db.add(DeviceReservation(resource_key='device:boundary:' + rid, run_id=rid))
            db.add(DeviceReservation(resource_key='device:boundary:missing', run_id='missing-state'))
            db.add(DeviceReservation(resource_key='web:boundary:lane:0', run_id='protected-state'))
        # ORM column defaults replace None on insert; use actual SQL NULL explicitly.
        with database.session_scope() as db:
            from sqlalchemy import text
            db.execute(text("UPDATE app_regression_runs SET status=NULL WHERE run_id='null-state'"))
        boundaries = []
        for reaper in (original_reap, device_admission.reap_terminal_reservations):
            with database.SessionLocal() as db:
                db.execute(text('BEGIN IMMEDIATE'))
                removed = reaper(db, keep_run_id='keep-state')
                db.flush()
                remaining = sorted(row.resource_key for row in db.query(DeviceReservation).filter(
                    DeviceReservation.resource_key.contains('boundary')))
                boundaries.append((removed, remaining))
                db.rollback()
        assert boundaries[0] == boundaries[1], boundaries
        assert boundaries[1][0] == 5, boundaries
        with database.session_scope() as db:
            db.query(DeviceReservation).filter(DeviceReservation.resource_key.contains('boundary')).delete()
            db.query(AppRegressionRun).filter(AppRegressionRun.run_id.in_(
                ['null-state', 'empty-state', 'queued-state', 'protected-state', 'terminal-state', 'keep-state'])).delete()

        def doc(rid, request):
            return dict(run_id=rid, client_request_id=request, request_digest='same', owner_user_id='owner',
                        app_id='fixture', status='running', sn='isolated-fixture-device', platform='android',
                        device_targets={'isolated-fixture-device': dict(sn='isolated-fixture-device',
                                        platform='android', node_id='fixture-node')}, cases=[])

        results = {}
        for label, reaper in [('before', original_reap), ('after', device_admission.reap_terminal_reservations)]:
            entered, waiter_started = threading.Event(), threading.Event()
            timings = {}
            statements = []
            def writer_hook(db, **kwargs):
                entered.set()
                assert waiter_started.wait(5)
                started = time.monotonic()
                value = reaper(db, **kwargs)
                timings['reap_ms'] = round((time.monotonic() - started) * 1000, 2)
                return value
            def waiter():
                assert entered.wait(5)
                with sqlite3.connect(str(database.DB_PATH), timeout=0) as probe:
                    try:
                        probe.execute('BEGIN IMMEDIATE')
                    except sqlite3.OperationalError as exc:
                        assert 'locked' in str(exc)
                        timings['writer_exclusion_proven'] = True
                    else:
                        raise AssertionError('admission must own the real SQLite writer')
                with sqlite3.connect(str(database.DB_PATH), timeout=10) as conn:
                    waiter_started.set()
                    started = time.monotonic()
                    conn.execute('BEGIN IMMEDIATE')
                    timings['wait_ms'] = round((time.monotonic() - started) * 1000, 2)
                    conn.execute("INSERT INTO device_reservations VALUES (?, ?)", (f'device:waiter-{label}', f'waiter-{label}'))
            def sql_hook(conn, cursor, statement, parameters, context, many):
                if threading.current_thread() is threading.main_thread():
                    statements.append(statement)
            event.listen(database.engine, 'before_cursor_execute', sql_hook)
            try:
                with ThreadPoolExecutor(max_workers=1) as pool, patch.object(device_admission, 'reap_terminal_reservations', writer_hook):
                    pending = pool.submit(waiter)
                    # Actual durable run admission, including BEGIN, reservation and request receipt.
                    run_store._upsert_run(doc(f'new-{label}', f'req-{label}'))
                    pending.result(timeout=15)
            finally:
                event.remove(database.engine, 'before_cursor_execute', sql_hook)
            timings['holder_selects'] = sum('FROM app_regression_runs' in sql and 'WHERE app_regression_runs.run_id =' in sql
                                             for sql in statements)
            results[label] = timings
            with database.session_scope() as db:
                db.query(DeviceReservation).filter_by(run_id=f'new-{label}').delete()
                db.query(DeviceReservation).filter_by(run_id=f'waiter-{label}').delete()
                db.query(RunAdmission).filter_by(run_id=f'new-{label}').delete()
                db.query(AppRegressionRun).filter_by(run_id=f'new-{label}').delete()
        assert results['before']['holder_selects'] >= count
        assert results['after']['holder_selects'] < 10
        assert results['after']['reap_ms'] < results['before']['reap_ms']

        # Concurrent retries share one receipt and one reservation, not two runs.
        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [doc(f'dedup-{i}', 'dedup-request') for i in range(2)]
            list(pool.map(run_store._upsert_run, requests))
        assert requests[0]['run_id'] == requests[1]['run_id']
        with database.session_scope() as db:
            assert db.query(RunAdmission).filter_by(request_id='dedup-request').count() == 1
            assert db.query(AppRegressionRun).filter(AppRegressionRun.run_id.like('dedup-%')).count() == 1
            assert db.query(DeviceReservation).filter_by(run_id=requests[0]['run_id']).count() == 1
        # A post-reservation fault rolls back admission, receipt and cleanup together.
        with database.session_scope() as db:
            db.add(DeviceReservation(resource_key='web:orphan:lane:0', run_id='orphan'))
        from mino_nexus.casework import task_sheet_outbox
        broken = doc('rollback', 'rollback-request')
        broken['sn'] = 'rollback-device'
        broken['device_targets'] = {'rollback-device': dict(sn='rollback-device', platform='android', node_id='fixture-node')}
        with patch.object(task_sheet_outbox, 'register', side_effect=RuntimeError('injected')):
            try:
                run_store._upsert_run(broken)
            except RuntimeError as exc:
                assert str(exc) == 'injected'
            else:
                raise AssertionError('fault must propagate')
        with database.session_scope() as db:
            assert db.get(AppRegressionRun, 'rollback') is None
            assert db.query(RunAdmission).filter_by(request_id='rollback-request').count() == 0
            assert db.query(DeviceReservation).filter_by(run_id='rollback').count() == 0
            assert db.get(DeviceReservation, 'web:orphan:lane:0') is not None
            assert db.query(DeviceReservation).filter(DeviceReservation.run_id.like('live-%')).count() == count
        print(json.dumps(dict(status='passed', synthetic_live_runs=count, payload_bytes=16384,
                              concurrent_progress=results, deduplication=True, rollback=True)))


if __name__ == '__main__':
    main()
