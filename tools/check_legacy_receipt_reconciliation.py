#!/usr/bin/env python3
"""Exercise legacy receipt gaps on a disposable database; no device or business execution."""
import os
from pathlib import Path
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-legacy-reconcile-') as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.core import protocol as P
        from mino_nexus.casework import run_store
        from mino_nexus.casework.task_snapshot import snapshot
        from mino_nexus.loop import scout_record_tasks as tasks
        from mino_nexus.models.execution_resource import ExecutionResource
        from mino_nexus.models.scout_record import ScoutRecord
        from mino_nexus.models.pool_account import PoolAccount
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.resources import scout_record_store as records, scout_receipt_verification as check
        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        node = SimpleNamespace(node_id='node', owner_user_id='owner', alive=True, send=True,
            scout_process_generation='new-process', node_connection_generation='new-connection',
            runtime_capabilities=[])
        registry = SimpleNamespace(get_node=lambda _: node)
        with execution_user('owner'):
            case = run_store.seed_case('legacy', {'case_id': 'C'}, 0, sn='A')
            doc = run_store.put({'run_id': 'legacy', 'owner_user_id': 'owner', 'status': 'running',
                'sn': 'A', 'sns': ['A'], 'platform': 'android', 'project_id': 'project', 'cases': [case],
                'device_targets': {'A': {'node_id': 'node', 'sn': 'A', 'platform': 'android'}}})
            sid = case['report_run_id']
            payload = dict(task_id='legacy', run_id='legacy', session_id=sid, attempt_id=sid,
                owner_user_id='owner', node_id='node', sn='A', case_id='C', platform='android',
                execution_unit_id=case['execution_unit_id'], execution_timeout_sec=60)
            records.register(node_id='node', payload=payload, context={'project_id': 'project', 'resource_request': {
                'attempt_id': 'resource-attempt', 'execution_unit_id': case['execution_unit_id'],
                'resource_epochs': {'device:A': 7}, 'secret': 'must-not-export'}})
            assert records.begin_legacy_submission(sid) == 1
            assert records.begin_legacy_submission(sid) is None
            records.acknowledge_legacy_deferral(sid, 99)
            assert records.begin_legacy_submission(sid) is None
            records.acknowledge_legacy_deferral(sid, 1)
            assert records.begin_legacy_submission(sid) == 2
            records.acknowledge_legacy_deferral(sid, 2)
            from sqlalchemy import text
            from sqlalchemy.exc import OperationalError
            from mino_nexus.core.database import override_sqlite_busy_timeout
            @contextmanager
            def impatient_scope():
                with session_scope() as db:
                    override_sqlite_busy_timeout(db.connection(), 1)
                    yield db
            with session_scope() as blocker:
                blocker.execute(text('BEGIN IMMEDIATE'))
                with patch.object(records, 'session_scope', impatient_scope):
                    try:
                        records.begin_legacy_submission(sid)
                    except OperationalError as exc:
                        assert 'locked' in str(exc)
                    else:
                        raise AssertionError('held writer should reject the short lock timeout')
            assert records.get(sid)['context']['legacy_never_submitted'] is True
            assert records.register(node_id='node', payload=payload, context={})['context']['legacy_submission_generation'] == 2
            def race_submission(_):
                with execution_user('owner'):
                    return records.begin_legacy_submission(sid)
            with ThreadPoolExecutor(max_workers=4) as pool:
                grants = list(pool.map(race_submission, range(8)))
            assert grants.count(3) == 1 and grants.count(None) == 7
            with session_scope() as db:
                row = db.get(ScoutRecord, sid)
                # Legacy production records predate the send-intent field.
                row.context = {key: value for key, value in row.context.items() if not key.startswith('legacy_')}
                db.add(ExecutionResource(resource_key='device:A', project_id='project', owner_user_id='owner',
                    run_id='legacy', execution_unit_id=case['execution_unit_id'], attempt_id='resource-attempt',
                    sn='A', epoch=7, state='held', expires_at=0, detail={}))
                db.add(PoolAccount(id='account', project_id='project', env='test',
                    lease={'run_id': 'legacy', 'expires_at': '2000-01-01T00:00:00Z'}, password='secret'))
            assert not records.orphaned_receipts()
            run_store.patch_case('legacy', 'C', target_sn='A', execution_unit_id=case['execution_unit_id'], status='fail')
            assert records.orphaned_receipts()[0]['session_id'] == sid
            assert run_store.cancel_run('legacy')['pending']
            calls = []

            def send(row, live, cap, params):
                calls.append(cap)
                if len(calls) == 1:
                    assert cap == 'record.cancel'
                    return P.Result(run_id='legacy', status=P.EventStatus.FAIL, error='record_not_found')
                assert cap == 'record.status'
                original = records.get(sid)
                assert original['summary_version'] == 0 and original['status'] == 'queued'
                trace = records.execution_trace(original)
                assert trace['acceptance']['state'] == 'unknown' and trace['execution']['state'] == 'unknown'
                assert trace['stop']['state'] == 'unconfirmed'
                incident = original['context']['receipt_verification']
                assert incident['state'] == 'timed_out'
                # The independent repair path reads original records even when
                # a terminal case projection/cancellation skips the coordinator.
                from mino_nexus.loop import scout_resource_resolution as repair
                from mino_nexus.loop.scout_record_proxy import RecordReadError
                repair._PENDING_RECEIPT_CURSOR = ''
                with patch('mino_nexus.loop.scout_record_proxy._request', side_effect=RecordReadError('record_not_found')) as lookup:
                    repair.repair_orphaned_receipts()
                    assert lookup.call_args.args[1] == 'record.status'
                assert records.get(sid)['context']['receipt_verification'] == incident
                # Restart/cache loss, an empty node and changed process generation
                # cannot release or convert the attempt into never-executed.
                run_store._LIVE.pop('legacy', None)
                view = snapshot(run_store.get('legacy'), view='summary')
                assert view['execution_pending'] and view['resource_isolated']
                pages, offset = [], 0
                while True:
                    page = snapshot(doc, view='reconciliation', offset=offset, limit=1)
                    pages += page['items']
                    offset = page['next_offset']
                    if not page['has_more']:
                        break
                assert len(pages) == page['total'] and 'must-not-export' not in str(pages)
                assert 'secret' not in str(pages)
                assert any(item['kind'] == 'reservation' for item in pages)
                assert any(item['kind'] == 'account_lease' for item in pages)
                assert any(item['kind'] == 'execution_resource' and item['state'] == 'isolated' for item in pages)
                assert any(item['kind'] == 'node_observation' and not item['proves_attempt_stopped'] for item in pages)
                with session_scope() as db:
                    assert db.get(ExecutionResource, 'device:A').epoch == 7
                # Concurrent duplicate verification leaves the original deadline fixed.
                def duplicate(_):
                    with execution_user('owner'):
                        check.note(original, reason='record_history_unconfirmed')
                with ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(duplicate, range(8)))
                assert records.get(sid)['context']['receipt_verification'] == incident
                terminal = {**payload,
                    'status': 'cancelled', 'state': 'completed', 'sealed': True, 'summary_version': 3,
                    'execution_started': 'no', 'execution_stopped': True, 'failure_stage': 'admission',
                    'started_at': None, 'resource_isolated': False, 'last_event_seq': 0}
                repair._PENDING_RECEIPT_CURSOR = ''
                with patch('mino_nexus.loop.scout_record_proxy._request', return_value=terminal):
                    repair.repair_orphaned_receipts()
                assert not run_store.task_is_live(run_store.get('legacy'))
                return P.Result(run_id='legacy', status=P.EventStatus.PASS, data=terminal)

            with (patch('mino_nexus.resources.node_registry.get_registry', return_value=registry),
                  patch('mino_nexus.resources.access_scope.node_owner_id', return_value='owner'),
                  patch('mino_nexus.loop.observe.persist_run_finish.persist_run_finish'),
                  patch('mino_nexus.loop.observe.agent_stream.emit_testing_task'),
                  patch.object(tasks, 'refresh_resources', return_value=True),
                  patch.object(tasks, '_request', side_effect=send),
                  patch.object(tasks.time, 'sleep'), patch.object(check, 'VERIFY_SECONDS', 0)):
                pending = tasks.wait_attempt(records.get(sid))
                assert pending.get('execution_pending') is True and calls == ['record.cancel']
                result = tasks.wait_attempt(records.get(sid))
            assert calls == ['record.cancel', 'record.status'] and result['status'] == 'cancelled'
            assert records.get(sid)['summary_version'] == 3
            trace = records.execution_trace(records.get(sid))
            assert trace['acceptance']['state'] == 'record_confirmed'
            assert trace['execution']['state'] == 'not_started' and trace['stop']['state'] == 'confirmed'
            assert not run_store.task_is_live(run_store.get('legacy'))
            with session_scope() as db:
                assert db.get(ExecutionResource, 'device:A').state == 'released'
            from mino_nexus.contract.ownership import bind_user, reset_user
            token = bind_user('other')
            try:
                try:
                    snapshot(doc, view='reconciliation')
                except ValueError as exc:
                    assert str(exc) == 'task_not_found'
                else:
                    raise AssertionError('cross-owner inventory leaked')
            finally:
                reset_user(token)
        print('PASS: legacy cancellation gap is bounded and quarantined, never replayed or freed by age/generation; original terminal receipt alone settles')
        print('PASS: durable send permission, stale deferral, restart, concurrent duplicate verification, paginated secret-free owner inventory')


if __name__ == '__main__':
    main()
