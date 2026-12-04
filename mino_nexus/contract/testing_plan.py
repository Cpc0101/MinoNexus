"""Frozen testing manifests; completion is reduced from one admitted run per part."""
from collections import Counter
from copy import deepcopy
import re

from mino_nexus.contract.quality import bounded, digest
from mino_nexus.contract.workflow_results import TARGET_KEYS, target_matches
from mino_nexus.core.protocol import validate_runtime_data

STATUSES = {'applicable', 'blocked', 'not_applicable', 'excluded', 'unknown'}
SHA = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?\Z')


def text(value, field, maximum=2000):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError('testing_plan_invalid_' + field)
    return value


def target_key(target):
    return digest({k: target.get(k, '') for k in TARGET_KEYS})


def normalize(raw, state):
    if not isinstance(raw, dict) or set(raw) != {'version', 'review_ref', 'ordering', 'scopes', 'parts'} or type(raw['version']) is not int or raw['version'] != 1:
        raise ValueError('testing_plan_invalid')
    bounded(raw, maximum=4_000_000)
    if not isinstance(raw['ordering'], str) or raw['ordering'] not in {'strict', 'priority'}:
        raise ValueError('testing_plan_ordering_invalid')
    text(raw['review_ref'], 'review_ref')
    expected = set(state['expected_units'])
    selected = set((state.get('selection') or {}).get('case_ids', state['expected_units']))
    if not isinstance(raw['scopes'], list) or not 1 <= len(raw['scopes']) <= 128:
        raise ValueError('testing_plan_scopes_invalid')
    scopes, scope_ids = [], set()
    matrix_keys = {target_key(t) for t in state.get('target_matrix', [])}
    for scope in raw['scopes']:
        if not isinstance(scope, dict) or set(scope) != {'target', 'cases'}:
            raise ValueError('testing_plan_scope_invalid')
        target = scope['target']
        if not isinstance(target, dict) or set(target) != set(TARGET_KEYS) or any(not isinstance(v, str) or len(v) > 200 for v in target.values()):
            raise ValueError('testing_plan_target_invalid')
        if target_key(target) in scope_ids or target_key(target) not in matrix_keys:
            raise ValueError('testing_plan_target_mismatch')
        scope_ids.add(target_key(target))
        if not isinstance(scope['cases'], list) or len(scope['cases']) != len(expected):
            raise ValueError('testing_plan_source_incomplete')
        decisions, seen = [], set()
        for case in scope['cases']:
            if not isinstance(case, dict) or set(case) != {'case_id', 'status', 'reason', 'reference'}:
                raise ValueError('testing_plan_decision_invalid')
            cid = case['case_id']
            if not isinstance(cid, str) or cid not in expected or cid in seen or not isinstance(case['status'], str) or case['status'] not in STATUSES:
                raise ValueError('testing_plan_decision_invalid')
            seen.add(cid)
            if any(not isinstance(case[k], str) or len(case[k]) > 2000 for k in ('reason', 'reference')):
                raise ValueError('testing_plan_decision_invalid')
            if case['status'] != 'applicable':
                text(case['reason'], 'decision_reason')
                text(case['reference'], 'decision_reference')
            decisions.append(deepcopy(case))
        scopes.append({'target': deepcopy(target), 'cases': sorted(decisions, key=lambda c: c['case_id'])})
    if scope_ids != matrix_keys:
        raise ValueError('testing_plan_scope_incomplete')
    if not isinstance(raw['parts'], list) or not 1 <= len(raw['parts']) <= 64:
        raise ValueError('testing_plan_parts_invalid')
    parts, ids, total, represented = [], set(), 0, {key: set() for key in scope_ids}
    scopes_by_key = {target_key(s['target']): s for s in scopes}
    for part in raw['parts']:
        if not isinstance(part, dict) or set(part) - {'max_full_runs', 'preparation_requirements', 'quality_baseline_id', 'quality_context_id'} != {'part_id', 'title', 'kind', 'priority', 'depends_on', 'target', 'script_commit', 'dataset_ref', 'rows', 'case_wall_budget_sec'}:
            raise ValueError('testing_plan_part_invalid')
        pid = text(part['part_id'], 'part_id', 80)
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', pid) or pid in ids:
            raise ValueError('testing_plan_part_duplicate')
        ids.add(pid)
        text(part['title'], 'title', 200)
        if not isinstance(part['kind'], str) or part['kind'] not in {'case_suite', 'data_sweep'} or type(part['priority']) is not int or not 0 <= part['priority'] <= 100:
            raise ValueError('testing_plan_part_kind_priority_invalid')
        if not isinstance(part['depends_on'], list) or len(part['depends_on']) > 64 or any(not isinstance(d, str) for d in part['depends_on']) or len(set(part['depends_on'])) != len(part['depends_on']):
            raise ValueError('testing_plan_dependencies_invalid')
        if not isinstance(part['script_commit'], str) or not SHA.fullmatch(part['script_commit']):
            raise ValueError('testing_plan_script_commit_required')
        if 'quality_baseline_id' in part:
            text(part['quality_baseline_id'], 'quality_baseline_id', 128)
        if 'quality_context_id' in part:
            if 'quality_baseline_id' not in part:
                raise ValueError('testing_plan_quality_baseline_required')
            text(part['quality_context_id'], 'quality_context_id', 128)
        text(part['dataset_ref'], 'dataset_ref')
        if type(part['case_wall_budget_sec']) is not int or not 0 <= part['case_wall_budget_sec'] <= 86400:
            raise ValueError('testing_plan_budget_invalid')
        if not isinstance(part['target'], dict) or set(part['target']) != set(TARGET_KEYS):
            raise ValueError('testing_plan_part_target_invalid')
        key = target_key(part['target'])
        if key not in scopes_by_key:
            raise ValueError('testing_plan_part_target_mismatch')
        allowed = {c['case_id'] for c in scopes_by_key[key]['cases'] if c['status'] in {'applicable', 'blocked'}} & selected
        if not isinstance(part['rows'], list) or not 1 <= len(part['rows']) <= 10000:
            raise ValueError('testing_plan_rows_invalid')
        rows, row_ids, combinations, per_case = [], set(), set(), Counter()
        for row in part['rows']:
            if not isinstance(row, dict) or set(row) != {'id', 'case_id', 'inputs'}:
                raise ValueError('testing_plan_row_invalid')
            rid = text(row['id'], 'row_id', 80)
            cid = row['case_id']
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', rid) or rid in row_ids or not isinstance(cid, str) or cid not in allowed:
                raise ValueError('testing_plan_row_scope_invalid')
            inputs = validate_runtime_data(row['inputs'])
            combo = (cid, digest(inputs))
            if combo in combinations:
                raise ValueError('testing_plan_duplicate_combination')
            row_ids.add(rid); combinations.add(combo); per_case[cid] += 1
            if per_case[cid] > 100:
                raise ValueError('testing_plan_matrix_row_limit')
            rows.append({'id': rid, 'case_id': cid, 'inputs': inputs, 'inputs_hash': digest(inputs)})
            represented[key].add(cid)
        total += len(rows)
        if total > 10000:
            raise ValueError('testing_plan_execution_limit')
        requirements = part.get('preparation_requirements', [])
        if not isinstance(requirements, list) or len(requirements) > 100:
            raise ValueError('testing_preparation_requirements_invalid')
        for requirement in requirements:
            if not isinstance(requirement, dict) or set(requirement) != {'recipe_id', 'recipe_revision'}:
                raise ValueError('testing_preparation_requirements_invalid')
            text(requirement['recipe_id'], 'recipe_id', 128)
            text(requirement['recipe_revision'], 'recipe_revision', 128)
        if len({r['recipe_id'] for r in requirements}) != len(requirements):
            raise ValueError('testing_preparation_requirements_duplicate')
        max_runs = part.get('max_full_runs')
        if 'max_full_runs' in part and (type(max_runs) is not int or not 1 <= max_runs <= 20):
            raise ValueError('testing_plan_retry_budget_invalid')
        fixed = {**deepcopy(part), 'rows': rows, 'preparation_requirements': deepcopy(requirements)}
        fixed['manifest_hash'] = digest(fixed)
        parts.append(fixed)
    for scope in scopes:
        required = {c['case_id'] for c in scope['cases'] if c['status'] in {'applicable', 'blocked'}} & selected
        if required != represented[target_key(scope['target'])]:
            raise ValueError('testing_plan_applicable_scope_incomplete')
        suites = [p for p in parts if p['kind'] == 'case_suite' and target_key(p['target']) == target_key(scope['target'])]
        if len(suites) > 1:
            raise ValueError('testing_plan_single_case_suite_required_per_target')
        if suites and {r['case_id'] for r in suites[0]['rows']} != required:
            raise ValueError('testing_plan_case_suite_incomplete')
    by_id = {p['part_id']: p for p in parts}
    visited = set()
    def check(pid, stack):
        if pid in stack:
            raise ValueError('testing_plan_dependency_cycle')
        if pid in visited:
            return
        for dep in by_id[pid]['depends_on']:
            if dep not in by_id:
                raise ValueError('testing_plan_dependency_missing')
            check(dep, stack | {pid})
        visited.add(pid)
    for pid in by_id:
        check(pid, set())
    plan = {**deepcopy(raw), 'scopes': scopes, 'parts': parts}
    plan['source_read_id'] = state['source_read_id']
    plan['source_hash'] = (state.get('source') or {}).get('content_hash', '')
    plan['plan_hash'] = digest(plan)
    return plan


