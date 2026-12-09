#!/usr/bin/env python3
"""Temporary WAL, fresh-process recovery and a counted simulated execution end."""
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
OWNER = 'fixture-owner'


def setup(root):
    os.environ.update(MINO_NEXUS_DATA_DIR=str(root), MINO_NEXUS_DEV_DATA_DIR=str(root))
    import mino_nexus.startup
    from mino_nexus.core import database
    from sqlalchemy import event
    database.ensure_db()
    assert database.DB_PATH.parent.resolve() == root.resolve()
    event.listen(database.engine, 'connect', lambda c, _: c.execute('PRAGMA busy_timeout=120'))
    return database


def fixtures(root, entered=None, proceed=None):
    from mino_nexus.loop import case_exec
    from mino_nexus.casework import run_store
    from mino_nexus.resources import scout_record_store as records
    stack = ExitStack()
    def execute(*, run_id, cases, **kwargs):
        for case in cases:
            checkpoint = kwargs.get('worker_checkpoint')
            if checkpoint:
                from mino_nexus.casework.worker_checkpoint import allow_dispatch
                assert allow_dispatch(run_id, checkpoint, units=[case['execution_unit_id']])
            if run_id == 'recover' and entered is not None:
                entered.set()
                assert proceed.wait(5)
            sid = case['report_run_id']
            payload = dict(task_id=run_id, run_id=run_id, session_id=sid, attempt_id=sid,
                owner_user_id=OWNER, node_id='fixture-node', case_id=case['case_id'], sn=case['sn'],
                execution_unit_id=case['execution_unit_id'], platform='android', script_path='fixture.py')
            records.register(node_id='fixture-node', payload=payload, context={})
            generation = records.begin_legacy_submission(sid)
            assert generation == 1
            with (root / 'sends').open('a') as output:
                output.write(run_id + '\n')
            records.receive('fixture-node', {**payload, 'status': 'skipped', 'summary_version': 1,
                'sealed': True, 'execution_started': 'yes', 'execution_stopped': True})
            run_store.patch_case(run_id, case['case_id'], execution_unit_id=case['execution_unit_id'],
                                 target_sn=case['sn'], status='skipped')
    for mock in (patch.object(case_exec, '_run_case_list', side_effect=execute),
                 patch.object(case_exec, 'persist_run_finish'), patch.object(case_exec, 'emit_testing_task'),
                 patch('mino_nexus.loop.observe.persist_run_finish.persist_run_finish'),
                 patch('mino_nexus.loop.observe.agent_stream.emit_testing_task'),
                 patch.object(case_exec, '_release_completed_run'),
                 patch('mino_nexus.casework.run_resource_release.release_run_resource_holdings')):
        stack.enter_context(mock)
    return stack


def seed(rid):
    from mino_nexus.casework import run_store
    case = run_store.seed_case(rid, dict(case_id='case', script_path='fixture.py'), 0, sn=rid)
    return run_store.put(dict(run_id=rid, owner_user_id=OWNER, status='running', client_request_id=rid,
        request_digest='digest-' + rid, platform='android', sn=rid, sns=[rid], cases=[case],
        package='fixture.package', device_targets={rid: dict(sn=rid, platform='android', node_id='fixture-node')},
        execution_policy=dict(batch_budget_seconds=90, batch_deadline_at=time.time() + 90)))


def run(rid):
    from mino_nexus.loop.case_exec import _run_in_background
    _run_in_background(run_id=rid, package='fixture.package', playbook={}, provider_id='')


