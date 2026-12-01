"""Read-only debug command projection, separate from the resource-holding session."""
from datetime import datetime, timezone


LIVE = {'queued', 'running', 'cancel_requested'}
TERMINAL = {'completed', 'failed', 'cancelled', 'interrupted'}


def project(case, task):
    if case.get('execution_kind') != 'debug' and task.get('execution_kind') != 'debug':
        return None
    command = case.get('active_command')
    if not isinstance(command, dict) or command.get('state') not in LIVE:
        command = case.get('command')
    command = command if isinstance(command, dict) else {}
    state = case.get('session_state') or case.get('debug_state') or 'unknown'
    closed = case.get('sealed') is True or state == 'closed'
    command_state = command.get('state') or 'unknown'
    active = not closed and command_state in LIVE
    idle = not closed and not active and state in {'ready', 'write_stopped'}
    outcome = command.get('result') if isinstance(command.get('result'), dict) else {}
    return {'session_id': case.get('session_id') or '', 'case_id': case.get('case_id') or '',
            'session_state': state, 'session_open': not closed,
            'activity': 'closed' if closed else 'executing' if active else 'idle' if idle else 'unknown',
            'request_id': command.get('request_id') or '', 'command_state': command_state,
            'command_status': outcome.get('status') or '',
            'reason_code': outcome.get('reason_code') or '', 'summary': outcome.get('summary') or '',
            'elapsed_ms': command.get('elapsed_ms'), 'session_age_ms': case.get('session_age_ms'),
            'command_pending': active, 'command': command}


def command_case(case, activity):
    """Copy command facts; never persist a command verdict into the session ledger."""
    command = activity['command']
    outcome = command.get('result') if isinstance(command.get('result'), dict) else {}
    state = command.get('state')
    status = 'running' if state == 'running' else 'queued' if state == 'queued' else 'cancel_requested' if state == 'cancel_requested' else outcome.get('status')
    status = {'failed': 'fail', 'passed': 'pass', 'success': 'pass', 'cancelled': 'cancelled'}.get(status, status)
    if state in TERMINAL and not status:
        status = 'unverified'
    row = {**case, 'status': status or 'unknown', 'request_id': activity['request_id'],
           'summary': outcome.get('summary') or '', 'reason_code': outcome.get('reason_code') or '',
           'elapsed_ms': command.get('elapsed_ms'), 'duration_ms': command.get('elapsed_ms') if state in TERMINAL else None,
           'started_at': None, 'finished_at': None, 'summary_version': None, 'last_event_seq': outcome.get('last_action_seq'),
           'sealed': state in TERMINAL, 'code_hash': outcome.get('code_hash') or '',
           'source_hash': outcome.get('code_hash') or case.get('source_hash') or '',
           'assertions': {}, 'test_report': {}, 'execution_started': outcome.get('execution_started') or 'unknown',
           'case_body_started': outcome.get('case_body_started')}
    for field in ('started_at', 'finished_at'):
        value = command.get(field)
        if type(value) in (int, float):
            try:
                row[field] = datetime.fromtimestamp(value, timezone.utc).isoformat()
            except (ValueError, OverflowError, OSError):
                pass
    return row
