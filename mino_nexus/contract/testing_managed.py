"""Durable fixed-manifest scheduling, without model or device decisions."""
from copy import deepcopy
from mino_nexus.contract.quality import digest
from mino_nexus.contract.testing_plan import progress, part_for, text


def configure(state, raw, now):
    if set(raw) != {'action', 'request_id', 'expected_revision', 'enabled', 'reference', 'note'} or type(raw['enabled']) is not bool:
        raise ValueError('testing_managed_invalid')
    text(raw['reference'], 'managed_reference'); text(raw['note'], 'managed_note')
    if raw['enabled'] and state.get('testing_control', {}).get('status') == 'cancelled':
        raise ValueError('testing_plan_cancelled_requires_new_task')
    manager = state.setdefault('testing_managed', {'jobs': {}})
    manager.update(enabled=raw['enabled'], plan_hash=state['testing_plan']['plan_hash'], updated_at=now,
                   reference=raw['reference'], status='ready' if raw['enabled'] else 'disabled')


def select_job(state, now):
    manager = state.get('testing_managed', {})
    if not manager.get('enabled'):
        return None
    current = progress(state)
    if manager.get('plan_hash') != current['plan_hash']:
        manager['status'] = 'revision_requires_rearm'
        return None
    if current['control']['status'] != 'running':
        manager['status'] = current['control']['status']
        return None
    jobs = manager.setdefault('jobs', {})
    if any(j['status'] in {'dispatching', 'unknown'} for j in jobs.values()):
        manager['status'] = 'reconcile_original_admission'
        return None
    if current['testing_closed']:
        manager['status'] = 'complete'
        return None
    for action in current['next_actions']:
        key = digest({'workflow_id': state['workflow_id'], 'plan_hash': current['plan_hash'], 'part_id': action['part_id']})
        if key in jobs:
            continue
        if len(jobs) >= 200:
            manager['status'] = 'job_limit'
            return None
        job = {'request_id': 'plan-' + key, 'part_id': action['part_id'], 'plan_hash': current['plan_hash'],
               'run': deepcopy(action['run']), 'status': 'dispatching', 'task_id': '', 'error': '', 'updated_at': now}
        job['run']['platform'] = part_for(state, action['part_id'])['target']['platform']
        jobs[key] = job
        manager['status'] = 'dispatching'
        return key, deepcopy(job)
    manager['status'] = 'waiting' if any(p['run_id'] and not p['testing_closed'] for p in current['parts']) else 'needs_attention'
    return None


def projection(state):
    manager = state.get('testing_managed')
    if not manager:
        return None
    return {**{k: deepcopy(v) for k, v in manager.items() if k != 'jobs'},
            'jobs': [{k: deepcopy(v) for k, v in job.items() if k != 'run'} for job in manager.get('jobs', {}).values()]}