def prepare(root):
    database = setup(root)
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.casework import run_store, worker_checkpoint as checkpoint
    with execution_user(OWNER), fixtures(root):
        doc = seed('recover')
        assert checkpoint.current(doc)['phase'] == 'unstarted'
        # Lock both the initial worker claim and its usual failure persistence.
        holder = sqlite3.connect(str(database.DB_PATH), timeout=0)
        holder.execute('BEGIN IMMEDIATE')
        started = time.monotonic()
        run('recover')
        assert time.monotonic() - started < 2
        assert run_store.get('recover')['worker_checkpoint'] == doc['worker_checkpoint']
        assert run_store.get('recover')['status'] == 'running'
        assert not (root / 'sends').exists()
        holder.rollback()
        holder.close()
        terminal = seed('terminal')
        terminal_claim = checkpoint.transition('terminal', checkpoint.current(terminal))
        assert checkpoint.allow_dispatch('terminal', terminal_claim)
        from mino_nexus.loop import case_exec
        case_exec._run_case_list(run_id='terminal', cases=terminal['cases'])
        assert run_store.get('terminal')['status'] == 'running'
        legacy = seed('legacy')
        # Model a pre-checkpoint row; absence of an index cannot certify it.
        from mino_nexus.models.run import AppRegressionRun
        with database.session_scope() as db:
            row = db.get(AppRegressionRun, 'legacy')
            payload = dict(row.payload)
            payload.pop('worker_checkpoint')
            row.payload = payload
        run_store._LIVE.pop('legacy', None)
        legacy['worker_checkpoint']['phase'] = 'unstarted'
        assert checkpoint.current(run_store.put(legacy)) is None
        unknown = seed('unknown')
        claimed = checkpoint.transition('unknown', checkpoint.current(unknown))
        assert checkpoint.allow_dispatch('unknown', claimed)
        # Missing index after a persisted dispatch boundary is explicitly UNKNOWN.
        # No transition may reuse the old coordinator generation/token.
        newer = checkpoint.transition('unknown', claimed)
        assert newer['generation'] > claimed['generation']
        assert not checkpoint.allow_dispatch('unknown', claimed)
        assert checkpoint.transition('unknown', claimed) is None
        from mino_nexus.loop.worker_recovery import reconcile
        reconcile('unknown', claimed)
        assert run_store.get('unknown')['status'] == 'running'
        assert not run_store.get('unknown').get('write_safety')
        # Duplicate original request resolves to its original durable identity.
        repeated = seed('recover')
        assert repeated['run_id'] == 'recover' and checkpoint.current(repeated) == checkpoint.current(doc)
    print('PREPARED: real writer exclusion preserved the original admission proof')


def recover(root):
    setup(root)
    from mino_nexus.casework import run_store, worker_checkpoint as checkpoint
    from mino_nexus.loop import run_recovery, case_exec
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.models.run_admission import RunAdmission
    from mino_nexus.core.database import session_scope
    entered, proceed = threading.Event(), threading.Event()
    with fixtures(root, entered, proceed):
        primary = run_recovery.start_recovered_runs()
        assert entered.wait(5)
        # Concurrent takeover uses the same owned_job gate as ordinary execution.
        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = [pool.submit(run_recovery.start_recovered_runs) for _ in range(3)]
            workers = [thread for job in jobs for thread in job.result().values()]
        with execution_user(OWNER):
            assert run_store.get('recover')['status'] == 'running'
            assert not run_store.get('recover').get('write_safety')
        run_recovery.tick()
        proceed.set()
        for thread in [*primary.values(), *workers]:
            thread.join(5)
            assert not thread.is_alive()
        assert (root / 'sends').read_text().splitlines() == ['terminal', 'recover']
        with execution_user(OWNER):
            assert run_store.get('recover')['status'] == 'skipped'
            assert run_store.get('terminal')['status'] == 'skipped'
            legacy = run_store.get('legacy')
            assert legacy['cases'][0]['execution_started'] == 'unknown'
            assert legacy.get('write_safety') and not checkpoint.current(legacy)
            unsafe = run_store.get('unknown')
            assert unsafe['cases'][0]['execution_started'] == 'unknown'
            assert unsafe['cases'][0]['resource_isolated']
            assert unsafe['cases'][0]['reason_code'] == 'coordinator_dispatch_unconfirmed'
            # Terminal repetitions never dispatch a second time.
            run('recover')
            with session_scope() as db:
                assert db.query(RunAdmission).filter_by(request_id='recover').count() == 1
        assert (root / 'sends').read_text().splitlines() == ['terminal', 'recover']
    print('PASS cold restart + concurrent takeover + old generation + request dedup + unknown no resend')


