"""Read-only rerun recipes from immutable admissions; never dispatch or invent receipts."""
from copy import deepcopy
from mino_nexus.contract.quality import digest
from mino_nexus.contract.workflow_results import target_matches, terminal_decision


def legacy(state, item, request, receipts, *, owner, db, active, unknown):
    unit, target = item['case_id'], item['target']
    if unit in unknown or any(r.get('resource_isolated') or r.get('business_baseline_pending') or r.get('execution_started') == 'unknown' for r in receipts):
        return {'action': 'blocked', 'reason_code': 'reconcile_original_attempt'}
    client = 'workflow-rerun-' + digest({'workflow': state['workflow_id'], 'source': state['source_read_id'],
        'target': target, 'unit': unit, 'request': request})
    from mino_nexus.models.run_admission import RunAdmission
    admitted = db.query(RunAdmission).filter_by(owner_user_id=owner, request_id=client).first()
    if admitted:
        rows = [r for r in receipts if r.get('task_id') == admitted.run_id]
        if not rows:
            return {'action': 'blocked', 'reason_code': 'reconcile_original_attempt', 'task_id': admitted.run_id, 'client_request_id': client}
        settled = all(r.get('finished_at') for r in rows)
        return {'action': 'reviewed_formal' if all(terminal_decision(r) for r in rows) else 'review_formal' if settled else 'wait_formal',
                'task_id': admitted.run_id, 'client_request_id': client, 'reason_code': 'rerun_request_already_admitted'}
    pending = next((r for r in receipts if r.get('task_id') and r.get('status') in {'pending', 'queued', 'running'}), None)
    if pending:
        return {'action': 'wait_formal', 'task_id': pending['task_id']}
    if unit in active:
        return {'action': 'blocked', 'reason_code': 'workflow_attempt_in_progress'}
    prior = [(tid, c) for tid, c in state.get('task_contexts', {}).items()
             if any(e.get('unit') == unit and target_matches(target, e.get('target') or {}, e.get('inputs_hash', '')) for e in c.get('executions', []))]
    gap = {'action': 'blocked', 'reason_code': 'legacy_rerun_requires_original_run_recipe',
           'required_action': {'action': 'read_original_admitted_recipe', 'tool': 'task_get', 'task_ids': sorted(t for t, _ in prior)[:8],
                               'instruction': 'Reuse original admitted inputs and fixed revision; missing bindings are not permission to invent a recipe or import spreadsheet PASS as a formal receipt.'}}
    if not prior:
        return gap
    tid, context = max(prior, key=lambda pair: (pair[1].get('sequence', 0), pair[0]))
    from mino_nexus.models.run import AppRegressionRun
    stored = db.get(AppRegressionRun, tid)
    if not stored or stored.owner_user_id != owner:
        return gap
    task = stored.payload
    from mino_nexus.contract.workflow_receipts import require_task_scope
    try:
        require_task_scope(state, task, owner=owner)
    except ValueError:
        return gap
    cases = [c for c in task.get('cases', []) if c.get('case_id') == unit
             and target_matches(target, (c.get('execution_contract') or {}).get('target', {}), (c.get('execution_contract') or {}).get('inputs_hash', ''))]
    expected = [e for e in context['executions'] if e['unit'] == unit and target_matches(target, e['target'], e.get('inputs_hash', ''))]
    if not cases or len(cases) != len(expected) or any(
        not any(e['sn'] == c['sn'] and e['contract_hash'] == digest(c.get('execution_contract') or {}) for e in expected)
        or (c.get('execution_contract') or {}).get('inputs_hash') != digest(c.get('inputs') or {}) for c in cases):
        return gap
    from mino_nexus.assistant.workflow_execution_view import _next
    step = _next(state, item, {unit: 'run_formal'}, {}, receipts, case_serial=True)
    if step['action'] != 'run_formal':
        return step
    if step['revision'] != task.get('revision'):
        return {'action': 'blocked', 'reason_code': 'workflow_rerun_original_revision_mismatch'}
    run = {k: deepcopy(task[k]) for k in ('app_id', 'env_profile', 'env_surface', 'expected_build', 'revision', 'case_wall_budget_sec', 'run_wall_budget_sec', 'phase_budgets', 'source_context') if k in task}
    quality = task.get('quality_binding') or {}
    run.update({k: quality[v] for k, v in (('quality_baseline_id', 'baseline_id'), ('quality_context_id', 'context_id')) if quality.get(v)})
    run.update(workflow_id=state['workflow_id'], platform=target['platform'], coverage=task.get('coverage') or 'once', client_request_id=client,
               script_targets=step['script_targets'], case_matrix={unit: [
                   {'id': c.get('matrix_variant_id') or 'original-' + str(i), 'inputs': deepcopy(c.get('inputs') or {})} for i, c in enumerate(cases)]})
    seen, variants = set(), []
    for row in run['case_matrix'][unit]:
        key = digest(row['inputs'])
        if key not in seen:
            variants.append(row)
            seen.add(key)
    run['case_matrix'][unit] = variants
    sns = sorted({c['sn'] for c in cases})
    if len(sns) > 1:
        if task.get('coverage') != 'per_device':
            return gap
        run['sns'] = sns
    else:
        run['sn'] = sns[0]
    step.update(client_request_id=client, rerun_request_id=request, run=run, recipe_source_task_id=tid)
    return step


