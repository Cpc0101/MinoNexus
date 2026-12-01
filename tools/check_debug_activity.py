"""Exercise pure projections; no production database or device access."""
import copy
import sys
from pathlib import Path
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


if __name__ == '__main__':
    main()