def required_units(state):
    plan = state.get('testing_plan')
    if not plan:
        return set(state['expected_units'])
    selected = set((state.get('selection') or {}).get('case_ids', state['expected_units']))
    return {c['case_id'] for s in plan['scopes'] for c in s['cases'] if c['status'] in {'applicable', 'blocked', 'unknown'}} & selected


def matrix_units(plan, target):
    return {c['case_id'] for s in plan['scopes'] if target_key(s['target']) == target_key(target)
            for c in s['cases'] if c['status'] in {'applicable', 'blocked'}}


def part_for(state, part_id):
    part = next((p for p in (state.get('testing_plan') or {}).get('parts', []) if p['part_id'] == part_id), None)
    if not part:
        raise ValueError('testing_plan_part_required')
    return part


def run_budget_exhausted(state, part, contexts, *, full):
    overrides = state.get('testing_control', {}).get('run_budgets', {})
    limit = overrides.get(part['part_id'], part.get('max_full_runs'))
    return full and limit is not None and sum(bool(c.get('full_manifest') or c.get('incremental_rerun')) for c in contexts) >= limit


def admission(state, task):
    """Validate every expanded input, including partial diagnostic executions."""
    part = part_for(state, (task.get('workflow_binding') or {}).get('plan_part_id', ''))
    if state.get('testing_control', {}).get('status', 'running') != 'running':
        raise ValueError('testing_plan_not_running')
    if task.get('revision') != part['script_commit']:
        raise ValueError('testing_plan_revision_mismatch')
    binding = task.get('quality_binding') or {}
    if part.get('quality_baseline_id'):
        if (binding.get('baseline_id') != part['quality_baseline_id']
                or (binding.get('context_id') or '') != part.get('quality_context_id', '')
                or not binding.get('baseline_hash')
                or (part.get('quality_context_id') and not binding.get('context_hash'))):
            raise ValueError('testing_plan_quality_binding_mismatch')
    if task.get('coverage') == 'per_device':
        raise ValueError('testing_plan_per_device_not_supported')
    if task.get('run_id') not in state.get('task_contexts', {}):
        for tid, context in state.get('task_contexts', {}).items():
            if context.get('plan_part_id') == part['part_id'] and any(r.get('status') in {'pending', 'running', 'queued'} for r in state.get('testing_run_receipts', {}).get(tid, [])):
                raise ValueError('testing_plan_original_run_pending')
            if context.get('plan_part_id') == part['part_id'] and any(r.get('resource_isolated') or r.get('execution_started') == 'unknown' or r.get('business_baseline_pending') for r in state.get('testing_run_receipts', {}).get(tid, [])):
                raise ValueError('testing_plan_original_write_unknown')
        current = progress(state)
        finished = next(p['testing_closed'] for p in current['parts'] if p['part_id'] == part['part_id'])
        ready = finished or part['part_id'] in {r['part_id'] for r in current['next_actions']}
        part_units = {r['case_id'] for r in part['rows']}
        dependency_blocked = any(d['unit'] in part_units and d['status'] in {'waiting', 'failed', 'unknown'} for d in state.get('dependencies', []))
        if finished and (preparation_blocked(state, part) or dependency_blocked):
            ready = False
    expected = {(r['case_id'], r['inputs_hash']) for r in part['rows']}
    actual = []
    for case in task['cases']:
        contract = case['execution_contract']
        if not target_matches(part['target'], contract['target'], contract['inputs_hash']):
            raise ValueError('testing_plan_execution_target_mismatch')
        actual.append((case['case_id'], contract['inputs_hash']))
    if len(set(actual)) != len(actual) or not set(actual) <= expected:
        raise ValueError('testing_plan_execution_manifest_mismatch')
    full = bool(actual) and set(actual) == expected
    from mino_nexus.contract.testing_rerun import validate as validate_rerun
    rerun = validate_rerun(state, part, task, actual)
    if rerun and task.get('run_id') not in state.get('task_contexts', {}):
        selected = {unit for unit, _ in actual}
        current_parts = {p['part_id']: p for p in progress(state)['parts']}
        dependencies = any(d['unit'] in selected and d['status'] in {'waiting', 'failed', 'unknown'} for d in state.get('dependencies', []))
        ready = (not preparation_blocked(state, part) and not dependencies
                 and all(current_parts[pid]['testing_closed'] for pid in part['depends_on']))
    if task.get('run_id') not in state.get('task_contexts', {}):
        contexts = [c for c in state.get('task_contexts', {}).values() if c.get('plan_part_id') == part['part_id'] and c.get('plan_hash') == state['testing_plan']['plan_hash']]
        if run_budget_exhausted(state, part, contexts, full=full or bool(rerun)):
            raise ValueError('testing_plan_retry_budget_exhausted')
        if not ready:
            raise ValueError('testing_plan_part_not_ready')
    return {'plan_part_id': part['part_id'], 'plan_hash': state['testing_plan']['plan_hash'],
            'manifest_hash': part['manifest_hash'], 'full_manifest': full, **rerun}


