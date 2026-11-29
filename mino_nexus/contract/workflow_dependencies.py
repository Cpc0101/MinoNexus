"""Revisioned dependency ledger; preparation never supplies a business verdict."""
from copy import deepcopy
from mino_nexus.contract.agent_workflow import text, facts, _time

IDENTITY = ('unit', 'kind', 'target_id', 'account_ref', 'inputs_hash', 'original_job_id', 'original_task_id')
TRANSITIONS = {
    'waiting': {'waiting', 'ready', 'failed', 'unknown'},
    'ready': {'ready', 'resuming', 'failed', 'unknown'},
    'resuming': {'resuming', 'cleanup', 'resolved', 'failed', 'unknown'},
    'cleanup': {'cleanup', 'resolved', 'failed', 'unknown'},
    'failed': {'failed', 'waiting', 'ready'},
    'unknown': {'unknown', 'waiting', 'ready', 'failed'},
    'resolved': {'resolved'},
}


def update(state, args, now):
    raw = args.get('dependency')
    allowed = set(IDENTITY) | {'dependency_id', 'request_id', 'expected_revision', 'status', 'resume_task_id', 'resume_after', 'note', 'evidence'}
    if not isinstance(raw, dict) or set(raw) - allowed:
        raise ValueError('workflow_dependency_invalid')
    key = text(raw.get('dependency_id'), 'dependency_id', 128)
    request = text(raw.get('request_id'), 'request_id', 128)
    revision = raw.get('expected_revision')
    if type(revision) is not int or revision < 0:
        raise ValueError('workflow_dependency_revision_invalid')
    entries = state.setdefault('dependencies', [])
    prior = next((d for d in entries if d['dependency_id'] == key), None)
    identity = {k: text(raw.get(k, prior.get(k, '') if prior else ''), k, 200, required=k in {'unit', 'kind'}) for k in IDENTITY}
    if identity['unit'] not in state.get('expected_units', []) or identity['kind'] not in {'preparation', 'async', 'external', 'historical'}:
        raise ValueError('workflow_dependency_scope_invalid')
    if identity['original_task_id']:
        admission = state.get('task_contexts', {}).get(identity['original_task_id'])
        if not admission or not any(e['unit'] == identity['unit']
                and (not identity['target_id'] or e['target_id'] == identity['target_id'])
                and (not identity['inputs_hash'] or e.get('inputs_hash') == identity['inputs_hash'])
                for e in admission.get('executions', [])):
            raise ValueError('workflow_dependency_original_task_scope_mismatch')
    if identity['kind'] == 'async' and not identity['original_job_id']:
        raise ValueError('workflow_dependency_original_job_required')
    if identity['inputs_hash']:
        import re
        if not re.fullmatch(r'[0-9a-f]{64}', identity['inputs_hash']):
            raise ValueError('workflow_dependency_inputs_hash_invalid')
    status = raw.get('status')
    if status not in TRANSITIONS:
        raise ValueError('workflow_dependency_status_invalid')
    payload = {**identity, 'status': status, 'note': text(raw.get('note', ''), 'note', required=False),
               'evidence': facts(raw.get('evidence', [])),
               'resume_task_id': text(raw.get('resume_task_id', ''), 'resume_task_id', 128, required=False),
               'resume_after': text(raw.get('resume_after', ''), 'resume_after', 80, required=False)}
    if payload['resume_after']:
        _time(payload['resume_after'])
    if prior:
        replay = next((h for h in prior['history'] if h['request_id'] == request), None)
        if replay:
            if replay['payload'] != payload:
                raise ValueError('workflow_dependency_request_conflict')
            return deepcopy(prior)
        if revision != prior['revision']:
            raise ValueError('workflow_dependency_revision_conflict')
        if any(identity[k] != prior[k] for k in IDENTITY):
            raise ValueError('workflow_dependency_identity_locked')
        if status not in TRANSITIONS[prior['status']]:
            raise ValueError('workflow_dependency_transition_invalid')
    elif revision != 0 or status != 'waiting':
        raise ValueError('workflow_dependency_must_start_waiting')
    if status in {'ready', 'resolved'} and not payload['evidence']:
        raise ValueError('workflow_dependency_evidence_required')
    if status == 'resolved':
        matches = [r for r in state.get('execution_receipts', {}).get(identity['unit'], [])
                   if r.get('task_id') == payload['resume_task_id'] and r.get('evidence_bound') and r.get('executed')
                   and r.get('finished_at') and _time(r['finished_at']) >= _time(prior['history'][0]['at'])
                   and r.get('receipt_id') in payload['evidence']
                   and (not identity['target_id'] or identity['target_id'] == r.get('target_id'))
                   and (not identity['inputs_hash'] or identity['inputs_hash'] == r.get('inputs_hash'))]
        if not matches:
            raise ValueError('workflow_dependency_requires_resumed_scout_receipt')
    if prior and len(prior['history']) >= 100:
        raise ValueError('workflow_dependency_history_limit')
    if not prior and len(entries) >= 1000:
        raise ValueError('workflow_dependency_limit')
    entry = {**payload, 'dependency_id': key, 'revision': revision + 1, 'updated_at': now,
             'history': (deepcopy(prior['history']) if prior else []) + [{'request_id': request, 'at': now, 'payload': payload}]}
    if prior:
        entries[entries.index(prior)] = entry
    else:
        entries.append(entry)
    state['delivery_status'] = 'in_progress'
    return deepcopy(entry)