def no_op(root):
    database = setup(root)
    from sqlalchemy import event
    from mino_nexus.casework import run_store
    from mino_nexus.platform.identity import execution_user
    with execution_user(OWNER), fixtures(root):
        doc = seed('noop')
        case = doc['cases'][0]
        holder = sqlite3.connect(str(database.DB_PATH), timeout=0)
        holder.execute('BEGIN IMMEDIATE')
        calls = []
        def before(c, cur, sql, p, ctx, many):
            if sql == 'BEGIN IMMEDIATE':
                calls.append(sql)
        event.listen(database.engine, 'before_cursor_execute', before)
        run_store._LIVE['noop']['cases'][0]['status'] = 'stale-cache-only'
        started = time.monotonic()
        run_store.patch_case('noop', 'case', execution_unit_id=case['execution_unit_id'], status=case['status'])
        assert not calls and time.monotonic() - started < 1
        # A real state change still requests the atomic writer and fails bounded.
        from sqlalchemy.exc import OperationalError
        try:
            run_store.patch_case('noop', 'case', execution_unit_id=case['execution_unit_id'], status='running')
        except OperationalError:
            pass
        else:
            raise AssertionError('changed update must still acquire SQLite writer')
        assert len(calls) == 1
        holder.rollback()
        holder.close()
        run_store.patch_case('noop', 'case', execution_unit_id=case['execution_unit_id'], status='running')
        assert len(calls) == 2
        event.remove(database.engine, 'before_cursor_execute', before)
    print('PASS dual-connection no-op avoids BEGIN, changed state remains atomic and bounded')



def unknown_receipt(root):
    setup(root)
    from types import SimpleNamespace
    from mino_nexus.core import protocol as P
    from mino_nexus.casework import run_store, worker_checkpoint as checkpoint
    from mino_nexus.resources import scout_record_store as records
    from mino_nexus.loop import scout_record_tasks
    from mino_nexus.platform.identity import execution_user
    with execution_user(OWNER), fixtures(root):
        doc = seed('lost-ack')
        claim = checkpoint.transition('lost-ack', checkpoint.current(doc))
        assert checkpoint.allow_dispatch('lost-ack', claim)
        case = doc['cases'][0]
        sid = case['report_run_id']
        payload = dict(task_id='lost-ack', run_id='lost-ack', session_id=sid, attempt_id=sid,
            owner_user_id=OWNER, node_id='fixture-node', case_id='case', sn='lost-ack', platform='android',
            script_path='fixture.py', execution_unit_id=case['execution_unit_id'])
        records.register(node_id='fixture-node', payload=payload, context={})
        assert records.begin_legacy_submission(sid) == 1
        calls = []
        node = SimpleNamespace(node_id='fixture-node', owner_user_id=OWNER, alive=True, send=True,
                               runtime_capabilities=[])
        registry = SimpleNamespace(get_node=lambda nid: node)
        def wire(row, remote, cap, params):
            calls.append(cap)
            return P.Result(run_id='lost-ack', status=P.EventStatus.FAIL, error='record_not_found')
        def stop_after_one_poll(row, delay):
            # Inject another writer outage at the next scheduler boundary to
            # bound this engineering probe without declaring the receipt terminal.
            error = sqlite3.OperationalError('fixture outage')
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        with patch('mino_nexus.resources.node_registry.get_registry', return_value=registry), \
             patch.object(scout_record_tasks, '_request', side_effect=wire), \
             patch.object(scout_record_tasks, '_sleep_for_receipt', side_effect=stop_after_one_poll):
            run('lost-ack')
        assert calls and all(cap == 'record.status' for cap in calls), calls
        assert records.get(sid)['context']['legacy_never_submitted'] is False
        assert not records.get(sid)['cancel_requested']
        assert run_store.task_is_live(run_store.get('lost-ack'))
        assert not (root / 'sends').exists()
    print('PASS original unknown-submission fence only looked up status, never resubmitted or cancelled')