def run_recipe(state, part):
    matrix = {}
    for row in part['rows']:
        matrix.setdefault(row['case_id'], []).append({'id': row['id'], 'inputs': deepcopy(row['inputs'])})
    return {'workflow_id': state['workflow_id'], 'plan_part_id': part['part_id'],
            'app_id': part['target']['app_id'], 'env_profile': part['target']['environment'],
            'env_surface': part['target']['surface'], 'expected_build': part['target']['build'],
            'revision': part['script_commit'], 'coverage': 'once',
            'script_targets': [{'requirement_id': state.get('requirement_id', ''), 'case_ids': sorted(matrix)}],
            'case_matrix': matrix, 'case_wall_budget_sec': part['case_wall_budget_sec'],
            **{key: part[key] for key in ('quality_baseline_id', 'quality_context_id') if key in part}}


def progress(state):
    plan = state.get('testing_plan')
    if not plan:
        return None
    admissions = state.get('task_contexts', {})
    runs = state.get('testing_run_receipts', {})
    parts = []
    for part in plan['parts']:
        contexts = [(tid, c) for tid, c in admissions.items() if c.get('plan_part_id') == part['part_id'] and c.get('plan_hash') == plan['plan_hash']]
        full = [(tid, c) for tid, c in contexts if c.get('full_manifest') and c.get('manifest_hash') == part['manifest_hash']]
        from mino_nexus.contract.testing_rerun import current_rows
        current = current_rows(state, part)
        tid, rows, valid = current['run_id'], current['rows'], current['valid']
        expected = {(r['case_id'], r['inputs_hash']) for r in part['rows']}
        executed = sum(bool(r.get('executed')) for r in rows) if valid else 0
        judged = sum(bool(r.get('judged') and r.get('evidence_bound') and not r.get('resource_isolated') and r.get('execution_started') != 'unknown' and not r.get('business_baseline_pending')) for r in rows) if valid else 0
        passed = sum(bool(r.get('judged') and r.get('evidence_bound') and r.get('status') == 'passed' and r.get('disposition') == 'verified') for r in rows) if valid else 0
        completed = valid and executed == judged == len(expected)
        counts = Counter(r.get('status', 'pending') for r in rows) if valid else Counter()
        parts.append({'part_id': part['part_id'], 'title': part['title'], 'kind': part['kind'], 'priority': state.get('testing_control', {}).get('priorities', {}).get(part['part_id'], part['priority']),
            'target': deepcopy(part['target']), 'depends_on': part['depends_on'], 'manifest_hash': part['manifest_hash'],
            'run_id': tid, 'base_full_run_id': current['base_full_run_id'], 'aggregation_mode': current['aggregation_mode'], 'expected': len(expected), 'executed': executed, 'judged': judged, 'passed': passed,
            'failed': counts['failed'], 'blocked': counts['blocked'], 'remaining': len(expected) - judged,
            'testing_closed': completed, 'all_verified': completed and passed == len(expected),
            'partial_run_ids': [t for t, c in contexts if not c.get('full_manifest') and not c.get('incremental_rerun')],
            'incremental_run_ids': [t for t, c in contexts if c.get('incremental_rerun')],
            'superseded_full_run_ids': [t for t, _ in full if t != tid], 'receipts': deepcopy(rows)})
    from datetime import datetime, timezone
    from mino_nexus.contract.agent_workflow import _time
    clock = datetime.now(timezone.utc).timestamp()
    preparations = list(state.get('testing_preparations', {}).values())
    decisions = Counter(c['status'] for s in plan['scopes'] for c in s['cases'])
    blocked_units = {d['unit'] for d in state.get('dependencies', []) if d['status'] != 'resolved'}
    scheduling_blocked_units = {d['unit'] for d in state.get('dependencies', []) if d['status'] in {'waiting', 'failed', 'unknown'}}
    ready = []
    by_id = {p['part_id']: p for p in parts}
    order = sorted(parts, key=lambda p: (-p['priority'], p['part_id']))
    for p in order:
        if p['testing_closed']:
            continue
        source = part_for(state, p['part_id'])
        if any(not by_id[d]['testing_closed'] for d in p['depends_on']):
            continue
        scope = next(s for s in plan['scopes'] if target_key(s['target']) == target_key(p['target']))
        blockers = [c for c in scope['cases'] if c['case_id'] in {r['case_id'] for r in source['rows']} and c['status'] in {'blocked', 'unknown'}]
        requirements = source.get('preparation_requirements', [])
        required_preparations = [next((p for p in preparations if p['part_id'] == source['part_id'] and p['recipe_id'] == r['recipe_id'] and p['recipe_revision'] == r['recipe_revision']), None) for r in requirements]
        unavailable_preparations = any(not p or p['status'] != 'ready' or not p.get('expires_at') or _time(p['expires_at']) <= clock for p in required_preparations)
        if (blockers and not requirements) or unavailable_preparations or any(r['case_id'] in scheduling_blocked_units for r in source['rows']):
            continue
        related = [r for tid, values in runs.items() if admissions.get(tid, {}).get('plan_part_id') == p['part_id'] for r in values]
        if any(r.get('resource_isolated') or r.get('execution_started') == 'unknown' or r.get('business_baseline_pending') for r in related):
            continue
        if p['run_id'] and any(r.get('status') in {'pending', 'running', 'queued'} for r in p['receipts']):
            continue
        if run_budget_exhausted(state, source, (c for c in admissions.values() if c.get('plan_part_id') == p['part_id'] and c.get('plan_hash') == plan['plan_hash']), full=True):
            continue
        ready.append({'part_id': p['part_id'], 'priority': p['priority'], 'action': 'run_full_manifest', 'run': run_recipe(state, source)})
    control = state.get('testing_control', {'status': 'running'})
    if control['status'] != 'running':
        ready = []
    if plan['ordering'] == 'strict':
        first = next((p for p in order if not p['testing_closed']), None)
        chain = set()
        def dependencies(pid):
            if pid in chain or by_id[pid]['testing_closed']:
                return
            chain.add(pid)
            for dep in by_id[pid]['depends_on']:
                dependencies(dep)
        if first:
            dependencies(first['part_id'])
        ready = [r for r in ready if r['part_id'] in chain][:1]
    selected = set((state.get('selection') or {}).get('case_ids', state['expected_units']))
    suite_consistent, full_suite_targets = True, True
    for scope in plan['scopes']:
        required = {c['case_id'] for c in scope['cases'] if c['status'] in {'applicable', 'blocked'}} & selected
        suites = [p for p in plan['parts'] if p['kind'] == 'case_suite' and target_key(p['target']) == target_key(scope['target'])]
        complete = len(suites) == 1 and {r['case_id'] for r in suites[0]['rows']} == required
        suite_consistent = suite_consistent and (not suites or complete)
        full_suite_targets = full_suite_targets and (not required or complete)
    unsafe_receipts = [r for values in runs.values() for r in values if r.get('resource_isolated') or r.get('execution_started') == 'unknown' or r.get('business_baseline_pending')]
    unsafe_preparations = [p for p in preparations if p['status'] in {'unknown', 'cleanup'}]
    closed = bool(parts) and suite_consistent and all(p['testing_closed'] for p in parts) and not decisions['unknown'] and not blocked_units and not unsafe_receipts and not unsafe_preparations and control['status'] not in {'cancelled', 'paused'}
    return {'contract': 'testing_plan.v1', 'plan_hash': plan['plan_hash'], 'source_read_id': plan['source_read_id'],
            'ordering': plan['ordering'], 'control': deepcopy(control), 'decision_counts': dict(decisions),
            'unsafe_execution_count': len(unsafe_receipts), 'unsafe_preparation_count': len(unsafe_preparations),
            'source_expected': len(state['expected_units']), 'parts': parts, 'next_actions': ready,
            'testing_closed': closed, 'all_verified': closed and all(p['all_verified'] for p in parts),
            'case_suite_consistent': suite_consistent, 'single_run_suite_targets_complete': full_suite_targets,
            'requirement_all_verified': closed and full_suite_targets and all(p['all_verified'] for p in parts) and not decisions['excluded'] and not decisions['not_applicable'] and (state.get('selection') or {}).get('kind', 'full') == 'full',
            'execution_expected': sum(p['expected'] for p in parts), 'executed': sum(p['executed'] for p in parts),
            'judged': sum(p['judged'] for p in parts), 'passed': sum(p['passed'] for p in parts)}


