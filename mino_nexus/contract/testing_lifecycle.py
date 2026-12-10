"""Revisioned control and evidence-backed preparation/diagnosis records."""
from copy import deepcopy

from mino_nexus.contract.quality import digest, bounded
from mino_nexus.contract.testing_plan import text, part_for, progress


def _receipts(state, task_id):
    return state.get('testing_run_receipts', {}).get(task_id, [])


def _evidence(state, raw, *, preparation=False):
    task = text(raw.get('task_id'), 'task_id', 160)
    refs = raw.get('evidence')
    if not isinstance(refs, list) or not refs or any(not isinstance(r, str) for r in refs):
        raise ValueError('testing_lifecycle_evidence_required')
    candidates = _receipts(state, task) + (state.get('_preparation_receipts', []) if preparation else [])
    matched = [r for r in candidates if r.get('receipt_id') in refs and r.get('evidence_bound')]
    if {r.get('receipt_id') for r in matched} != set(refs):
        raise ValueError('testing_lifecycle_scout_evidence_required')
    return matched


def update(state, raw, now):
    from mino_nexus.contract.agent_workflow import _time
    if not state.get('testing_plan') and not (isinstance(raw, dict) and raw.get('action') == 'adjust_budget'
                                               and state.get('source_read_id')):
        raise ValueError('testing_plan_required')
    if not isinstance(raw, dict):
        raise ValueError('testing_lifecycle_invalid')
    bounded(raw, maximum=100000)
    action = raw.get('action')
    if not isinstance(action, str):
        raise ValueError('testing_lifecycle_action_invalid')
    if action == 'query':
        if set(raw) - {'action', 'request_id', 'expected_revision', 'note'}:
            raise ValueError('testing_control_fields_invalid')
        return
    request_id = text(raw.get('request_id'), 'request_id', 160)
    control = state.setdefault('testing_control', {'status': 'running', 'revision': 0, 'history': []})
    prior = next((r for r in control['history'] if r['request_id'] == request_id), None)
    if prior:
        if prior['request_hash'] != digest(raw):
            raise ValueError('testing_lifecycle_request_conflict')
        return
    if raw.get('expected_revision') != control['revision'] or type(raw.get('expected_revision')) is not int:
        raise ValueError('testing_lifecycle_revision_conflict')
    if action in {'supplement', 'pause', 'resume', 'cancel', 'reprioritize'}:
        if set(raw) - {'action', 'request_id', 'expected_revision', 'note', 'priorities', 'reference'}:
            raise ValueError('testing_control_fields_invalid')
        text(raw.get('note'), 'note')
        if action == 'resume' and control['status'] == 'cancelled':
            raise ValueError('testing_plan_cancelled_requires_new_task')
        if action in {'pause', 'cancel'}:
            control['status'] = 'paused' if action == 'pause' else 'cancelled'
        elif action == 'resume':
            control['status'] = 'running'
        elif action == 'reprioritize':
            text(raw.get('reference'), 'priority_reference')
            priorities = raw.get('priorities')
            if not isinstance(priorities, dict) or not priorities:
                raise ValueError('testing_priority_invalid')
            for pid, value in priorities.items():
                part_for(state, pid)
                if type(value) is not int or not 0 <= value <= 100:
                    raise ValueError('testing_priority_invalid')
            # Scheduling overrides do not mutate source or execution manifests.
            control['priorities'] = {**control.get('priorities', {}), **priorities}
        elif action == 'supplement':
            text(raw.get('reference'), 'supplement_reference')
    elif action == 'adjust_budget':
        meta = {'action', 'request_id', 'expected_revision', 'reference', 'note'}
        fields = {'stage_budget', 'total_budget', 'time_budget_policy', 'part_id', 'max_full_runs'}
        if not meta <= set(raw) or set(raw) - meta - fields or not set(raw) & fields:
            raise ValueError('testing_budget_adjustment_invalid')
        text(raw['reference'], 'budget_reference')
        text(raw['note'], 'budget_note')
        if ('part_id' in raw) != ('max_full_runs' in raw):
            raise ValueError('testing_budget_adjustment_invalid')
        if 'max_full_runs' in raw:
            part_for(state, raw['part_id'])
            limit = raw['max_full_runs']
            if limit is not None and (type(limit) is not int or not 1 <= limit <= 10000):
                raise ValueError('testing_plan_retry_budget_invalid')
            control.setdefault('run_budgets', {})[raw['part_id']] = limit
        overrides = control.setdefault('investigation_budgets', {})
        for field in ('stage_budget', 'total_budget'):
            if field in raw:
                limit = raw[field]
                if limit is not None and (type(limit) is not int or not 1 <= limit <= 10000):
                    raise ValueError('testing_budget_adjustment_invalid')
                overrides[field] = limit
        if 'time_budget_policy' in raw:
            if raw['time_budget_policy'] not in ('hard', 'advisory'):
                raise ValueError('testing_budget_adjustment_invalid')
            overrides['time_budget_policy'] = raw['time_budget_policy']
    elif action == 'notify':
        required = {'action', 'request_id', 'expected_revision', 'enabled', 'note'}
        if type(raw.get('enabled')) is not bool or set(raw) - {'destination'} != required:
            raise ValueError('testing_notification_invalid')
        if raw['enabled']:
            destination = raw.get('destination')
            if not isinstance(destination, dict) or set(destination) != {'channel', 'node_id', 'chat_id', 'sender_id', 'reply_ctx'}:
                raise ValueError('testing_notification_destination_invalid')
            for field in ('channel', 'node_id', 'chat_id', 'sender_id'):
                text(destination[field], 'notification_' + field, 200)
            if not isinstance(destination['reply_ctx'], dict):
                raise ValueError('testing_notification_destination_invalid')
            state['testing_notification'] = {'enabled': True, 'destination': deepcopy(destination)}
        else:
            state['testing_notification'] = {**state.get('testing_notification', {}), 'enabled': False}
    elif action == 'managed':
        from mino_nexus.contract.testing_managed import configure
        configure(state, raw, now)
    elif action == 'revise_script':
        if set(raw) != {'action', 'request_id', 'expected_revision', 'part_id', 'script_commit', 'reference', 'note'}:
            raise ValueError('testing_script_revision_invalid')
        from mino_nexus.contract.testing_plan import SHA
        text(raw['reference'], 'revision_reference'); text(raw['note'], 'revision_note')
        part = part_for(state, raw['part_id'])
        if not isinstance(raw['script_commit'], str) or not SHA.fullmatch(raw['script_commit']):
            raise ValueError('testing_plan_script_commit_required')
        current = progress(state)
        if any(r.get('status') in {'pending', 'running', 'queued'} for rows in state.get('testing_run_receipts', {}).values() for r in rows):
            raise ValueError('testing_script_revision_requires_execution_settled')
        if any(r.get('resource_isolated') or r.get('execution_started') == 'unknown' for rows in state.get('testing_run_receipts', {}).values() for r in rows):
            raise ValueError('testing_script_revision_requires_write_reconciliation')
        history = state.setdefault('testing_plan_history', [])
        history.append(deepcopy(state['testing_plan']))
        part['script_commit'] = raw['script_commit']
        part.pop('manifest_hash', None)
        part['manifest_hash'] = digest(part)
        state['testing_plan'].pop('plan_hash', None)
        state['testing_plan']['plan_hash'] = digest(state['testing_plan'])
    elif action == 'preparation':
        required = {'action', 'request_id', 'expected_revision', 'recipe_id', 'recipe_revision', 'part_id', 'status', 'task_id', 'evidence', 'expires_at', 'resources'}
        if set(raw) != required or not isinstance(raw['status'], str) or raw['status'] not in {'ready', 'cleanup', 'cleaned', 'unknown'}:
            raise ValueError('testing_preparation_invalid')
        part = part_for(state, raw['part_id'])
        if {'recipe_id': raw['recipe_id'], 'recipe_revision': raw['recipe_revision']} not in part.get('preparation_requirements', []):
            raise ValueError('testing_preparation_recipe_not_declared')
        text(raw['recipe_id'], 'recipe_id', 128); text(raw['recipe_revision'], 'recipe_revision', 128)
        if not isinstance(raw['resources'], list) or len(raw['resources']) > 100 or any(not isinstance(r, str) or len(r) > 200 for r in raw['resources']):
            raise ValueError('testing_preparation_resources_invalid')
        matches = _evidence(state, raw, preparation=True)
        recipes = []
        part = part_for(state, raw['part_id'])
        from mino_nexus.contract.workflow_results import target_matches
        for receipt in matches:
            if not target_matches(part['target'], receipt.get('target', {})):
                raise ValueError('testing_preparation_target_mismatch')
            for recipe in receipt.get('recipes', []):
                if recipe['recipe_id'] != raw['recipe_id']:
                    continue
                expected_identity = digest({'recipe_id': raw['recipe_id'], 'version': raw['recipe_revision'], 'account_ref': recipe['account_ref'],
                    'target': {k: v for k, v in receipt['target'].items() if k != 'sn'}, 'inputs_hash': receipt['inputs_hash'], 'script_commit': receipt['script_commit']})
                if expected_identity != recipe['identity_hash']:
                    raise ValueError('testing_preparation_recipe_revision_mismatch')
                recipes.append(recipe)
        if not recipes:
            raise ValueError('testing_preparation_recipe_evidence_required')
        if raw['status'] == 'ready':
            if not raw['expires_at'] or _time(raw['expires_at']) <= _time(now) or not all(r.get('status') in {'ready', 'passed', 'complete'} for r in recipes):
                raise ValueError('testing_preparation_not_ready')
        elif raw['status'] == 'cleaned' and not all(r.get('cleanup_status') in {'cleaned', 'complete'} for r in recipes):
            raise ValueError('testing_preparation_cleanup_evidence_required')
        key = raw['part_id'] + ':' + raw['recipe_id']
        previous = state.setdefault('testing_preparations', {}).get(key)
        if previous and (previous['recipe_revision'] != raw['recipe_revision'] or previous['resources'] != raw['resources']):
            raise ValueError('testing_preparation_identity_locked')
        state['testing_preparations'][key] = {**deepcopy(raw), 'updated_at': now, 'confirmation': 'scout_receipt_bound'}
    elif action == 'diagnosis':
        required = {'action', 'request_id', 'expected_revision', 'diagnosis_id', 'part_id', 'task_id', 'evidence', 'category', 'observation', 'hypothesis', 'repair_commit', 'changes_expectations', 'review_ref', 'retest_run_id'}
        if set(raw) != required or not isinstance(raw['category'], str) or raw['category'] not in {'product', 'script', 'environment', 'data', 'unknown'} or type(raw['changes_expectations']) is not bool:
            raise ValueError('testing_diagnosis_invalid')
        part = part_for(state, raw['part_id'])
        diagnosis_id = text(raw['diagnosis_id'], 'diagnosis_id', 160)
        text(raw['observation'], 'observation'); text(raw['hypothesis'], 'hypothesis')
        _evidence(state, raw)
        original = state.get('task_contexts', {}).get(raw['task_id'], {})
        if original.get('plan_part_id') != part['part_id']:
            raise ValueError('testing_diagnosis_part_mismatch')
        if raw['changes_expectations']:
            raise ValueError('testing_diagnosis_requires_new_acceptance_baseline')
        if raw['repair_commit']:
            from mino_nexus.contract.testing_plan import SHA
            if not isinstance(raw['repair_commit'], str) or not SHA.fullmatch(raw['repair_commit']):
                raise ValueError('testing_diagnosis_repair_commit_invalid')
        if raw['retest_run_id']:
            ctx = state.get('task_contexts', {}).get(raw['retest_run_id'], {})
            if not ctx or ctx.get('plan_part_id') != part['part_id'] or not _receipts(state, raw['retest_run_id']):
                raise ValueError('testing_diagnosis_retest_evidence_required')
            retest = next((p for p in progress(state)['parts'] if p['part_id'] == part['part_id']), {})
            if not ctx.get('full_manifest') or retest.get('run_id') != raw['retest_run_id'] or not retest.get('testing_closed'):
                raise ValueError('testing_diagnosis_requires_complete_full_retest')
            if raw['repair_commit'] and ctx.get('revision') != raw['repair_commit']:
                raise ValueError('testing_diagnosis_retest_revision_mismatch')
        entries = state.setdefault('testing_diagnoses', [])
        if any(d['diagnosis_id'] == diagnosis_id for d in entries):
            raise ValueError('testing_diagnosis_immutable')
        entries.append({**deepcopy(raw), 'created_at': now, 'confirmation': 'hypothesis_not_product_verdict'})
    elif action == 'impact':
        required = {'action', 'request_id', 'expected_revision', 'change_id', 'reference', 'affected_units', 'unknown_units', 'reason'}
        if set(raw) != required:
            raise ValueError('testing_impact_invalid')
        for field in ('change_id', 'reference', 'reason'):
            text(raw[field], field)
        expected = set(state['expected_units'])
        for field in ('affected_units', 'unknown_units'):
            values = raw[field]
            if not isinstance(values, list) or any(not isinstance(u, str) for u in values) or not set(values) <= expected or len(set(values)) != len(values):
                raise ValueError('testing_impact_scope_invalid')
        if set(raw['affected_units']) & set(raw['unknown_units']):
            raise ValueError('testing_impact_scope_overlap')
        entries = state.setdefault('testing_impacts', [])
        if any(i['change_id'] == raw['change_id'] for i in entries):
            raise ValueError('testing_impact_immutable')
        entries.append({**deepcopy(raw), 'created_at': now, 'confirmation': 'recommended_not_execution_scope'})
    else:
        raise ValueError('testing_lifecycle_action_invalid')
    control['revision'] += 1
    control['history'].append({'request_id': request_id, 'request_hash': digest(raw), 'action': action, 'at': now, 'payload': deepcopy(raw)})
    if action not in {'query', 'adjust_budget'}:
        state['delivery_status'] = 'in_progress'


