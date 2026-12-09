#!/usr/bin/env python3
"""Two bounded engineering checks: mixed evidence and held-writer scheduling."""
from collections import Counter
from copy import deepcopy
from pathlib import Path
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_worker_checkpoint_recovery as base


def mixed(root):
    database = base.setup(root)
    from mino_nexus.casework import run_store, worker_checkpoint as C
    from mino_nexus.loop.worker_recovery import reconcile
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import scout_record_store as records
    from mino_nexus.models.execution_resource import ExecutionResource
    labels = ['ineligible', 'sealed', 'unknown', 'pending']
    with execution_user(base.OWNER), base.fixtures(root):
        cases = [run_store.seed_case('mixed', dict(case_id=label, script_path='fixture.py'), i, sn='mixed')
                 for i, label in enumerate(labels)]
        doc = run_store.put(dict(run_id='mixed', owner_user_id=base.OWNER, client_request_id='mixed',
            request_digest='mixed-digest', status='running', sn='mixed', sns=['mixed'], platform='android',
            cases=cases, device_targets={'mixed': dict(sn='mixed', node_id='fixture-node', platform='android')}))
        claim = C.transition('mixed', C.current(doc))
        assert C.allow_dispatch('mixed', claim, units=[cases[1]['execution_unit_id'], cases[2]['execution_unit_id']])
        run_store.patch_case('mixed', 'ineligible', execution_unit_id=cases[0]['execution_unit_id'],
            status='unexecutable', execution_started='no', failure_stage='admission',
            reason_code='fixture_not_executable', summary='confirmed ineligible')
        sid = cases[1]['report_run_id']
        payload = dict(task_id='mixed', run_id='mixed', session_id=sid, attempt_id=sid, owner_user_id=base.OWNER,
            node_id='fixture-node', case_id='sealed', sn='mixed', platform='android', script_path='fixture.py',
            execution_unit_id=cases[1]['execution_unit_id'])
        records.register(node_id='fixture-node', payload=payload, context={})
        records.receive('fixture-node', {**payload, 'status':'skipped', 'summary_version':1, 'sealed':True,
            'execution_started':'no', 'execution_stopped':True, 'summary':'sealed original'})
        run_store.patch_case('mixed', 'sealed', execution_unit_id=cases[1]['execution_unit_id'], status='skipped',
                             summary='sealed original', sealed=True, execution_started='no')
        before = deepcopy(run_store.get('mixed')['cases'])
        with database.session_scope() as db:
            db.add(ExecutionResource(resource_key='device:mixed', project_id='fixture', owner_user_id=base.OWNER,
                run_id='mixed', execution_unit_id=cases[2]['execution_unit_id'], attempt_id='unknown-resource',
                sn='mixed', epoch=9, expires_at=time.time()+90, state='held'))
        with patch.object(run_store, 'finish', wraps=run_store.finish) as finish, \
             patch('mino_nexus.loop.scout_record_tasks._request', side_effect=AssertionError('unexpected submit')):
            reconcile('mixed', claim)
            after = run_store.get('mixed')
            assert after['cases'][0] == before[0]
            assert all(after['cases'][1][key] == before[1][key] for key in ('status','summary','sealed','execution_started'))
            assert after['cases'][2]['execution_started'] == 'unknown' and after['cases'][2]['resource_isolated']
            assert after['cases'][3] == before[3] and after['cases'][3]['status'] == 'pending'
            assert run_store.task_is_live(after) and not after.get('finished_at') and finish.call_count == 0
            with database.session_scope() as db:
                row = db.get(ExecutionResource, 'device:mixed')
                assert (row.epoch, row.state) == (9, 'held')
            empty = base.seed('empty-index')
            empty_claim = C.transition('empty-index', C.current(empty))
            assert C.allow_dispatch('empty-index', empty_claim)
            assert not records.for_task('empty-index')
            reconcile('empty-index', empty_claim)
            assert finish.call_count == 0 and run_store.task_is_live(run_store.get('empty-index'))
            assert run_store.get('empty-index')['cases'][0]['execution_started'] == 'unknown'
        assert not (root / 'sends').exists()
    print('PASS mixed: trusted terminals preserved; unknown isolated; untouched pending preserved; empty index cannot finish/release')


