"""Explicit partial formal reruns preserve a frozen full-run lineage."""
from copy import deepcopy
from mino_nexus.contract.quality import digest
from mino_nexus.contract.workflow_results import terminal_decision, target_matches


def current_rows(state, part):
    plan_hash = state['testing_plan']['plan_hash']
    contexts = [(tid, ctx) for tid, ctx in state.get('task_contexts', {}).items()
                if ctx.get('plan_part_id') == part['part_id'] and ctx.get('plan_hash') == plan_hash
                and ctx.get('manifest_hash') == part['manifest_hash']]
    contexts.sort(key=lambda pair: (pair[1]['sequence'], pair[0]))
    expected = {(r['case_id'], r['inputs_hash']) for r in part['rows']}
    tip, root, combined = '', '', {}
    for tid, ctx in contexts:
        rows = state.get('testing_run_receipts', {}).get(tid, [])
        if ctx.get('full_manifest'):
            tip, root = tid, tid
            combined = {(r['unit'], r.get('inputs_hash', '')): deepcopy(r) for r in rows}
        elif ctx.get('incremental_rerun') and ctx.get('rerun_base_run_id') == tip and tip:
            keys = {(e['unit'], e['inputs_hash']) for e in ctx.get('executions', [])}
            selected = set(ctx.get('rerun_case_ids', []))
            if not keys or keys != {k for k in expected if k[0] in selected}:
                continue
            actual = {(r['unit'], r.get('inputs_hash', '')): r for r in rows}
            if set(actual) != keys or len(rows) != len(keys):
                continue
            combined.update({key: deepcopy(actual[key]) for key in keys})
            tip = tid
    rows = list(combined.values())
    valid = bool(tip) and set(combined) == expected and len(rows) == len(expected)
    return {'run_id': tip, 'base_full_run_id': root, 'rows': rows, 'valid': valid,
            'aggregation_mode': 'incremental_formal_lineage' if tip != root else 'single_full_run'}


def validate(state, part, task, actual):
    binding = task.get('workflow_binding') or {}
    request = binding.get('rerun_request_id', '')
    if not request:
        if binding.get('rerun_base_run_id'):
            raise ValueError('testing_rerun_request_required')
        return {}
    if (not isinstance(request, str) or len(request) > 128 or
            not all(c.isalnum() or c in '_.:-' for c in request)):
        raise ValueError('testing_rerun_request_invalid')
    selected = {cid for cid, _ in actual}
    expected = {(r['case_id'], r['inputs_hash']) for r in part['rows'] if r['case_id'] in selected}
    if not selected or set(actual) != expected:
        raise ValueError('testing_rerun_complete_case_inputs_required')
    existing = state.get('task_contexts', {}).get(task.get('run_id'))
    if existing and existing.get('incremental_rerun'):
        if (existing.get('rerun_request_id') != request or existing.get('rerun_base_run_id') != binding.get('rerun_base_run_id')
                or existing.get('rerun_manifest_hash') != digest(sorted(actual))):
            raise ValueError('testing_rerun_admission_conflict')
        return {k: existing[k] for k in ('incremental_rerun', 'rerun_request_id', 'rerun_base_run_id', 'rerun_case_ids', 'rerun_manifest_hash')}
    current = current_rows(state, part)
    if (not current['valid'] or binding.get('rerun_base_run_id') != current['run_id']
            or not all(terminal_decision(r) for r in current['rows'])):
        raise ValueError('testing_rerun_original_run_not_settled')
    if not all(r.get('script_commit') == part['script_commit'] and
               target_matches(part['target'], r.get('target', {}), r.get('inputs_hash', '')) for r in current['rows']):
        raise ValueError('testing_rerun_original_binding_mismatch')
    return {'incremental_rerun': True, 'rerun_request_id': request,
            'rerun_base_run_id': current['run_id'], 'rerun_case_ids': sorted(selected),
            'rerun_manifest_hash': digest(sorted(actual))}