def recovery(state):
    result = progress(state)
    if not result:
        return None
    from mino_nexus.contract.testing_managed import projection
    managed = projection(state)
    return {'mode': 'managed_fixed_manifest' if managed and managed.get('enabled') else 'external_agent_checkpoint',
            'automatic_agent_resume': False, 'server_autonomous_resume': False,
            'client_continuation_required': True, 'continuation_available': True,
            'automatic_fixed_script_dispatch': bool(managed and managed.get('enabled')), 'managed': managed,
            'workflow_id': state['workflow_id'], 'source_read_id': state['source_read_id'],
            'control_revision': state.get('testing_control', {}).get('revision', 0),
            'plan_hash': result['plan_hash'], 'status': result['control']['status'],
            'active_run_ids': sorted({p['run_id'] for p in result['parts'] if p['run_id'] and any(r.get('status') in {'pending', 'running', 'queued'} for r in p['receipts'])}),
            'diagnosis_candidates': [{'part_id': p['part_id'], 'task_id': r.get('task_id', p['run_id']), 'evidence': [r['receipt_id']] if r.get('evidence_bound') else [],
                'category': 'unknown', 'reason_code': r.get('reason_code', ''), 'status': r.get('status'), 'confirmation': 'requires_evidence_review',
                'next_steps': ['inspect_original_evidence', 'repair_without_lowering_expectations', 'run_complete_manifest']}
                for p in result['parts'] for r in p['receipts'] if r.get('status') not in {'passed', 'pending', 'running', 'queued'}],
            'next_actions': deepcopy(result['next_actions']),
            'pending_dependencies': deepcopy([d for d in state.get('dependencies', []) if d['status'] != 'resolved'])}
