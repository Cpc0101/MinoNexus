from copy import deepcopy
from mino_nexus.contract.quality import digest

from mino_nexus.contract.case_receipts import project
from mino_nexus.contract.execution_report import has_formal_evidence, purpose, result

LIVE_TASK = frozenset({'running', 'queued'})
FABRIC_LIVE = frozenset({'starting', 'queued', 'running', 'cancelling'})


def is_fabric_run(task):
    return isinstance(task, dict) and 'fabric_lease_id' in task and 'request_digest' in task


def _fabric_case(task, unit):
    result = task.get('result') if isinstance(task.get('result'), dict) else {}
    return next((c for c in result.get('cases') or [] if isinstance(c, dict) and c.get('case_id') == unit), None)


def _fabric_obligations(state, unit, status, receipt_id, artifacts):
    atoms = (state or {}).get('obligation_index', {}).get(unit, [])
    artifact_id = artifacts[0] if artifacts else ''
    return [{**deepcopy(part), 'status': status, 'observation_id': receipt_id,
             'artifact_id': artifact_id, 'checker': 'fabric_playwright_assertions'} for part in atoms]


def _fabric_classified_disposition(state, unit, run_id):
    if not state or not run_id:
        return ''
    for attempt in reversed(state.get('attempts') or []):
        if (attempt.get('unit') == unit and attempt.get('stage') == 'verification'
                and attempt.get('task_id') == run_id and attempt.get('outcome')):
            disp = str(attempt.get('disposition') or '')
            if disp and disp != 'verified':
                return disp
    return ''