def subset(state, item, requested, request, part, *, owner, db, active, unknown, case_serial):
    selected = [u for u in requested if any(r['case_id'] == u for r in part['rows'])]
    if case_serial:
        selected = [item['case_id']]
    client = 'workflow-rerun-' + digest({'workflow': state['workflow_id'], 'source': state['source_read_id'],
        'part_id': part['part_id'], 'manifest_hash': part['manifest_hash'], 'request': request, 'selected': selected})
    from mino_nexus.models.run_admission import RunAdmission
    admitted = db.query(RunAdmission).filter_by(owner_user_id=owner, request_id=client).first()
    contexts = {tid: c for tid, c in state.get('task_contexts', {}).items() if c.get('plan_part_id') == part['part_id']}
    related = [r for tid in contexts for r in state.get('testing_run_receipts', {}).get(tid, [])]
    part_units = {r['case_id'] for r in part['rows']}
    if unknown & part_units or any(r.get('resource_isolated') or r.get('business_baseline_pending') or r.get('execution_started') == 'unknown' for r in related):
        return {'action': 'blocked', 'reason_code': 'reconcile_original_attempt'}
    if admitted:
        context = contexts.get(admitted.run_id, {})
        safe = (context.get('incremental_rerun') and context.get('plan_hash') == state['testing_plan']['plan_hash']
                and context.get('manifest_hash') == part['manifest_hash'] and context.get('rerun_case_ids') == sorted(selected))
        rows = state.get('testing_run_receipts', {}).get(admitted.run_id, [])
        keys = {(r['case_id'], r['inputs_hash']) for r in part['rows'] if r['case_id'] in selected}
        complete = len(rows) == len(keys) and {(r['unit'], r['inputs_hash']) for r in rows} == keys
        if not safe:
            return {'action': 'blocked', 'reason_code': 'reconcile_original_attempt', 'task_id': admitted.run_id, 'client_request_id': client}
        return {'action': 'reviewed_formal' if complete and all(terminal_decision(r) for r in rows) else 'review_formal' if complete and all(r.get('finished_at') for r in rows) else 'wait_formal',
                'task_id': admitted.run_id, 'client_request_id': client, 'part_id': part['part_id'], 'reason_code': 'rerun_request_already_admitted'}
    pending = next((r for r in related if r.get('status') in {'pending', 'queued', 'running'}), None)
    if pending:
        return {'action': 'wait_formal', 'task_id': pending['task_id']}
    if active & part_units:
        return {'action': 'blocked', 'reason_code': 'workflow_attempt_in_progress'}
    from mino_nexus.contract.testing_rerun import current_rows
    current = current_rows(state, part)
    if not current['valid'] or not all(terminal_decision(r) for r in current['rows']):
        return {'action': 'blocked', 'reason_code': 'workflow_rerun_original_run_not_settled'}
    from mino_nexus.contract.testing_plan import run_budget_exhausted, preparation_blocked, run_recipe
    if run_budget_exhausted(state, part, contexts.values(), full=True):
        return {'action': 'blocked', 'reason_code': 'testing_plan_retry_budget_exhausted'}
    if preparation_blocked(state, part) or any(d['unit'] in selected and d['status'] in {'waiting', 'failed', 'unknown'} for d in state.get('dependencies', [])):
        return {'action': 'blocked', 'reason_code': 'testing_plan_part_not_ready'}
    from mino_nexus.assistant.workflow_execution_view import _next
    step = _next(state, item, {item['case_id']: 'run_formal'}, {part['part_id']: 0}, [], case_serial=False)
    if step['action'] != 'run_full_manifest':
        return step
    recipe = run_recipe(state, {**part, 'rows': [r for r in part['rows'] if r['case_id'] in selected]})
    recipe.update(platform=item['target']['platform'], client_request_id=client,
                  rerun_request_id=request, rerun_base_run_id=current['run_id'])
    return {**step, 'action': 'run_formal', 'client_request_id': client, 'rerun_request_id': request,
            'run': recipe, 'selected_case_ids': selected, 'full_manifest': False}
