#!/usr/bin/env python3
"""Disposable Nexus/Scout transport stub; no device or business database access."""
import base64
import hashlib
import json
import os
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='nexus-account-recovery-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.resources import scout_record_store as records, pool_account_store as accounts
        from mino_nexus.resources.resource_pool import lease_expired, lease_display, lease_blocks_other_holder
        from mino_nexus.resources.resource_view import _public_account
        from mino_nexus.loop import debug_cases, scout_stop_evidence as evidence, scout_record_proxy as proxy
        from mino_nexus.loop import scout_resource_resolution as resolution
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.models.scout_record import ScoutRecord
        from mino_nexus.models.pool_account import PoolAccount
        from mino_nexus.models.resource_ops import ResourceAllocationLog
        from mino_nexus.contract.agent_workflow import _execution_status_counts
        from mino_nexus.api.rCaseRunner import DebugControlRequest, ResourceReconcileRequest
        from mino_nexus.api import rMcp

        assert DebugControlRequest(review_unknown=True).review_unknown
        assert ResourceReconcileRequest(review_unknown=True).review_unknown
        counters = _execution_status_counts(['a', 'b', 'c', 'd', 'e'], {
            'a': [{'status': 'pending', 'reason_code': 'target_not_admitted'}],
            'b': [{'status': 'blocked'}], 'c': [{'status': 'failed'}],
            'd': [{'status': 'passed'}], 'e': [{'status': 'running'}]})
        assert counters == dict(not_started=1, blocked=1, failed=1, passed=1, running=1)
        response = rMcp._oversized_result({'ok': True, 'data': {'report_id': 'report-1'}}, write=True)
        body = json.loads(response['content'][0]['text'])
        assert not response['isError'] and body['ok'] and body['operation_ok'] and body['truncated']
        assert body['data']['report_id'] == 'report-1' and not body['retryable']
        assert rMcp._oversized_result({'ok': False}, write=True)['isError']
        assert rMcp._oversized_result({'ok': True}, write=False)['isError']
        empty = {'summary': {'sealed': True, 'last_event_seq': 0}, 'summary_version': 1}
        with patch.object(evidence, '_request', side_effect=AssertionError('empty sealed log must not fetch events')):
            assert evidence.audit_writes(empty)['open_write_actions'] == 0
        audit_row = {'summary_version': 1, 'summary': {'sealed': True, 'last_event_seq': 9}}
        audit_page = {'types': ['tool/call', 'tool/result'], 'sealed': True,
            'high_watermark': 9, 'has_more': False, 'next_seq': 7, 'items': [
                {'seq': 3, 'type': 'tool/call', 'payload': {'effect_class': 'write', 'action_seq': 1}},
                {'seq': 7, 'type': 'tool/result', 'payload': {'action_seq': 1, 'status': 'pass', 'data': {}}}]}
        with patch.object(evidence, '_request', return_value=audit_page):
            assert evidence.audit_writes(audit_row)['open_write_actions'] == 0
        unacknowledged = deepcopy(audit_page); unacknowledged.pop('types')
        with patch.object(evidence, '_request', return_value=unacknowledged):
            try:
                evidence.audit_writes(audit_row)
            except ValueError as exc:
                assert str(exc) == 'recovery_write_evidence_incomplete'
            else:
                raise AssertionError('unacknowledged missing events accepted')
        mixed = {'sealed': True, 'high_watermark': 3, 'next_seq': 3, 'has_more': False,
            'items': [{'seq': 1, 'type': 'script/note', 'payload': {}},
                      {'seq': 2, 'type': 'run/snapshot', 'payload': {}},
                      {'seq': 3, 'type': 'script/note', 'payload': {}}]}
        with patch.object(evidence, '_request', return_value=mixed):
            assert evidence.audit_writes({'summary_version': 1, 'summary': {'sealed': True, 'last_event_seq': 3}})['open_write_actions'] == 0
        print('PASS: acknowledged filtered gaps, trailing non-tool events, legacy mixed stream and missing-event rejection')
        print('PASS: HTTP review schemas; exclusive execution counters; successful oversized write is truncated, failed writes remain errors')

        for name, healthy, unknown in [('timeout', False, False), ('healthy', True, False), ('review', False, True), ('formal', False, False)]:
            identity = dict(task_id=name, run_id=name, session_id=name + '-session', attempt_id=name + '-attempt',
                owner_user_id='owner', node_id='node', sn='web-node', case_id='debug', platform='web')
            kind = 'regression' if name == 'formal' else 'debug'
            terminal = {**identity, 'status': 'cancelled' if healthy else 'blocked', 'state': 'completed',
                'sealed': True, 'summary_version': 2, 'last_event_seq': 3,
                'execution_started': 'yes', 'execution_stopped': healthy, 'browser_closed': healthy,
                'resource_isolated': True, 'scout_process_generation': 'gen-1',
                'reason_code': 'debug_session_closed' if healthy else 'script_timeout'}
            initial = {**terminal, 'status': 'running', 'state': 'ready', 'sealed': False,
                'summary_version': 1, 'resource_isolated': False} if healthy else terminal
            call = {'effect_class': 'write', 'action_seq': 1, 'capability_id': 'click'}
            result = {'action_seq': 1, 'capability_id': 'click', 'status': 'blocked' if unknown else 'pass',
                      'data': {'write_outcome': 'unknown'} if unknown else {'long_observation': 'x' * 300000}}
            raw = json.dumps(result).encode()
            digest = hashlib.sha256(raw).hexdigest()
            page = {'sealed': True, 'high_watermark': 3, 'next_seq': 3, 'has_more': False,
                'items': [{'seq': 1, 'type': 'tool/result', 'payload': {'capability_id': 'wait', 'executor_used': 'core',
                           'action_seq': 0, 'status': 'pass', 'data': {}, 'error': '', 'reason_code': '', 'elapsed_ms': 1}},
                          {'seq': 2, 'type': 'tool/call', 'payload': call},
                          {'seq': 3, 'type': 'tool/result', 'payload': {'artifact_id': 'artifact-1',
                           'sha256': digest, 'detail_in_artifact': True, 'action_seq': 1, 'status': result['status']}}]}
            stop = {'contract': 'script_resource_stop.v1', 'stop_confirmed': True,
                'worker_active': False, 'browser_closed': True, 'mode': 'same_process' if healthy else 'terminated_attempt',
                'scout_process_generation': 'gen-1', 'process_started_at': 100, 'reason_code': 'web_lane_stopped'}
            if not healthy:
                stop['process_tree_stop'] = {'contract': 'worker_process_tree.v1', 'inspection_complete': True,
                    'process_tree_stopped': True, 'worker_pid': 123, 'processes': [{'pid': 123, 'created_at': 10.0}],
                    'process_group': 123, 'observed_at': 100.0}
            proof = {**terminal, 'resource_stop': stop}
            expiry = '2026-12-03T07:12:29.488853+00:00'
            lease = {'run_id': name, 'session_id': identity['session_id'], 'case_id': 'debug', 'sn': 'web-node', 'expires_at': expiry}
            with session_scope() as db:
                payload = {'run_id': name, 'task_id': name, 'owner_user_id': 'owner', 'project_id': 'project',
                    'execution_kind': kind, 'status': 'running' if healthy else 'done',
                    'cases': [{'case_id': 'debug', 'sn': 'web-node', 'status': initial['status'], 'reason_code': initial['reason_code'],
                        'session_id': identity['session_id'], 'attempt_id': identity['attempt_id'], 'record_source': 'scout',
                        'summary_version': initial['summary_version']}],
                    **({} if healthy else {'finished_at': '2026-12-03T08:00:00Z'})}
                db.add(AppRegressionRun(run_id=name, owner_user_id='owner', status=payload['status'],
                    finished_at='' if healthy else payload['finished_at'], payload=payload))
                db.add(ScoutRecord(**{k: identity[k] for k in ('task_id', 'session_id', 'attempt_id', 'owner_user_id', 'node_id', 'sn', 'case_id')},
                    status=initial['status'], summary_version=initial['summary_version'], summary=initial,
                    payload={**identity, 'execution_kind': kind}, context={'project_id': 'project'}, updated_at='2026-12-03T08:00:00Z'))
                db.add(PoolAccount(id=name + '-account', project_id='project', env='test', lease=lease))
            assert lease_expired(lease) and lease_display(lease)['status'] == 'expired'
            assert lease_blocks_other_holder(lease, run_id='another-run')

            def request(row, capability, params=None, **kwargs):
                if capability == 'record.artifact':
                    offset, length = params['offset'], params['length']
                    chunk = raw[offset:offset + length]
                    return {'artifact_id': 'artifact-1', 'offset': offset, 'total_size': len(raw),
                        'mime_type': 'application/json', 'sha256': digest, 'bytes_read': len(chunk),
                        'data_base64': base64.b64encode(chunk).decode(), 'eof': offset + len(chunk) == len(raw)}
                return deepcopy({'record.status': terminal, 'record.resource_status': proof, 'record.events': page}[capability])

            def control(node, capability, params, **kwargs):
                return deepcopy(initial if capability == 'record.status' and healthy else terminal)

            node = SimpleNamespace(node_id='node', owner_user_id='owner', alive=True, send=True)
            with patch.object(evidence, '_request', side_effect=request), patch.object(proxy, '_request', side_effect=request), \
                 patch.object(debug_cases, 'get_registry', return_value=SimpleNamespace(get_node=lambda _: node)), \
                 patch.object(debug_cases, '_call', side_effect=control):
                with execution_user('foreign'):
                    try:
                        debug_cases._close(records.get(identity['session_id'], 'owner'))
                    except PermissionError:
                        pass
                    else:
                        raise AssertionError('cross-owner close accepted')
                    try:
                        resolution.reconcile_task_resources(name, review_unknown=True)
                    except ValueError as exc:
                        assert str(exc) == 'task_not_found'
                    else:
                        raise AssertionError('cross-owner reconciliation accepted')
                with execution_user('owner'):
                    public = _public_account(accounts.get_account('project', name + '-account'), {})
                    assert public['state'] == 'occupied' and public['lease']['expired'] and public['lease_remaining_sec'] < 0
                    if name == 'timeout':
                        release = resolution.settlement.commit
                        def rollback(*args, **kwargs):
                            release(*args, **kwargs)
                            raise ValueError('fixture_rollback')
                        with patch.object(resolution.settlement, 'commit', side_effect=rollback):
                            try:
                                resolution.reconcile_task_resources(name)
                            except ValueError as exc:
                                assert str(exc) == 'fixture_rollback'
                            else:
                                raise AssertionError('release rollback not exercised')
                        assert accounts.get_account('project', name + '-account')['lease']
                        with session_scope() as db:
                            assert db.query(ResourceAllocationLog).filter_by(run_id=name, action='lease_release').count() == 0
                    if unknown:
                        blocked = debug_cases.control(identity['session_id'], 'close', {})
                        assert blocked['blocking_code'] == 'recovery_write_outcome_unknown', blocked
                        assert accounts.get_account('project', name + '-account')['lease']
                        closed = debug_cases.control(identity['session_id'], 'close', {'review_unknown': True})
                    elif healthy:
                        closed = debug_cases.control(identity['session_id'], 'close', {})
                    else:
                        resolution.repair_terminal_resources()
                        if name == 'formal':
                            resolution.reconcile_task_resources(name)
                            closed = {'state': 'closed', 'stop_confirmed': records.stop_evidence_confirmed(records.get(identity['session_id'])),
                                'lease_released': debug_cases._leases_released(name, identity['session_id'], 'owner')}
                        else:
                            closed = debug_cases.control(identity['session_id'], 'close', {})
                    assert closed['state'] == 'closed' and closed['stop_confirmed'] and closed['lease_released'], closed
                    assert accounts.get_account('project', name + '-account')['lease'] == {}
                    public = _public_account(accounts.get_account('project', name + '-account'), {})
                    assert public['state'] == 'free' and public['lease']['status'] == 'free'
                    if name == 'formal':
                        resolution.reconcile_task_resources(name)
                    else:
                        assert debug_cases.control(identity['session_id'], 'close', {'review_unknown': unknown})['lease_released']
                    with session_scope() as db:
                        logs = db.query(ResourceAllocationLog).filter_by(run_id=name, action='lease_release').all()
                        assert len(logs) == 1 and logs[0].detail_json['actor'] == 'owner'
                        if not healthy:
                            run = db.get(AppRegressionRun, name)
                            assert run.payload['cases'][0]['reason_code'] == 'script_timeout'
                    bad = deepcopy(page); bad['items'][2]['payload']['sha256'] = '0' * 64
                    with patch.object(evidence, '_request', return_value=bad):
                        try:
                            evidence.audit_writes(records.get(identity['session_id']), review_unknown=True)
                        except ValueError as exc:
                            assert str(exc) == 'recovery_write_evidence_required'
                        else:
                            raise AssertionError('artifact digest mismatch accepted')
            print(f'PASS: {name}: account free, one atomic lease_release, repeated close idempotent, foreign owner denied, oversized audit and zero-action wait supported')
        from mino_nexus.loop import lease_reaper
        from mino_nexus.casework import run_store
        from datetime import datetime, timezone
        now = 1800000000.0
        expired = datetime.fromtimestamp(now - 600, timezone.utc).isoformat()
        renewed = datetime.fromtimestamp(now + 600, timezone.utc).isoformat()
        for name, live, safe, expiry in [('reap-safe', False, True, expired),
                ('reap-live', True, True, expired), ('reap-unproven', False, False, expired),
                ('reap-renewed', False, True, renewed)]:
            payload = {'run_id': name, 'task_id': name, 'owner_user_id': 'owner',
                'project_id': 'project', 'status': 'running' if live else 'done', 'cases': [],
                **({} if live else {'finished_at': '2026-12-03T08:00:00Z'})}
            summary = {'status': 'cancelled', 'sealed': True, 'summary_version': 1,
                'execution_started': 'no' if safe else 'yes', 'last_event_seq': 0}
            with session_scope() as db:
                db.add(AppRegressionRun(run_id=name, owner_user_id='owner', status=payload['status'],
                    finished_at=payload.get('finished_at', ''), payload=payload))
                db.add(ScoutRecord(session_id=name + '-session', attempt_id=name + '-attempt',
                    task_id=name, owner_user_id='owner', node_id='node', sn='fixture', case_id='fixture',
                    status='cancelled', summary_version=1, summary=summary, payload={'platform': 'android'},
                    context={'project_id': 'project'}, updated_at='2026-12-03T08:00:00Z'))
                db.add(PoolAccount(id=name + '-account', project_id='project', env='test',
                    lease={'run_id': name, 'expires_at': expiry}))
        with session_scope() as db:
            db.add(PoolAccount(id='reap-orphan-account', project_id='project', env='test',
                lease={'run_id': 'missing-run', 'expires_at': expired}))
        with execution_user('owner'):
            for name, actor, code, cutoff in [('reap-safe', 'foreign', 'task_not_found', None),
                    ('reap-live', 'owner', 'task_still_running', None),
                    ('reap-unproven', 'owner', 'stop_evidence_required', None),
                    ('reap-renewed', 'owner', 'lease_renewed', now - 300)]:
                try:
                    lease_reaper.force_release_task_resources(name, actor=actor, reason='fixture release',
                        expected_expiry_cutoff=cutoff)
                except ValueError as exc:
                    assert str(exc) == code, (name, str(exc))
                else:
                    raise AssertionError((name, 'unexpected release'))
            result = lease_reaper.reap_expired_account_leases(now=now)
            assert [item['task_id'] for item in result] == ['reap-safe'], result
            assert not accounts.get_account('project', 'reap-safe-account')['lease']
            for name in ['reap-live', 'reap-unproven', 'reap-renewed', 'reap-orphan']:
                assert accounts.get_account('project', name + '-account')['lease'], name
            assert not lease_reaper.reap_expired_account_leases(now=now)
            again = lease_reaper.force_release_task_resources('reap-safe', actor='owner', reason='fixture repeat')
            assert again['already_released']
            with session_scope() as db:
                assert db.query(ResourceAllocationLog).filter_by(run_id='reap-safe', action='lease_release').count() == 1
        print('PASS: expiry reaper preserves live/unproven/orphan/renewed holders; owner and transactional expiry gates; one idempotent release')
        print('Offline Nexus/Scout stub only; no production deployment or business-test PASS claim.')


if __name__ == '__main__':
    main()