def scheduling(root):
    database = base.setup(root)
    from mino_nexus.casework import run_store
    from mino_nexus.loop import run_recovery as R
    from mino_nexus.platform.identity import execution_user
    count = 12
    launched = Counter()
    peak, tick_ms = 0, []
    maintenance_ms, claim_timeouts = [], []
    clock = [100.0]
    with execution_user(base.OWNER), base.fixtures(root), patch.object(R, '_clock', side_effect=lambda: clock[0]):
        for i in range(count):
            base.seed(f'held-{i:02}')
        holder = sqlite3.connect(str(database.DB_PATH), timeout=0)
        holder.execute('BEGIN IMMEDIATE')
        from sqlalchemy import event
        def observe_claim(c, cur, sql, parameters, context, many):
            if sql == 'BEGIN IMMEDIATE':
                claim_timeouts.append(c.connection.driver_connection.execute('PRAGMA busy_timeout').fetchone()[0])
        event.listen(database.engine, 'before_cursor_execute', observe_claim)
        for _ in range(20):
            started = time.monotonic()
            workers = R.tick()
            tick_ms.append((time.monotonic()-started)*1000)
            launched.update(workers.keys())
            with R._scheduler_guard:
                peak = max(peak, len(R._inflight))
                assert len(R._inflight) <= R.MAX_RECOVERY_WORKERS
            maintenance_start = time.monotonic()
            assert run_store._LOCK.acquire(timeout=.1), 'recovery blocked independent shared-lock maintenance'
            run_store._LOCK.release()
            maintenance_ms.append((time.monotonic()-maintenance_start)*1000)
            for worker in workers.values():
                worker.join(1)
                assert not worker.is_alive(), 'recovery must not wait through normal busy timeout'
            # Representative shared-lock maintenance can run immediately, and a
            # separate reader retains its original connection timeout setting.
            assert run_store._LOCK.acquire(blocking=False)
            run_store._LOCK.release()
            with database.engine.connect() as reader:
                assert reader.exec_driver_sql('PRAGMA busy_timeout').scalar_one() == 120
                assert reader.exec_driver_sql('SELECT count(*) FROM app_regression_runs').scalar_one() == count
        assert claim_timeouts and set(claim_timeouts) == {0}
        assert max(launched.values()) == 1 and len(launched) == count
        assert max(tick_ms) < 1000 and not (root / 'sends').exists()
        for rid in launched:
            assert run_store.get(rid)['worker_checkpoint']['generation'] == 0
        # The next failed round backs off from 2s to 4s, never a hot retry loop.
        clock[0] = 102.0
        workers = R.tick()
        for worker in workers.values():
            worker.join(1)
        assert workers
        assert all(R._backoff[rid] == (2, 106.0) for rid in workers)
        clock[0] = 103.0
        delayed = R.tick()
        assert not set(workers) & set(delayed)
        for worker in delayed.values():
            worker.join(1)
            assert not worker.is_alive()
        event.remove(database.engine, 'before_cursor_execute', observe_claim)
        holder.rollback()
        holder.close()
        clock[0] = 200.0
        for _ in range(count):
            clock[0] += 64
            for worker in R.tick().values():
                worker.join(3)
                assert not worker.is_alive()
        sends = (root / 'sends').read_text().splitlines()
        assert len(sends) == count and len(set(sends)) == count, sends
        assert all(not run_store.task_is_live(run_store.get(rid)) for rid in launched)
    print(json.dumps(dict(status='passed', tasks=count, scans=20, max_inflight=peak,
        max_tick_ms=round(max(tick_ms),2), maintenance_ms=round(max(maintenance_ms),2),
        private_claim_timeout_ms=sorted(set(claim_timeouts)), first_window_attempts=max(launched.values()),
        backoff_seconds=[2,4], sends_after_release=len(sends), production_access=False)))


def main():
    if len(sys.argv) > 1:
        globals()[sys.argv[1]](Path(sys.argv[2]))
        return
    for stage in ('mixed','scheduling'):
        with tempfile.TemporaryDirectory(prefix='worker-bounds-'+stage+'-') as root:
            subprocess.run([sys.executable, '-B', __file__, stage, root], check=True, timeout=30)


if __name__ == '__main__':
    main()