def sync_receipts(state, tasks, owner):
    from mino_nexus.contract.workflow_receipts import reduce_receipts
    state['testing_run_receipts'] = {}
    for tid, context in state.get('task_contexts', {}).items():
        if context.get('plan_part_id'):
            isolated = {**state, 'task_contexts': {tid: context}, 'target_matrix': []}
            _, rows = reduce_receipts(isolated, {tid: tasks.get(tid)}, owner=owner)
            state['testing_run_receipts'][tid] = [r for values in rows.values() for r in values]


def brief_progress(value):
    if not value:
        return None
    return {**{k: deepcopy(v) for k, v in value.items() if k not in {'parts', 'next_actions', 'control'}},
            'control': {k: deepcopy(v) for k, v in value['control'].items() if k != 'history'},
            'parts': [{k: deepcopy(v) for k, v in p.items() if k not in {'receipts', 'partial_run_ids', 'incremental_run_ids', 'superseded_full_run_ids'}} for p in value['parts']],
            'next_actions': [{k: v for k, v in r.items() if k != 'run'} for r in value['next_actions']]}


def preparation_blocked(state, part):
    from datetime import datetime, timezone
    from mino_nexus.contract.agent_workflow import _time
    now = datetime.now(timezone.utc).timestamp()
    requirements = part.get('preparation_requirements', [])
    records = list(state.get('testing_preparations', {}).values())
    for requirement in requirements:
        record = next((p for p in records if p['part_id'] == part['part_id'] and p['recipe_id'] == requirement['recipe_id'] and p['recipe_revision'] == requirement['recipe_revision']), None)
        if not record or record['status'] != 'ready' or not record.get('expires_at') or _time(record['expires_at']) <= now:
            return True
    return False
