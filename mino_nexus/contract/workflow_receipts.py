"""Match immutable admissions before reducing any workflow execution result."""
from copy import deepcopy
from mino_nexus.contract.quality import digest

from mino_nexus.contract.case_receipts import project
from mino_nexus.contract.execution_report import has_formal_evidence, purpose, result


def require_task_scope(state, task, *, owner=None):
    binding = task.get('workflow_binding') or {}
    if (task.get('project_id') != state.get('project_id')
            or owner is not None and task.get('owner_user_id') != owner
            or binding.get('workflow_id') != state.get('workflow_id')
            or binding.get('source_read_id') != state.get('source_read_id')
            or binding.get('source_content_hash') != (state.get('source') or {}).get('content_hash')):
        raise ValueError('formal_verification_context_mismatch')
    admission = (state.get('task_contexts') or {}).get(task.get('task_id') or task.get('run_id'))
    if not admission or not admission.get('executions'):
        raise ValueError('formal_verification_admission_missing')
    return admission


def reduce_receipts(state, tasks, *, owner):
    """Each required target is reduced only from its newest registered admission."""
    latest = {}
    for task_id, admission in sorted((state.get('task_contexts') or {}).items(),
                                     key=lambda pair: (pair[1].get('sequence', 0), pair[0])):
        for execution in admission.get('executions') or []:
            latest[(execution['unit'], execution['target_id'])] = (task_id, execution)
    by_unit = {}
    for (unit, target_id), (task_id, execution) in latest.items():
        if unit not in state.get('expected_units', []):
            continue
        row = {'unit': unit, 'target_id': target_id, 'task_id': task_id,
               'admitted_at': (state['task_contexts'][task_id]).get('admitted_at', ''), 'target': deepcopy(execution['target']), 'status': 'pending', 'disposition': 'unconfirmed'}
        task = tasks.get(task_id)
        if task:
            try:
                require_task_scope(state, task, owner=owner)
            except ValueError:
                row['reason_code'] = 'formal_verification_context_mismatch'
            else:
                matches = [case for case in task.get('cases') or [] if case.get('case_id') == unit
                           and case.get('sn') == execution['sn']]
                if len(matches) == 1:
                    case = matches[0]
                    contract = case.get('execution_contract') or {}
                    valid = (purpose(case, task) == 'formal' and digest(contract) == execution.get('contract_hash', digest(execution.get('contract', {})))
                             and (case.get('revision') or task.get('revision')) == execution.get('script_commit', (execution.get('contract') or {}).get('script_commit')))
                    if valid:
                        row['status'] = result(case, task)
                        receipt = next((r for r in project(task)['case_receipts']
                                        if r['case_id'] == unit and r['sn'] == execution['sn']), {})
                        row.update(disposition=receipt.get('disposition', 'unconfirmed'),
                                   receipt_id=receipt.get('receipt_id', ''),
                                   reason_code=receipt.get('reason_code', ''),
                                   source_hash=case.get('source_hash', ''),
                                   session_id=case.get('session_id', ''),
                                   attempt_id=case.get('attempt_id', ''),
                                   accepted_differences=deepcopy(case.get('accepted_differences') or []))
                        row['executed'] = bool(case.get('case_body_started') is True and case.get('record_source') == 'scout')
                        from mino_nexus.contract.execution_evidence import bound
                        row['implemented'] = bound(case, task)
                        from mino_nexus.contract.execution_evidence import judged
                        row['judged'] = judged(case, task)
                        row['finished_at'] = case.get('finished_at', '')
                        row['resource_isolated'] = case.get('resource_isolated', False)
                        row['business_baseline_pending'] = task.get('business_baseline_pending', False)
                        row['execution_started'] = case.get('execution_started', '')
                        if row['status'] == 'passed' and not has_formal_evidence(case, task):
                            row.update(status='unverified', disposition='unconfirmed', judged=False)
        by_unit.setdefault(unit, []).append(row)
    for target in state.get('target_matrix', []):
        for unit in target['case_ids']:
            rows = by_unit.setdefault(unit, [])
            if not any(all(r['target'].get(k) == target.get(k) for k in ('app_id', 'platform', 'environment', 'surface', 'build')) for r in rows):
                rows.append({'unit': unit, 'target_id': '', 'task_id': '', 'target': deepcopy(target),
                             'status': 'pending', 'disposition': 'unconfirmed', 'reason_code': 'target_not_admitted'})
    dispositions = {}
    priority = ('product_mismatch', 'bug', 'script_repair', 'source_repair', 'build_mismatch',
                'precondition_creatable', 'precondition_historical', 'accepted_difference', 'unconfirmed')
    aliases = {'precondition': 'precondition_creatable'}
    for unit, rows in by_unit.items():
        kinds = {aliases.get(r['disposition'], r['disposition']) for r in rows}
        if rows and all(r['status'] == 'passed' and r['disposition'] == 'verified' for r in rows):
            dispositions[unit] = 'verified'
        else:
            dispositions[unit] = next((kind for kind in priority if kind in kinds), 'unconfirmed')
    return dispositions, by_unit