def periodic(root):
    database = setup(root)
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.casework import run_store
    from mino_nexus.loop import run_recovery
    with execution_user(OWNER), fixtures(root):
        seed('periodic')
        holder = sqlite3.connect(str(database.DB_PATH), timeout=0)
        holder.execute('BEGIN IMMEDIATE')
        run('periodic')
        assert run_store.task_is_live(run_store.get('periodic'))
        assert not (root / 'sends').exists()
        holder.rollback()
        holder.close()
        for worker in run_recovery.tick().values():
            worker.join(5)
            assert not worker.is_alive()
        assert run_store.get('periodic')['status'] == 'skipped'
        assert (root / 'sends').read_text().splitlines() == ['periodic']
    print('PASS periodic owned-job reconciliation advanced after natural lock release without restart')


def stale_epoch(root):
    database = setup(root)
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.casework import worker_checkpoint as checkpoint
    from mino_nexus.resources import scout_record_store as records
    from mino_nexus.models.execution_resource import ExecutionResource
    with execution_user(OWNER), fixtures(root):
        doc = seed('epoch')
        claim = checkpoint.transition('epoch', checkpoint.current(doc))
        assert checkpoint.allow_dispatch('epoch', claim)
        case = doc['cases'][0]
        sid = case['report_run_id']
        payload = dict(task_id='epoch', run_id='epoch', session_id=sid, attempt_id=sid,
            owner_user_id=OWNER, node_id='fixture-node', case_id='case', sn='epoch', platform='android',
            script_path='fixture.py', execution_unit_id=case['execution_unit_id'])
        old = dict(run_id='epoch', sn='epoch', owner=OWNER, project_id='fixture-project',
                   execution_unit_id=case['execution_unit_id'], attempt_id='old-resource-attempt',
                   resource_epochs={'device:epoch': 1})
        records.register(node_id='fixture-node', payload=payload, context={'resource_request': old})
        records.receive('fixture-node', {**payload, 'status': 'skipped', 'summary_version': 1,
            'sealed': True, 'execution_started': 'no', 'execution_stopped': True})
        with database.session_scope() as db:
            db.add(ExecutionResource(resource_key='device:epoch', project_id='fixture-project',
                owner_user_id=OWNER, run_id='epoch', execution_unit_id=case['execution_unit_id'],
                attempt_id='new-resource-attempt', sn='epoch', epoch=2,
                expires_at=time.time() + 90, state='held'))
        run('epoch')
        with database.session_scope() as db:
            row = db.get(ExecutionResource, 'device:epoch')
            assert (row.epoch, row.attempt_id, row.state) == (2, 'new-resource-attempt', 'held')
        assert not (root / 'sends').exists()
    print('PASS sealed old receipt cannot settle a newer resource epoch or dispatch again')

def main():
    if len(sys.argv) > 1:
        globals()[sys.argv[1]](Path(sys.argv[2]))
        return
    with tempfile.TemporaryDirectory(prefix='worker-recovery-') as temp:
        root = Path(temp)
        for stage in ('prepare', 'recover'):
            subprocess.run([sys.executable, '-B', __file__, stage, str(root)], check=True, timeout=25)
        for check in ('no_op', 'unknown_receipt', 'periodic', 'stale_epoch'):
            with tempfile.TemporaryDirectory(prefix='worker-' + check + '-') as other:
                subprocess.run([sys.executable, '-B', __file__, check, other], check=True, timeout=25)
    print(json.dumps(dict(status='passed', production_access=False, simulated_endpoint=True)))


if __name__ == '__main__':
    main()
