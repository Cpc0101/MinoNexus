"""Explicit fixed-script wake requests, isolated by workflow owner."""
from copy import deepcopy
import re
from datetime import datetime, timezone
from sqlalchemy import text
from mino_nexus.contract.agent_workflow import _time
from mino_nexus.contract.quality import bounded, digest, now
from mino_nexus.core.database import session_scope
from mino_nexus.models.agent_workflow import AgentWorkflow, WorkflowWake
from mino_nexus.platform.quality_access import validate_apps, project_actor

RUN_KEYS = {'app_id', 'sn', 'sns', 'coverage', 'revision', 'script_targets', 'case_inputs',
            'quality_binding', 'env_profile', 'expected_build'}


def public(row):
    return {'wake_id': row.wake_id, 'dependency_id': row.dependency_id, 'status': row.status,
            'due_at': row.due_at, 'updated_at': row.updated_at, 'task_id': row.task_id, 'error': row.error}


def register(owner, workflow_id, raw):
    if not isinstance(raw, dict) or set(raw) != {'wake_id', 'dependency_id', 'due_at', 'run'}:
        raise ValueError('workflow_wake_invalid')
    for k in ('wake_id', 'dependency_id'):
        if not isinstance(raw[k], str) or not 1 <= len(raw[k]) <= 128:
            raise ValueError('workflow_wake_identity_invalid')
    due = datetime.fromtimestamp(_time(raw['due_at']), timezone.utc).isoformat()
    run = raw['run']
    if not isinstance(run, dict) or set(run) - RUN_KEYS or not {'app_id', 'revision', 'script_targets', 'env_profile'} <= set(run):
        raise ValueError('workflow_wake_run_invalid')
    bounded(raw, maximum=100000)
    if not isinstance(run['revision'], str) or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', run['revision']):
        raise ValueError('formal_script_commit_required')
    targets = run['script_targets']
    if not isinstance(targets, list) or not 1 <= len(targets) <= 128 or any(
            not isinstance(t, dict) or set(t) != {'requirement_id', 'case_ids'} or not isinstance(t['requirement_id'], str)
            or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,63}', t['requirement_id'])
            or not isinstance(t['case_ids'], list) or not t['case_ids'] or any(not isinstance(cid, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,63}', cid) for cid in t['case_ids']) for t in targets):
        raise ValueError('workflow_wake_targets_invalid')
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        flow = db.get(AgentWorkflow, (owner, workflow_id))
        if flow is None:
            raise ValueError('Unknown workflow')
        project_actor(db, flow.state['project_id'])
        validate_apps(db, flow.state['project_id'], [run['app_id']])
        dep = next((d for d in flow.state.get('dependencies', []) if d['dependency_id'] == raw['dependency_id']), None)
        if not dep or dep['status'] == 'resolved' or not dep.get('original_task_id'):
            raise ValueError('workflow_wake_original_dependency_required')
        if not targets or {cid for t in targets for cid in t['case_ids']} != {dep['unit']}:
            raise ValueError('workflow_wake_scope_mismatch')
        original = flow.state.get('task_contexts', {}).get(dep['original_task_id'])
        if not original or original['revision'] != run['revision']:
            raise ValueError('workflow_wake_original_revision_mismatch')
        frozen = {**deepcopy(raw), 'due_at': due, 'original_task_id': dep['original_task_id'],
                  'original_job_id': dep['original_job_id'], 'inputs_hash': dep['inputs_hash']}
        # The same original inputs enter the fixed resume recipe; no guessed replacement job.
        from mino_nexus.models.run import AppRegressionRun
        old_run = db.get(AppRegressionRun, dep['original_task_id'])
        if not old_run or old_run.owner_user_id != owner or old_run.app_id != run['app_id'] or old_run.payload.get('env_profile') != run['env_profile']:
            raise ValueError('workflow_wake_original_target_mismatch')
        cases = (old_run.payload if old_run else {}).get('cases', [])
        inputs = (run.get('case_inputs') or {}).get(dep['unit'], {})
        if dep['inputs_hash'] and digest(inputs) != dep['inputs_hash']:
            raise ValueError('workflow_wake_original_inputs_mismatch')
        matching = [c for c in cases if c['case_id'] == dep['unit'] and c.get('execution_target_id') == dep['target_id']]
        sns = run.get('sns') or ([run.get('sn')] if run.get('sn') else [])
        if not dep['target_id'] or not dep['account_ref'] or len(matching) != 1 or sns != [matching[0]['sn']]:
            raise ValueError('workflow_wake_original_device_required')
        if not any(c['case_id'] == dep['unit'] for c in cases):
            raise ValueError('workflow_wake_original_task_missing')
        key = (owner, workflow_id, raw['wake_id'])
        row = db.get(WorkflowWake, key)
        if row:
            if row.request_hash != digest(frozen):
                raise ValueError('workflow_wake_request_conflict')
            return public(row)
        row = WorkflowWake(owner_user_id=owner, workflow_id=workflow_id, wake_id=raw['wake_id'],
            dependency_id=raw['dependency_id'], request_hash=digest(frozen), request=frozen,
            status='queued', due_at=due, updated_at=now(), task_id='', error='')
        db.add(row)
        return public(row)
