"""Disposable recovery contracts; never operates devices or the real database."""
import os
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def reject(fn, reason):
    try:
        fn()
    except ValueError as exc:
        assert str(exc) == reason, str(exc)
    else:
        raise AssertionError(reason)


def main():
    with tempfile.TemporaryDirectory(prefix='mino-debug-recovery-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.resources import scout_record_store as records
        from mino_nexus.loop import scout_stop_evidence as evidence
        from mino_nexus.loop.scout_resource_resolution import reconcile_task_resources
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.models.scout_record import ScoutRecord
        from mino_nexus.models.execution_resource import ExecutionResource
        from mino_nexus.models.resource_ops import DeviceResourceLease
        from mino_nexus.models.pool_account import PoolAccount
        from mino_nexus.models.device_reservation import DeviceReservation
        from mino_nexus.records.write_state import protected
        identity = dict(task_id='task', run_id='task', session_id='attempt', attempt_id='attempt',
                        owner_user_id='owner', node_id='node', sn='web-node', case_id='case', platform='web', script_path='case.py')
        summary = {**identity, 'status': 'blocked', 'state': 'interrupted', 'sealed': True,
                   'summary_version': 2, 'execution_started': 'unknown', 'execution_stopped': False,
                   'browser_closed': False, 'resource_isolated': True, 'scout_process_generation': 'old',
                   'reason_code': 'scout_restarted', 'last_event_seq': 2}
        page = {'sealed': True, 'high_watermark': 2, 'next_seq': 2, 'has_more': False,
                'items': [{'seq': 1, 'type': 'tool/call', 'payload': {'effect_class': 'write', 'action_seq': 1}},
                          {'seq': 2, 'type': 'tool/result', 'payload': {'action_seq': 1, 'status': 'pass', 'data': {}}}]}
        proof = {**summary, 'resource_stop': {'contract': 'script_resource_stop.v1', 'stop_confirmed': True,
                 'worker_active': False, 'browser_closed': True, 'mode': 'retired_generation',
                 'scout_process_generation': 'new', 'process_started_at': 100,
                 'reason_code': 'web_lane_stopped'}}
        if '--terminated-attempt' in sys.argv:
            proof['resource_stop'].update(mode='terminated_attempt', scout_process_generation='old',
                process_tree_stop={'contract': 'worker_process_tree.v1', 'inspection_complete': True,
                'process_tree_stopped': True, 'worker_pid': 123, 'processes': [
                {'pid': 123, 'created_at': 10.0}, {'pid': 124, 'created_at': 11.0}],
                'process_group': 123, 'observed_at': 100.0})
        with execution_user('owner'):
            with session_scope() as db:
                db.add(AppRegressionRun(run_id='task', owner_user_id='owner', status='done', finished_at='2026-11-26T00:00:00Z',
                    payload={'run_id': 'task', 'task_id': 'task', 'owner_user_id': 'owner', 'status': 'done',
                             'finished_at': '2026-11-26T00:00:00Z', 'project_id': 'project', 'reason_code': 'scout_restarted',
                             'cases': [{'case_id': 'case', 'status': 'blocked', 'reason_code': 'scout_restarted'}]}))
                db.add(ScoutRecord(**{k: identity[k] for k in ('task_id','session_id','attempt_id','owner_user_id','node_id','sn','case_id')},
                    status='blocked', summary_version=2, cancel_requested=False, payload={**identity, 'execution_kind': 'debug'},
                    summary={**summary, 'sealed': False, 'summary_version': 2},
                    context={'project_id': 'project', 'resource_request': {'attempt_id': 'attempt', 'resource_epochs': {'device:web-node:task': 1}}}, updated_at='2026-11-26T00:00:00Z'))
                db.add(ExecutionResource(resource_key='device:web-node:task', project_id='project', owner_user_id='owner',
                    run_id='task', execution_unit_id='unit', attempt_id='attempt', sn='web-node', epoch=1, expires_at=0, state='isolated'))
                db.add(PoolAccount(id='account', project_id='project', lease={'run_id': 'attempt'}))
                db.add(DeviceReservation(resource_key='reserved', run_id='task'))
                db.add(DeviceResourceLease(sn='other-node', package_id='https://example.invalid', run_id='other-task', project_id='project'))
                db.add(DeviceResourceLease(sn='web-node', package_id='https://example.invalid', run_id='task', project_id='project'))
            records.request_cancel('task')
            row = records.get('attempt')
            assert row['cancel_requested'] and records.web_stop_recovery_candidate(row)
            assert protected('task')
            def request(row, capability, params=None, **kwargs):
                return deepcopy({'record.status': summary, 'record.resource_status': proof, 'record.events': page}[capability])
            with patch.object(evidence, '_request', side_effect=request):
                from mino_nexus.loop import debug_cases
                node = SimpleNamespace(node_id='node', owner_user_id='owner', alive=True, send=True)
                with patch.object(debug_cases, 'get_registry', return_value=SimpleNamespace(get_node=lambda _: node)), \
                     patch.object(debug_cases, '_owned_by_node_account', return_value=True), \
                     patch.object(debug_cases, '_scope', return_value=identity), \
                     patch.object(debug_cases, '_call', return_value=summary) as control, \
                     patch.object(debug_cases, '_close_state', side_effect=[{'state': 'stopping'}, {'state': 'closed'}]):
                    assert debug_cases._close(row)['state'] == 'closed'
                    assert control.call_args.args[1] == 'record.status'  # terminal-unsealed must not return early
                current, verified = evidence.fetch_stop_evidence(row)
                assert current['summary']['sealed']
                assert not records.web_stop_proof_valid(current, proof)
                assert records.web_stop_proof_valid(current, verified)
                for key in ['owner_user_id', 'attempt_id', 'sn']:
                    wrong = deepcopy(verified); wrong[key] = 'foreign'
                    assert not records.web_stop_proof_valid(current, wrong)
                wrong = deepcopy(verified); wrong['summary_version'] = 1
                assert not records.web_stop_proof_valid(current, wrong)
                wrong = deepcopy(verified); wrong['resource_stop']['worker_active'] = True
                assert not records.web_stop_proof_valid(current, wrong)
                bad = deepcopy(page); bad['items'] = bad['items'][:1]; bad['next_seq'] = 1; bad['has_more'] = True
                with patch.object(evidence, '_request', return_value=bad):
                    reject(lambda: evidence.audit_writes(current), 'recovery_write_evidence_incomplete')
                bad = deepcopy(page); bad['items'][1]['payload']['data'] = {'execution': {'execution_started': 'unknown'}}
                with patch.object(evidence, '_request', return_value=bad):
                    reject(lambda: evidence.audit_writes(current), 'recovery_write_outcome_unknown')
                bad = deepcopy(page); bad['items'][1]['payload']['data'] = {'reason_code': 'write_outcome_unknown'}
                with patch.object(evidence, '_request', return_value=bad):
                    reject(lambda: evidence.audit_writes(current), 'recovery_write_outcome_unknown')
                saved = records.save_resource_stop('attempt', verified)
                assert records.web_stop_recovery_candidate(saved)  # lost commit is recoverable
                result = reconcile_task_resources('task')
                assert not protected('task')
                with session_scope() as db:
                    doc = db.get(AppRegressionRun, "task").payload
                    assert doc["reason_code"] == "scout_restarted" and doc["cases"][0]["status"] == "blocked"
                    assert db.get(PoolAccount, "account").lease == {}
                    assert db.query(DeviceReservation).count() == 0
                    assert db.query(DeviceResourceLease).count() == 1
                    assert db.query(DeviceResourceLease).first().run_id == "other-task"
                    resource = db.get(ExecutionResource, 'device:web-node:task')
                    assert resource.state == 'released' and resource.epoch == 2
                assert records.stop_evidence_confirmed(records.get('attempt'))
                assert reconcile_task_resources('task') == result
            # A late unknown receipt must not be hidden by an earlier pass for the same write.
            late_row = deepcopy(current); late_row['summary']['last_event_seq'] = 3
            late_page = deepcopy(page); late_page.update(high_watermark=3, next_seq=3)
            late_page['items'].append({'seq': 3, 'type': 'tool/result', 'payload': {
                'action_seq': 1, 'status': 'blocked', 'data': {'execution': {'write_outcome': 'unknown'}}}})
            with patch.object(evidence, '_request', return_value=late_page):
                reject(lambda: evidence.audit_writes(late_row), 'recovery_write_outcome_unknown')
                assert evidence.audit_writes(late_row, review_unknown=True)['unknown_write_actions'] == 1
            # Byte-limited pages and local waits reproduce the original Scout ledger.
            wait_payload = {'capability_id': 'wait', 'executor_used': 'core', 'status': 'pass',
                            'data': {}, 'elapsed_ms': 600, 'error': '', 'reason_code': '', 'action_seq': 93}
            wait_row = deepcopy(current); wait_row['summary']['last_event_seq'] = 3
            wait_page = deepcopy(page); wait_page.update(high_watermark=3, next_seq=3)
            wait_page['items'].append({'seq': 3, 'type': 'tool/result', 'payload': wait_payload})
            def paged_request(row, capability, params=None, **kwargs):
                assert params['max_bytes'] == 1048576
                assert params['types'] == ['tool/call', 'tool/result']
                assert params['limit'] == 2000
                cursor = params['after_seq']
                items = wait_page['items'][cursor:cursor + 1]
                return {**wait_page, 'items': deepcopy(items), 'next_seq': cursor + 1, 'has_more': cursor + 1 < 3}
            with patch.object(evidence, '_request', side_effect=paged_request):
                assert evidence.audit_writes(wait_row)['open_write_actions'] == 0
            for field, value in [('capability_id', 'tap'), ('executor_used', 'web'), ('data', {'resource_isolated': True}),
                                 ('status', 'blocked'), ('elapsed_ms', True), ('error', 'unknown')]:
                invalid = deepcopy(wait_page); invalid['items'][2]['payload'][field] = value
                with patch.object(evidence, '_request', return_value=invalid):
                    reject(lambda: evidence.audit_writes(wait_row, review_unknown=True), 'recovery_write_evidence_required')
            changed_wait_row = deepcopy(wait_row); changed_wait_row['summary']['last_event_seq'] = 4
            changed_wait = deepcopy(wait_page); changed_wait.update(high_watermark=4, next_seq=4)
            changed_wait['items'].append({'seq': 4, 'type': 'tool/result', 'payload': {**wait_payload, 'capability_id': 'tap'}})
            with patch.object(evidence, '_request', return_value=changed_wait):
                reject(lambda: evidence.audit_writes(changed_wait_row, review_unknown=True), 'recovery_write_evidence_required')
            # Real Scout checkout/OTP/observe results share a sequence with writes.
            # None may discharge an open device action, even when successful.
            auxiliary = [
                {'capability_id': 'checkout', 'executor_used': 'scout', 'action_seq': 0, 'data': {}},
                {'capability_id': 'wait', 'executor_used': 'core', 'action_seq': 1, 'data': {}},
                {'capability_id': 'otp', 'executor_used': 'core', 'action_seq': 1, 'data': {'matched': True}},
                {'capability_id': 'control_observe', 'executor_used': 'playwright', 'action_seq': 1, 'data': {'nodes': []}},
            ]
            for payload in auxiliary:
                aux_row = deepcopy(current); aux_row['summary']['last_event_seq'] = 2
                aux_page = deepcopy(page)
                aux_page['items'][1] = {'seq': 2, 'type': 'tool/result', 'payload': {
                    **payload, 'status': 'pass', 'error': '', 'reason_code': '', 'elapsed_ms': 0, 'source_hash': 'fixture'}}
                with patch.object(evidence, '_request', return_value=aux_page):
                    reject(lambda: evidence.audit_writes(aux_row), 'recovery_write_outcome_unknown')
                    audited = evidence.audit_writes(aux_row, review_unknown=True)
                    assert audited['open_write_actions'] == 1 and audited['unknown_write_actions'] == 1
                bad = deepcopy(aux_page); bad['items'][1]['payload']['data']['execution_control'] = {'stop_run': True}
                with patch.object(evidence, '_request', return_value=bad):
                    reject(lambda: evidence.audit_writes(aux_row, review_unknown=True), 'recovery_write_evidence_required')
            # A timed-out mailbox receipt borrows the previous action number.
            failed_otp = deepcopy(aux_page)
            failed_otp['items'][1]['payload'].update(capability_id='otp', executor_used='core',
                status='blocked', error='otp_mail_not_received', reason_code='otp_environment_unavailable',
                data={'source': 'gmail', 'matched': 0, 'reason_code': 'otp_environment_unavailable'})
            with patch.object(evidence, '_request', return_value=failed_otp):
                reject(lambda: evidence.audit_writes(aux_row), 'recovery_write_outcome_unknown')
                audited = evidence.audit_writes(aux_row, review_unknown=True)
                assert audited['open_write_actions'] == 1 and audited['unknown_write_actions'] == 1
            for field, value in [('executor_used', 'playwright'), ('status', 'running'),
                                 ('error', None), ('reason_code', ''), ('effect_class', 'write'),
                                 ('data', {'resource_isolated': True})]:
                invalid = deepcopy(failed_otp); invalid['items'][1]['payload'][field] = value
                with patch.object(evidence, '_request', return_value=invalid):
                    reject(lambda: evidence.audit_writes(aux_row, review_unknown=True), 'recovery_write_evidence_required')
            for index in (0, 1):
                invalid = deepcopy(page); invalid['items'][index]['payload']['detail_in_artifact'] = True
                with patch.object(evidence, '_request', return_value=invalid):
                    reject(lambda: evidence.audit_writes(current, review_unknown=True), 'recovery_write_evidence_required')
            malformed = deepcopy(page); malformed['items'][1]['payload']['action_seq'] = []
            with patch.object(evidence, '_request', return_value=malformed):
                reject(lambda: evidence.audit_writes(current, review_unknown=True), 'recovery_write_evidence_required')
            malformed = deepcopy(page); malformed['items'][0]['seq'] = True
            with patch.object(evidence, '_request', return_value=malformed):
                reject(lambda: evidence.audit_writes(current), 'recovery_write_evidence_incomplete')
            wrong = deepcopy(verified); wrong['resource_stop']['process_started_at'] = float('nan')
            assert not records.web_stop_proof_valid(current, wrong)
            wrong = deepcopy(verified); wrong['resource_stop']['mode'] = []
            assert not records.web_stop_proof_valid(current, wrong)

            review_identity = {**identity, 'task_id': 'review-task', 'run_id': 'review-task',
                               'session_id': 'review-attempt', 'attempt_id': 'review-attempt'}
            review_summary = {**summary, **review_identity}
            review_proof = {**deepcopy(proof), **review_identity}
            if '--terminated-attempt' in sys.argv:
                review_proof['resource_stop'].update(mode='terminated_attempt', scout_process_generation='old',
                    process_tree_stop={'contract': 'worker_process_tree.v1', 'inspection_complete': True,
                    'process_tree_stopped': True, 'worker_pid': 123, 'processes': [
                    {'pid': 123, 'created_at': 10.0}, {'pid': 124, 'created_at': 11.0}],
                    'process_group': 123, 'observed_at': 100.0})
            review_page = deepcopy(page)
            review_page['items'][1]['payload'].update(status='blocked', reason_code='write_outcome_unknown')
            with session_scope() as db:
                db.add(AppRegressionRun(run_id='review-task', owner_user_id='owner', status='cancelled',
                    finished_at='2026-11-26T00:00:00Z', payload={'run_id': 'review-task', 'task_id': 'review-task',
                    'owner_user_id': 'owner', 'status': 'cancelled', 'finished_at': '2026-11-26T00:00:00Z',
                    'project_id': 'project', 'reason_code': 'write_outcome_unknown', 'write_safety': {
                    'scout:review-attempt': {'state': 'isolated', 'attempt_id': 'review-attempt',
                    'sn': 'web-node', 'stop_confirmed': False, 'reason_code': 'write_outcome_unknown'}},
                    'cases': [{'case_id': 'case', 'status': 'blocked', 'reason_code': 'write_outcome_unknown'}]}))
                db.add(ScoutRecord(**{k: review_identity[k] for k in ('task_id','session_id','attempt_id','owner_user_id','node_id','sn','case_id')},
                    status='blocked', summary_version=2, cancel_requested=True, payload={**review_identity, 'execution_kind': 'debug'},
                    summary=review_summary, context={'project_id': 'project', 'resource_request': {
                    'attempt_id': 'review-attempt', 'resource_epochs': {'device:web-node:review-task': 1}}}, updated_at='2026-11-26T00:00:00Z'))
                db.add(ExecutionResource(resource_key='device:web-node:review-task', project_id='project', owner_user_id='owner',
                    run_id='review-task', execution_unit_id='unit', attempt_id='review-attempt', sn='web-node', epoch=1, expires_at=0, state='isolated'))
                db.add(PoolAccount(id='review-account', project_id='project', lease={'run_id': 'review-attempt'}))
                db.add(DeviceResourceLease(sn='web-node', package_id='https://example.invalid', run_id='review-task', project_id='project'))
            def review_request(row, capability, params=None, **kwargs):
                # The synchronous Scout proxy must run off the HTTP event-loop thread.
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    pass
                else:
                    raise AssertionError('synchronous Scout proxy called on an active event loop')
                from mino_nexus.platform.identity import require_user_id
                assert require_user_id() == 'owner'
                return deepcopy({'record.status': review_summary, 'record.resource_status': review_proof, 'record.events': review_page}[capability])
            from mino_nexus.casework.run_write_safety import confirm_baseline, recover_stopped
            from mino_nexus.casework.run_safety_status import status as safety_status
            import asyncio
            with patch.object(evidence, '_request', side_effect=review_request):
                assert safety_status('review-task')['baseline_review_available']
                assert protected('review-task')
                reject(lambda: reconcile_task_resources('review-task'), 'recovery_write_outcome_unknown')
                reject(lambda: asyncio.run(recover_stopped('review-task')), 'recovery_write_outcome_unknown')
                row, reviewed_proof = evidence.fetch_stop_evidence(records.get('review-attempt'), review_unknown=True)
                assert reviewed_proof['retirement_write_audit']['unknown_write_actions'] == 1
                assert records.web_stop_proof_valid(row, reviewed_proof)
                without_cancel = deepcopy(row); without_cancel['cancel_requested'] = False
                assert records.web_stop_recovery_candidate(without_cancel)
                original_summary = deepcopy(row['summary'])
                for key in ('task_id', 'session_id', 'attempt_id', 'owner_user_id', 'node_id', 'sn', 'case_id'):
                    wrong = deepcopy(reviewed_proof); wrong[key] = 'foreign'
                    assert not records.web_stop_proof_valid(row, wrong), key
                for key, value in [('stop_confirmed', False), ('browser_closed', False),
                                   ('worker_active', True), ('scout_process_generation', 'old' if reviewed_proof['resource_stop']['mode'] == 'retired_generation' else 'new'),
                                   ('process_started_at', True)]:
                    wrong = deepcopy(reviewed_proof); wrong['resource_stop'][key] = value
                    assert not records.web_stop_proof_valid(row, wrong), key
                if reviewed_proof['resource_stop']['mode'] == 'terminated_attempt':
                    tree = reviewed_proof['resource_stop']['process_tree_stop']
                    invalid_trees = [None, {}, {**tree, 'contract': 'wrong'}, {**tree, 'windows_job_stopped': False},
                        {**tree, 'inspection_complete': False}, {**tree, 'process_tree_stopped': False},
                        {**tree, 'worker_pid': True}, {**tree, 'worker_pid': 999},
                        {**tree, 'processes': []}, {**tree, 'processes': [tree['processes'][0]] * 2},
                        {**tree, 'processes': [{'pid': True, 'created_at': 1.0}]},
                        {**tree, 'processes': [{'pid': 123, 'created_at': float('inf')}]},
                        {**tree, 'processes': [{'pid': 123, 'created_at': 0}]},
                        {**tree, 'processes': [{'pid': 123, 'created_at': True}]},
                        {**tree, 'process_group': True}, {**tree, 'process_group': 0}, {**tree, 'process_group': 999},
                        {**tree, 'observed_at': float('nan')}, {**tree, 'observed_at': -1},
                        {**tree, 'observed_at': True}, {**tree, 'observed_at': 10 ** 400},
                        {**tree, 'processes': [{'pid': 123, 'created_at': 10 ** 400}]}]
                    missing_group = deepcopy(tree); missing_group.pop('process_group')
                    invalid_trees.append(missing_group)
                    for invalid in invalid_trees:
                        wrong = deepcopy(reviewed_proof); wrong['resource_stop']['process_tree_stop'] = invalid
                        assert not records.web_stop_proof_valid(row, wrong), invalid
                    valid = deepcopy(reviewed_proof); valid['resource_stop']['process_tree_stop']['process_group'] = None
                    assert records.web_stop_proof_valid(row, valid)
                    # Even with an old valid receipt saved, recovery must fetch a fresh
                    # RPC: a now-unconfirmed tree cannot release an expired lease.
                    records.save_resource_stop(row['session_id'], reviewed_proof)
                    review_proof['resource_stop']['process_tree_stop']['process_tree_stopped'] = False
                    reject(lambda: asyncio.run(confirm_baseline('review-task')), 'stop_evidence_required')
                    review_proof['resource_stop']['process_tree_stop']['process_tree_stopped'] = True
                    assert protected('review-task')
                # An open write has no receipt; explicit review retains that unknown,
                # while automatic reconciliation and debug.close remain blocked.
                open_page = deepcopy(review_page)
                open_page['items'][1] = {'seq': 2, 'type': 'run/finished', 'payload': {}}
                with patch.object(evidence, '_request', return_value=open_page):
                    reject(lambda: evidence.audit_writes(row), 'recovery_write_outcome_unknown')
                    audit = evidence.audit_writes(row, review_unknown=True)
                    assert audit['open_write_actions'] == audit['unknown_write_actions'] == 1
                    open_proof = deepcopy(reviewed_proof); open_proof['retirement_write_audit'] = audit
                    assert records.web_stop_proof_valid(row, open_proof)
                    open_proof['retirement_write_audit'].update(contract='sealed_write_audit.v1')
                    assert not records.web_stop_proof_valid(row, open_proof)
                from mino_nexus.loop import debug_cases
                node = SimpleNamespace(node_id='node', owner_user_id='owner', alive=True, send=True)
                with patch.object(debug_cases, 'get_registry', return_value=SimpleNamespace(get_node=lambda _: node)), \
                     patch.object(debug_cases, '_owned_by_node_account', return_value=True), \
                     patch.object(debug_cases, '_scope', return_value=review_identity), \
                     patch.object(debug_cases, '_call', return_value=review_summary), \
                     patch('mino_nexus.loop.scout_record_tasks.project'):
                    closed = debug_cases._close(row)
                    assert closed['state'] == 'stopping'
                    assert closed['blocking_code'] == 'recovery_write_outcome_unknown'
                    assert '租约' in closed['recovery_guidance'] or '不自动重放' in closed['recovery_guidance']
                with patch.object(debug_cases, 'get_registry', return_value=SimpleNamespace(get_node=lambda _: node)), \
                     patch.object(debug_cases, '_owned_by_node_account', return_value=True), \
                     patch.object(debug_cases, '_scope', return_value=review_identity), \
                     patch.object(debug_cases, '_call', side_effect=debug_cases.DebugCallError('debug_transport_timeout')), \
                     patch('mino_nexus.loop.scout_record_tasks.project'):
                    assert debug_cases._close(row)['blocking_code'] == 'debug_transport_timeout'
                assert protected('review-task')
                wrong = deepcopy(reviewed_proof); wrong['retirement_write_audit']['reviewed_by'] = 'other'
                assert not records.web_stop_proof_valid(row, wrong)
                wrong = deepcopy(reviewed_proof); wrong['resource_stop']['mode'] = 'same_process'
                assert not records.web_stop_proof_valid(row, wrong)
                review_proof['resource_stop']['worker_active'] = True
                reject(lambda: asyncio.run(confirm_baseline('review-task')), 'stop_evidence_required')
                review_proof['resource_stop']['worker_active'] = False
                with session_scope() as db:
                    db.get(ExecutionResource, 'device:web-node:review-task').epoch = 2
                reject(lambda: asyncio.run(confirm_baseline('review-task')), 'resource_resolution_conflict')
                with session_scope() as db:
                    assert db.get(PoolAccount, 'review-account').lease == {'run_id': 'review-attempt'}
                    assert db.get(ExecutionResource, 'device:web-node:review-task').state == 'isolated'
                    db.get(ExecutionResource, 'device:web-node:review-task').epoch = 1
                from mino_nexus.contract.ownership import bind_user, reset_user
                token = bind_user('other')
                try:
                    reject(lambda: asyncio.run(confirm_baseline('review-task')), 'task_not_found')
                finally:
                    reset_user(token)
                result = asyncio.run(confirm_baseline('review-task'))
                assert result['isolation_exit']['committed'] and not result['isolation_exit']['resource_reset_verified']
                assert result['resource_resolution']['verification_kind'] == 'retired_web_lane_review'
                assert result['resource_resolution']['automatic_replay_allowed'] is False
                assert not protected('review-task')
                assert asyncio.run(confirm_baseline('review-task')) == result
                with session_scope() as db:
                    run = db.get(AppRegressionRun, 'review-task')
                    assert run.status == 'cancelled' and run.payload['reason_code'] == 'write_outcome_unknown'
                    assert run.payload['cases'][0]['status'] == 'blocked'
                    assert db.get(ScoutRecord, 'review-attempt').summary == original_summary
                    assert db.get(PoolAccount, 'review-account').lease == {}
                    resource = db.get(ExecutionResource, 'device:web-node:review-task')
                    assert resource.state == 'released' and resource.epoch == 2
                    assert db.query(DeviceResourceLease).count() == 1
                    assert db.query(DeviceResourceLease).first().run_id == 'other-task'
            # One stopped worker and one later sealed admission rejection share a
            # batch. Neither an expired lease nor execution_started=no alone proves stop.
            batch_worker = {**identity, 'task_id': 'batch-task', 'run_id': 'batch-task',
                            'session_id': 'batch-worker', 'attempt_id': 'batch-worker'}
            batch_admission = {**batch_worker, 'session_id': 'batch-admission',
                               'attempt_id': 'batch-admission', 'case_id': 'later-case'}
            batch_summary = {**summary, **batch_worker, 'started_at': '2026-11-26T00:00:00Z'}
            admission_summary = {**batch_admission, 'status': 'blocked', 'state': 'completed',
                                 'sealed': True, 'summary_version': 1, 'execution_started': 'no',
                                 'failure_stage': 'admission', 'started_at': None,
                                 'resource_isolated': False, 'reason_code': 'resource_lease_expired', 'last_event_seq': 2}
            batch_proof = {**deepcopy(proof), **batch_summary}
            batch_doc = {'run_id': 'batch-task', 'task_id': 'batch-task', 'owner_user_id': 'owner',
                         'status': 'cancelled', 'finished_at': '2026-11-26T00:00:01Z',
                         'project_id': 'project', 'reason_code': 'write_outcome_unknown',
                         'cases': [{'case_id': 'case', 'status': 'blocked', 'reason_code': 'write_outcome_unknown'},
                                   {'case_id': 'later-case', 'status': 'blocked', 'reason_code': 'resource_lease_expired'}]}
            batch_keys = ['device:web-node:batch-worker', 'device:web-node:batch-admission']
            with session_scope() as db:
                db.add(AppRegressionRun(run_id='batch-task', owner_user_id='owner', status='cancelled',
                                        finished_at=batch_doc['finished_at'], payload=deepcopy(batch_doc)))
                for ident, sealed, key in zip((batch_worker, batch_admission),
                                              (batch_summary, admission_summary), batch_keys):
                    db.add(ScoutRecord(**{k: ident[k] for k in ('task_id', 'session_id', 'attempt_id',
                        'owner_user_id', 'node_id', 'sn', 'case_id')}, status='blocked',
                        summary_version=sealed['summary_version'], cancel_requested=True,
                        payload=deepcopy(ident), summary=deepcopy(sealed), context={'project_id': 'project',
                        'resource_request': {'attempt_id': ident['attempt_id'], 'resource_epochs': {key: 1}}},
                        updated_at=batch_doc['finished_at']))
                    db.add(ExecutionResource(resource_key=key, project_id='project', owner_user_id='owner',
                        run_id='batch-task', execution_unit_id=ident['attempt_id'], attempt_id=ident['attempt_id'],
                        sn='web-node', epoch=1, expires_at=0, state='isolated'))
                db.add(PoolAccount(id='batch-account', project_id='project', lease={'run_id': 'batch-admission'}))
                db.add(DeviceReservation(resource_key='batch-reserved', run_id='batch-task'))
                db.add(DeviceResourceLease(sn='web-node', package_id='https://batch.invalid',
                                          run_id='batch-task', project_id='project'))
            assert records.admission_without_execution(records.get('batch-admission'))
            for absent in ('started_at', 'resource_isolated'):
                incomplete = deepcopy(records.get('batch-admission')); incomplete['summary'].pop(absent)
                assert not records.admission_without_execution(incomplete)
            for field, value in [('sealed', False), ('execution_started', 'yes'),
                                 ('failure_stage', 'execution'), ('started_at', ''),
                                 ('resource_isolated', True)]:
                invalid = deepcopy(records.get('batch-admission')); invalid['summary'][field] = value
                assert not records.admission_without_execution(invalid), field
            invalid = deepcopy(records.get('batch-admission')); invalid['status'] = 'running'
            assert not records.admission_without_execution(invalid)
            batch_calls = []
            def batch_request(row, capability, params=None, **kwargs):
                batch_calls.append((row['attempt_id'], capability))
                if row['attempt_id'] == 'batch-worker':
                    return deepcopy({'record.status': batch_summary, 'record.resource_status': batch_proof,
                                     'record.events': review_page}[capability])
                assert row['attempt_id'] == 'batch-admission'
                if capability == 'record.status':
                    return deepcopy(row['summary'])
                if capability == 'record.resource_status':
                    return {**row['summary'], 'resource_stop': {'stop_confirmed': False}}
                if capability == 'record.events':
                    return deepcopy(page)
                raise ValueError('stop_evidence_required')
            from mino_nexus.loop.scout_resource_resolution import _commit
            with patch.object(evidence, '_request', side_effect=batch_request):
                for field, value in [('started_at', '2026-11-26T00:00:00Z'), ('resource_isolated', True)]:
                    with session_scope() as db:
                        db.get(ScoutRecord, 'batch-admission').summary = {**admission_summary, field: value}
                    reject(lambda: reconcile_task_resources('batch-task', review_unknown=True), 'stop_evidence_required')
                    # Commit independently enforces the same predicate even if a
                    # caller bypasses fetch or the sealed admission facts change.
                    reject(lambda: _commit('batch-task', 'owner', records.for_task('batch-task'), [],
                                           review_unknown=True), 'stop_evidence_required')
                    with session_scope() as db:
                        assert all(db.get(ExecutionResource, key).state == 'isolated' for key in batch_keys)
                        assert db.get(PoolAccount, 'batch-account').lease == {'run_id': 'batch-admission'}
                        assert db.query(DeviceReservation).filter_by(run_id='batch-task').count() == 1
                        assert db.query(DeviceResourceLease).filter_by(run_id='batch-task').count() == 1
                        assert not db.get(AppRegressionRun, 'batch-task').payload.get('resource_resolution')
                        db.get(ScoutRecord, 'batch-admission').summary = deepcopy(admission_summary)
                batch_calls.clear()
                restored = reconcile_task_resources('batch-task', review_unknown=True)
                assert all(attempt == 'batch-worker' for attempt, _ in batch_calls)
                assert ('batch-worker', 'record.resource_status') in batch_calls
                assert restored['resource_resolution']['automatic_replay_allowed'] is False
                assert len(restored['resource_resolution']['proofs']) == 1
                with session_scope() as db:
                    assert db.get(ScoutRecord, 'batch-worker').summary == batch_summary
                    assert db.get(ScoutRecord, 'batch-admission').summary == admission_summary
                    run = db.get(AppRegressionRun, 'batch-task')
                    assert run.status == 'cancelled' and run.payload['reason_code'] == batch_doc['reason_code']
                    assert [(c['status'], c['reason_code']) for c in run.payload['cases']] == [
                        (c['status'], c['reason_code']) for c in batch_doc['cases']]
                    assert all(db.get(ExecutionResource, key).state == 'released' and
                               db.get(ExecutionResource, key).epoch == 2 for key in batch_keys)
                    assert db.get(PoolAccount, 'batch-account').lease == {}
                    assert db.query(DeviceReservation).filter_by(run_id='batch-task').count() == 0
                    assert db.query(DeviceResourceLease).filter_by(run_id='batch-task').count() == 0
                batch_calls.clear()
                assert reconcile_task_resources('batch-task', review_unknown=True) == restored
                assert not batch_calls
            print('PASS: atomic interrupted-worker + admission-only batch recovery; no admission browser RPC; '
                  'started/isolated admission rejected by fetch and commit; rollback; frozen outcomes; idempotence')
            # Admission allocated a row, then the process crashed before any
            # ScoutRecord existed. Only the untouched-case + no-unresolved-write
            # proof may release that exact unit; a started case still conflicts.
            from mino_nexus.loop.scout_resource_resolution import _commit, _never_dispatched
            untouched = {'case_id': 'untouched', 'execution_unit_id': 'unit-untouched', 'status': 'fail',
                         'execution_started': None, 'failure_stage': None, 'attempt_id': None,
                         'session_id': None, 'started_at': None, 'finished_at': None, 'sealed': None}
            other_record = SimpleNamespace(attempt_id='other', context={'resource_request': {
                'attempt_id': 'other', 'execution_unit_id': 'unit-other'}})
            orphan = SimpleNamespace(execution_unit_id='unit-untouched', attempt_id='attempt-untouched',
                                     sn='web-node', resource_key='device:web-node:lock-task')
            lock_doc = {'run_id': 'lock-task', 'task_id': 'lock-task', 'owner_user_id': 'owner',
                        'status': 'cancelled', 'finished_at': '2026-11-26T00:00:02Z', 'project_id': 'project',
                        'cases': [deepcopy(untouched)]}
            assert _never_dispatched(orphan, [other_record], lock_doc)
            for field, value in [('status', 'running'), ('attempt_id', 'attempt-untouched'),
                                 ('started_at', '2026-11-26T00:00:00Z'), ('execution_started', 'yes'),
                                 ('failure_stage', 'execution')]:
                changed_case = {**untouched, field: value}
                assert not _never_dispatched(orphan, [other_record], {**lock_doc, 'cases': [changed_case]}), field
            assert not _never_dispatched(orphan, [SimpleNamespace(attempt_id='attempt-untouched', context={})], lock_doc)
            assert not _never_dispatched(orphan, [other_record], {**lock_doc, 'write_safety': {
                'blank': {'state': 'isolated', 'sn': ''}}})
            recorded = {**identity, 'task_id': 'lock-task', 'run_id': 'lock-task',
                        'session_id': 'lock-recorded', 'attempt_id': 'lock-recorded', 'case_id': 'recorded'}
            recorded_summary = {**summary, **recorded, 'status': 'blocked', 'state': 'completed',
                                'sealed': True, 'summary_version': 1, 'execution_started': 'no',
                                'failure_stage': 'admission', 'started_at': None,
                                'resource_isolated': False, 'reason_code': 'resource_lease_expired',
                                'last_event_seq': 2}
            lock_doc['cases'].append({'case_id': 'recorded', 'execution_unit_id': 'unit-recorded',
                                      'status': 'blocked', 'execution_started': 'no',
                                      'failure_stage': 'admission', 'attempt_id': None,
                                      'session_id': None, 'started_at': None, 'finished_at': None,
                                      'sealed': None})
            with session_scope() as db:
                db.add(AppRegressionRun(run_id='lock-task', owner_user_id='owner', status='cancelled',
                                        finished_at=lock_doc['finished_at'], payload=deepcopy(lock_doc)))
                db.add(ScoutRecord(**{k: recorded[k] for k in ('task_id', 'session_id', 'attempt_id',
                    'owner_user_id', 'node_id', 'sn', 'case_id')}, status='blocked', summary_version=1,
                    cancel_requested=True, payload=deepcopy(recorded), summary=deepcopy(recorded_summary),
                    context={'project_id': 'project', 'resource_request': {'attempt_id': 'lock-recorded',
                        'execution_unit_id': 'unit-recorded', 'resource_epochs': {
                            'device:web-node:lock-recorded': 1}}}, updated_at=lock_doc['finished_at']))
                db.add(ExecutionResource(resource_key='device:web-node:lock-recorded', project_id='project',
                    owner_user_id='owner', run_id='lock-task', execution_unit_id='unit-recorded',
                    attempt_id='lock-recorded', sn='web-node', epoch=1, expires_at=0, state='isolated'))
                db.add(ExecutionResource(resource_key='device:web-node:lock-task', project_id='project',
                    owner_user_id='owner', run_id='lock-task', execution_unit_id='unit-untouched',
                    attempt_id='attempt-untouched', sn='web-node', epoch=1, expires_at=0, state='isolated'))
            released = _commit('lock-task', 'owner', records.for_task('lock-task'), [])
            assert [item['attempt_id'] for item in released['resource_resolution'][
                'never_dispatched_resources']] == ['attempt-untouched']
            with session_scope() as db:
                assert db.get(ExecutionResource, 'device:web-node:lock-recorded').state == 'released'
                assert db.get(ExecutionResource, 'device:web-node:lock-task').state == 'released'
                assert db.get(AppRegressionRun, 'lock-task').payload['cases'][0]['status'] == 'fail'
            print('PASS: never-dispatched admission release is limited to untouched units with no Scout record '
                  'and no unresolved write; started units still conflict')
            from mino_nexus.casework.isolation_exit import commit_baseline_release
            physical_doc = {'run_id': 'physical-task', 'task_id': 'physical-task', 'owner_user_id': 'owner',
                            'status': 'cancelled', 'platform': 'android', 'write_safety': {
                            'action': {'state': 'isolated', 'sn': 'phone', 'action_ref': {'run_id': 'physical-task', 'step_idx': 1}}}}
            with session_scope() as db:
                db.add(AppRegressionRun(run_id='physical-task', owner_user_id='owner', status='cancelled',
                    finished_at='2026-11-26T00:00:00Z', payload=physical_doc))
            reject(lambda: asyncio.run(confirm_baseline('physical-task')), 'stop_evidence_required')
            outcome = commit_baseline_release('physical-task', actor='owner', sns={'phone'}, observations=[],
                                               expected_actions=physical_doc['write_safety'])
            assert not outcome['committed'] and outcome['blocked_reason'] == 'stop_evidence_required'
            outcome = commit_baseline_release('physical-task', actor='owner', sns={'phone'}, observations=[], expected_actions={})
            assert not outcome['committed'] and outcome['blocked_reason'] == 'resource_resolution_conflict'
            print('PASS: explicit retired-generation review preserves unknown outcomes; zero-action isolation; live-worker rejection; epoch conflict rollback; cross-owner rejection; idempotent baseline; late unknown receipt; malformed evidence')
            changed = {**summary, 'summary_version': 3, 'execution_started': 'yes'}
            reject(lambda: records.receive('node', changed), 'record_terminal_conflict')
        print('PASS: refresh unsealed legacy terminal; exact retired-generation proof; sealed write audit; unknown writes stay fenced; atomic release; immutable original verdict; idempotent recovery')
        print('Review mode:', 'terminated_attempt' if '--terminated-attempt' in sys.argv else 'retired_generation')
        print('Offline contracts only; no device or production-task recovery claim.')


if __name__ == '__main__':
    main()