def fabric_row(row, task, execution, *, state=None):
    """Project one Fabric (mino-runner) case receipt onto a workflow execution row.

    Honest PASS: only a completed runner framework with a passed case that carries at least one
    real, passing expect() assertion and zero case errors is verified. Everything else stays
    unconfirmed until classified or re-run."""
    unit, run_id = row['unit'], task.get('run_id') or ''
    row.update(source='fabric', receipt_id=f'fabric:{run_id}:{unit}', script_commit=task.get('revision') or '',
               admission_valid=True, implemented=True, executed=False, judged=False, evidence_bound=False,
               record_sealed=False, resource_isolated=False, business_baseline_pending=False,
               execution_started='', obligation_results=[], recipes=[], accepted_differences=[],
               session_id='', attempt_id='', source_hash='', finished_at=task.get('finished_at') or '')
    if unit not in (task.get('cases') or []) or task.get('revision') != execution.get('script_commit'):
        row.update(status='unverified', reason_code='fabric_admission_mismatch')
        return row
    status = task.get('status')
    if status in FABRIC_LIVE:
        row.update(status='pending', reason_code='')
        return row
    case = _fabric_case(task, unit)
    if status not in {'passed', 'failed'} or task.get('framework_status') != 'completed' or case is None:
        row.update(status='unverified', reason_code=f'fabric_run_{status or "unknown"}')
        return row
    assertions = [a for a in case.get('assertions') or [] if isinstance(a, dict)]
    artifacts = [a.get('artifact_id') for a in case.get('artifacts') or [] if isinstance(a, dict) and a.get('artifact_id')]
    errors = [str(e)[:400] for e in (case.get('errors') or [])[:5]]
    row.update(record_sealed=True, assertions=len(assertions), artifacts=artifacts, errors=errors)
    case_status = case.get('status')
    if case_status == 'passed':
        if not assertions or not all(a.get('passed') is True for a in assertions) or errors:
            row.update(status='unverified', reason_code='fabric_no_effective_assertions')
            return row
        row.update(status='passed', disposition='verified', executed=True, judged=True, evidence_bound=True,
                   reason_code='', obligation_results=_fabric_obligations(state, unit, 'pass', row['receipt_id'], artifacts))
    elif case_status == 'failed':
        judged = bool(assertions or errors)
        classified = _fabric_classified_disposition(state, unit, run_id) if judged else ''
        row.update(status='failed', disposition=classified or 'unconfirmed', executed=True, judged=judged,
                   evidence_bound=judged, reason_code='fabric_case_failed', classifiable=judged)
        if judged:
            row['obligation_results'] = _fabric_obligations(state, unit, 'fail', row['receipt_id'], artifacts)
    else:
        row.update(status='unverified', reason_code=f'fabric_case_{case_status or "unknown"}')
    return row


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
               'admitted_at': (state['task_contexts'][task_id]).get('admitted_at', ''), 'target': deepcopy(execution['target']), 'inputs_hash': execution.get('inputs_hash', ''), 'status': 'pending', 'disposition': 'unconfirmed'}
        task = tasks.get(task_id)
        if task and is_fabric_run(task):
            try:
                require_task_scope(state, task, owner=owner)
            except ValueError:
                row.update(status='unverified', reason_code='formal_verification_context_mismatch')
            else:
                fabric_row(row, task, execution, state=state)
            by_unit.setdefault(unit, []).append(row)
            continue
        if task:
            try:
                require_task_scope(state, task, owner=owner)
            except ValueError:
                row['reason_code'] = 'formal_verification_context_mismatch'
            else:
                matches = [case for case in task.get('cases') or [] if case.get('case_id') == unit
                           and case.get('sn') == execution['sn']
                           and case.get('execution_target_id', target_id) == target_id
                           and digest(case.get('execution_contract') or {}) == execution.get('contract_hash', digest(execution.get('contract', {})))]
                if len(matches) == 1:
                    case = matches[0]
                    contract = case.get('execution_contract') or {}
                    valid = (purpose(case, task) == 'formal' and digest(contract) == execution.get('contract_hash', digest(execution.get('contract', {})))
                             and (case.get('revision') or task.get('revision')) == execution.get('script_commit', (execution.get('contract') or {}).get('script_commit')))
                    if valid:
                        row.update(admission_valid=True, record_sealed=case.get('sealed') is True and case.get('record_source') == 'scout')
                        row['status'] = result(case, task)
                        receipt = next((r for r in project(task)['case_receipts']
                                        if r['case_id'] == unit and r['sn'] == execution['sn']
                                        and r.get('session_id') == case.get('session_id')
                                        and r.get('attempt_id') == case.get('attempt_id')), {})
                        row.update(disposition=receipt.get('disposition', 'unconfirmed'),
                                   receipt_id=receipt.get('receipt_id', ''),
                                   reason_code=receipt.get('reason_code', ''),
                                   source_hash=case.get('source_hash', ''),
                                   session_id=case.get('session_id', ''),
                                   attempt_id=case.get('attempt_id', ''),
                                   accepted_differences=deepcopy(case.get('accepted_differences') or []))
                        row['script_commit'] = contract.get('script_commit', '')
                        row['recipes'] = deepcopy((case.get('execution_evidence') or {}).get('recipes', []))
                        row['executed'] = bool(case.get('case_body_started') is True and case.get('record_source') == 'scout')
                        from mino_nexus.contract.execution_evidence import bound
                        row['implemented'] = bound(case, task)
                        row['evidence_bound'] = row['implemented']
                        row['inputs_hash'] = contract.get('inputs_hash', '')
                        if row['evidence_bound']:
                            row['obligation_results'] = deepcopy((case.get('execution_evidence') or {}).get('obligation_results', []))
                            if not row['obligation_results'] and not (case.get('test_report') or {}).get('items_truncated'):
                                index = {p['id']: p for p in state.get('obligation_index', {}).get(unit, [])}
                                for item in (case.get('test_report') or {}).get('items', []):
                                    for part in item.get('obligations', []):
                                        if part['id'] in index:
                                            row['obligation_results'].append({**deepcopy(index[part['id']]), 'status': part['status'],
                                                'observation_id': item.get('observation_id', ''), 'checker': 'legacy_clause_evidence'})
                        from mino_nexus.contract.execution_evidence import judged
                        row['judged'] = judged(case, task)
                        row['finished_at'] = case.get('finished_at', '')
                        row['resource_isolated'] = case.get('resource_isolated', False)
                        row['business_baseline_pending'] = task.get('business_baseline_pending', False)
                        row['execution_started'] = case.get('execution_started', '')
                        if row['status'] == 'passed' and not has_formal_evidence(case, task):
                            row.update(status='unverified', disposition='unconfirmed', judged=False)
                else:
                    matched = [case for case in task.get('cases') or [] if case.get('case_id') == unit
                               and case.get('sn') == execution['sn']
                               and case.get('execution_target_id', target_id) == target_id]
                    if matched and not any(case.get('execution_contract') for case in matched) and task.get('status') not in LIVE_TASK:
                        row.update(status=result(matched[0], task), disposition='unconfirmed',
                                   reason_code='execution_contract_missing', executed=False)
        if task and task.get('status') not in LIVE_TASK and row['status'] == 'pending':
            row.update(status='unverified', disposition='unconfirmed', executed=False,
                       reason_code=row.get('reason_code') or 'case_not_registered')
        by_unit.setdefault(unit, []).append(row)
    for target in state.get('target_matrix', []):
        for unit in target['case_ids']:
            rows = by_unit.setdefault(unit, [])
            from mino_nexus.contract.workflow_results import target_matches
            if not any(target_matches(target, r['target'], r.get('inputs_hash', '')) for r in rows):
                rows.append({'unit': unit, 'target_id': '', 'task_id': '', 'target': deepcopy(target),
                             'inputs_hash': target.get('inputs_hash', ''), 'status': 'pending', 'disposition': 'unconfirmed', 'reason_code': 'target_not_admitted'})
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
