"""Exercise pure projections; no production database or device access."""
import copy
import sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_nexus.contract.case_receipts import project
from mino_nexus.casework.task_snapshot import snapshot


def main():
    case = {'case_id': 'debug', 'execution_kind': 'debug', 'status': 'running',
            'session_state': 'ready', 'session_id': 'session', 'attempt_id': 'attempt',
            'session_age_ms': 45000000, 'elapsed_ms': 45000000, 'summary_version': 300,
            'active_command': None, 'command': {'request_id': 'request', 'state': 'completed',
                'elapsed_ms': 127592, 'started_at': 1796054347.2, 'finished_at': 1796054474.79,
                'result': {'status': 'blocked', 'reason_code': 'observation_required',
                           'summary': 'real observation required', 'code_hash': 'hash'}}}
    task = {'run_id': 'run', 'status': 'running', 'execution_kind': 'debug', 'cases': [case]}
    before = copy.deepcopy(task)
    idle = project(task)
    assert task == before
    assert not idle['active_cases'] and not idle['execution_pending']
    assert idle['sessions_open'] and idle['status_issue'] == 'debug_session_open'
    receipt = idle['case_receipts'][0]
    assert receipt['status'] == 'BLOCKED' and receipt['formal_verdict'] is None
    assert receipt['duration_ms'] == 127592 and receipt['request_id'] == 'request'
    case['summary_version'] += 1
    case['session_age_ms'] += 60000
    assert project(task)['case_receipts'][0]['receipt_id'] == receipt['receipt_id']
    first = snapshot(task)
    assert not first['execution_pending'] and first['sessions_open']
    case['command'].update(request_id='new', state='running', elapsed_ms=500, result={})
    case['session_state'] = 'executing'
    running = project(task)
    assert running['execution_pending'] and len(running['active_cases']) == 1
    assert running['active_cases'][0]['elapsed_ms'] == 500
    assert snapshot(task)['version'] != first['version']
    case['command'] = None
    case['session_state'] = 'ready'
    assert project(task)['debug_sessions'][0]['activity'] == 'idle'
    assert not project(task)['execution_pending']
    case['session_state'] = 'unknown'
    assert project(task)['status_issue'] == 'debug_session_state_unknown'
    case.update(sealed=True, session_state='closed')
    assert not project(task)['sessions_open']
    assert before['cases'][0]['status'] == 'running'
    assert not project({'run_id': 'formal', 'cases': [{'case_id': 'F', 'status': 'blocked'}]})['debug_sessions']
    assert project({'cases': [{'case_id': 'F', 'status': 'running'}]})['execution_pending']
    print('PASS: idle/active/closed/unknown debug, command receipts/duration/dedup, snapshot cursor, formal compatibility')


def check_terminal_wait_transport():
    from mino_nexus.loop import debug_cases
    record = {'task_id': 'task', 'session_id': 'session', 'attempt_id': 'attempt', 'sn': 'web',
              'status': 'running', 'payload': {'execution_kind': 'debug', 'platform': 'web'}}
    args = {'client_request_id': 'req', 'after_version': 10, 'wait_timeout_sec': 2, 'terminal_only': True}
    with (patch('mino_nexus.resources.scout_record_store.get', return_value=record),
          patch.object(debug_cases, 'require_user_id', return_value='owner'),
          patch.object(debug_cases, '_wait_control_node', return_value=(None, record)),
          patch.object(debug_cases, 'wire_owner', return_value='owner'),
          patch.object(debug_cases, 'normalize_incoming', side_effect=lambda _, data, __: data),
          patch.object(debug_cases, '_call') as wire):
        wire.return_value = {'command': {'state': 'running'}, 'changed': True, 'next_version': 12}
        try:
            debug_cases.control('session', 'wait', args)
        except ValueError as exc:
            assert str(exc) == 'debug_terminal_wait_unsupported'
        else:
            raise AssertionError('legacy Scout early return accepted as terminal wait')
        wire.return_value.update(terminal_only=True, wait_timed_out=True)
        requested = debug_cases.control('session', 'wait', args)
        assert requested['wait_timed_out'] and requested['changed'] and requested['next_version'] == 12
        assert wire.call_args.args[1] == 'debug.wait'
        assert wire.call_args.args[2]['terminal_only'] is True
        assert wire.call_args.kwargs['timeout'] == 7
        debug_cases.control('session', 'wait', {**args, 'terminal_only': False})
        assert 'terminal_only' not in wire.call_args.args[2]
    print('PASS: terminal wait reaches Scout; legacy response fails explicitly without breaking cursor mode')


if __name__ == '__main__':
    main()
    check_terminal_wait_transport()
