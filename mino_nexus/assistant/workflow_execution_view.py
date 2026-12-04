"""Bounded execution and recovery projection of one locked workflow."""
from copy import deepcopy

from mino_nexus.contract.testing_plan import SHA, target_key
from mino_nexus.contract.quality import digest
from mino_nexus.contract.workflow_results import TARGET_KEYS, target_matches


def _matches(target, filters):
    return all(not value or target.get(key) == value for key, value in filters.items())


def _recovery(state, step, args):
    reason = step.get('reason_code')
    scripts = reason == 'script_binding_missing' or (
        reason == 'workflow_environment_reuse_scope_mismatch' and step.get('missing_script_bindings'))
    sources = reason in {'workflow_source_unverified', 'workflow_scope_source_mismatch',
                         'workflow_source_identity_mismatch', 'workflow_writeback_source_mismatch',
                         'workflow_reuse_plan_source_mismatch'}
    if step.get('action') != 'blocked' or not (scripts or sources):
        return None
    locked = {'workflow_id': state['workflow_id'], 'project_id': state.get('project_id', ''),
              'requirement_id': state.get('requirement_id', ''), 'source_read_id': state.get('source_read_id', ''),
              'source': deepcopy(state.get('source') or {}),
              'expected_units_count': len(state.get('expected_units', [])),
              'expected_units_hash': digest(state.get('expected_units', [])),
              'selection_hash': digest(state.get('selection')),
              'target_matrix_hash': digest(state.get('target_matrix', [])),
              'plan_hash': (state.get('testing_plan') or {}).get('plan_hash', '')}
    recovery = {'reason_code': reason, 'automatic': False, 'locked_scope': locked,
                'preserve': ['task_id', 'workflow_id', 'source_read_id', 'expected_units', 'selection',
                             'target_matrix', 'case_order', 'inputs', 'script_revision',
                             'attempts', 'task_contexts', 'receipts', 'unresolved_writes'],
                'preconditions': ['reconcile_in_flight_calls_and_original_attempts_before_writes',
                                  'do_not_replay_unknown_writes_or_release_isolated_resources'],
                'retry_policy': {'max_no_progress_reads': 2, 'max_conflict_retries': 2, 'reuse_write_identity': True,
                                 'on_conflict': 'read_current_revision_and_revalidate_same_scope',
                                 'on_unknown_write': 'query_original_request_before_retry',
                                 'on_exhausted': 'report_concrete_gap_preserving_pending_work'},
                'resume': {'tool': 'agent_workflow_get', 'arguments': {
                    'workflow_id': state['workflow_id'], 'section': 'execution',
                    **{k: args[k] for k in ('case_order', 'environment', 'app_id', 'surface',
                                          'expected_sheet_id', 'expected_spreadsheet_token',
                                          'rerun_case_ids', 'rerun_request_id') if args.get(k)}}}}
    if scripts:
        recovery.update(
            script_existence='unknown_not_inspected',
            required_action={'action': 'inspect_existing_repo', 'case_id': step.get('case_id', ''),
                             'environment': (step.get('target') or {}).get('environment', ''),
                             'inspect': ['existing_script_paths', 'manual_case_mapping', 'fixed_script_revision'],
                             'scope': 'same_locked_manual_cases_not_new_requirement_design'},
            branches={
                'exists': {'action': 'repair_script_binding', 'tool': 'agent_workflow_init',
                           'workflow_id': state['workflow_id'],
                           'instruction': 'Supplement reuse_plan on this workflow with verified existing paths and fixed SHA; '
                                          'reuse the original source_read_id, scope, selection and target matrix. '
                                          'Do not replace locked bindings or revisions.'},
                'missing': {'action': 'author_existing_manual_cases',
                            'scope': 'same_locked_source_and_case_ids',
                            'mode_change': {'when': 'original_agent_task.intent == execute_only or an implemented-case '
                                                   'repair lacks same-scope authoring_recovery permission',
                                            'tool': 'agent_task_reconfigure',
                                            'required_arguments': ['task_id', 'event_id', 'expected_revision',
                                                                   'intent', 'activity_plan', 'summary'],
                                            'arguments': {'intent': 'full'},
                                            'activity_plan': 'Preserve existing activities and add authoring before verification.',
                                            'task_id_from': 'original linked agent task, not a new task',
                                            'expected_revision_from': 'agent_task_get, not workflow revision',
                                            'event_id_from': 'stable recovery event identity',
                                            'instruction': 'Discover schema and require an audited successful reconfiguration '
                                                           'before authoring; unavailable API is a concrete gap, not '
                                                           'permission to recreate the task or bypass execute_only.'},
                            'repair_start': {
                                'when': 'Actual inspection proves missing/repair-needed files despite implemented coverage '
                                        'or a previously complete authoring stage.',
                                'tool': 'agent_workflow_start',
                                'required_arguments': ['workflow_id', 'attempt_id', 'unit', 'stage', 'action',
                                                       'repair_script', 'evidence'],
                                'arguments': {'workflow_id': state['workflow_id'], 'stage': 'authoring', 'repair_script': True},
                                'unit_from': 'the inspected missing case in this same locked scope',
                                'evidence_from': 'nonempty actual repository/file inspection references, not inferred absence',
                                'permission': 'Original task full+authoring authorization must bind this scope workflow '
                                              'and source_read_id in authoring_recovery; it does not unlock analysis.',
                                'instruction': 'Start only the authoring repair attempt, preserving original source/case IDs '
                                               'and all in-flight/unknown-write/budget gates; do not fabricate requirement impact.'},
                            'after_authoring': 'Record implementation and verified reuse binding through existing workflow APIs; '
                                               'if a sealed revision must change, use agent_workflow_execution '
                                               'action=revise_script with its current control revision, never overwrite it.'},
                'unknown': {'action': 'report_repository_inspection_gap', 'authoring_allowed': False}})
    else:
        recovery.pop('resume')
        recovery.update(
            scope_binding='unverified_candidate_not_current_task_scope',
            required_action={'action': 'classify_source_mismatch',
                             'first': 'compare_original_user_request_to_candidate_workflow',
                             'candidate_workflow_id': state['workflow_id'],
                             'classification': 'unknown_requires_request_and_source_evidence',
                             'not_identity_proof': ['same_project', 'same_title', 'recent_workflow_list_entry'],
                             'compare': ['project_id', 'requirement_id', 'kind', 'source_id', 'generation',
                                         'reference', 'spreadsheet_token', 'sheet_id', 'range',
                                         'content_hash', 'source_read_id', 'expected_units'],
                             'requested_source_constraints': {k: args[k] for k in
                                 ('expected_sheet_id', 'expected_spreadsheet_token') if args.get(k)}},
            branches={
                'mislinked_workflow': {
                    'when': 'Candidate was linked without verified original task/source identity; '
                            'the original request source differs. No original workflow ID is not a resume request.',
                    'action': 'correct_task_workflow_link',
                    'old_link': [
                        {'tool': 'agent_task_link', 'required_arguments': ['task_id', 'kind', 'reference', 'relation',
                                                                        'event_id', 'expected_revision'],
                         'arguments': {'kind': 'workflow', 'reference': state['workflow_id'], 'relation': 'reference'}},
                        {'tool': 'agent_task_unlink', 'required_arguments': ['task_id', 'event_id', 'kind', 'reference',
                                                                          'expected_revision'],
                         'arguments': {'kind': 'workflow', 'reference': state['workflow_id']}}],
                    'old_link_choice': 'Keep as reference or remove the link with a stable audit event; never delete old data. '
                                       'Read agent_task_get for current expected_revision before each audited link/unlink.',
                    'bind_verified_match': {'tool': 'agent_task_link', 'arguments': {'kind': 'workflow', 'relation': 'scope'},
                                            'required_arguments': ['task_id', 'kind', 'reference', 'relation',
                                                                   'event_id', 'expected_revision'],
                                            'reference_from': 'workflow whose source and locked full IDs are verified '
                                                              'against the original user request, not project/title'},
                    'resume': 'Read execution/work_package of the verified matching workflow, not this candidate.',
                    'preserve_old_execution': 'Relinking never cancels old runs, settles unknown writes, or releases resources.'},
                'new_qa_task_without_matching_lock': {
                    'when': 'Explicitly confirmed new QA request and no verified matching locked workflow.',
                    'action': 'read_requested_source_and_lock_full_scope',
                    'tools': ['case_source_list', 'case_source_read', 'agent_workflow_init'],
                    'instruction': 'Machine-read the explicitly requested source using its verified source_id/generation; '
                                   'lock the successful source_read_id and complete case-ID list for this new request. '
                                   'Do not inherit this unrelated workflow ID, CSV source, selection, or script revision. '
                                   'If source registration conflicts, report the actual conflict instead of migrating the old source.',
                    'execute_only_scope': 'Unrelated old execute_only locks do not prohibit new-request source reading or '
                                          'authoring. If this new task was mistakenly registered execute_only, audit '
                                          'agent_task_reconfigure to full on that task before authoring.'},
                'same_task_equivalent_sheet_output': {
                    'when': 'Original input remains current and the requested sheets output has identical complete '
                            'case IDs, canonical text and physical order; original execution is settled.',
                    'action': 'preview_then_bind_equivalent_sheet_output',
                    'tools': ['agent_workflow_sheet_output_preview', 'agent_workflow_sheet_output_bind'],
                    'required_arguments': ['workflow_id', 'task_id', 'output_read_id'],
                    'commit_arguments': ['event_id', 'expected_revision', 'proof_hash', 'confirm_equivalent_output'],
                    'instruction': 'Discover schemas; use the current preview proof and revision with a stable event ID. '
                                   'This metadata-only supplementary binding never replaces the original source lock, '
                                   'dispatches a test, writes a result, or clears an unknown write.'},
                'same_task_source_change': {
                    'when': 'Original task/workflow identity is verified but the new source differs in case text or scope.',
                    'action': 'report_locked_source_change_gap',
                    'source_rebind_repairs_workflow_lock': False,
                    'instruction': 'Keep the old source lock and receipts. Source PUT/confirm_rebind changes registry '
                                   'generation, not workflow source_read_id/expected_units; do not repeat it or init '
                                   'to force a migration. Existing impact records change recommendations only, not '
                                   'source migration. Report the unsupported lock transition, without inventing an API.'},
                'same_task_binding_gap': {
                    'when': 'Original task and source identity are verified unchanged; only registry binding is missing.',
                    'action': 'repair_verified_source_binding_if_supported',
                    'binding_api': {'method': 'PUT', 'path': '/project/{project_id}/case-sources/{source_id}',
                                    'required_arguments': ['kind', 'requirement_id', 'configuration', 'expected_generation'],
                                    'confirmation_argument': 'confirm_rebind'},
                    'instruction': 'Use Workbench/existing authenticated API only if it preserves the locked identity '
                                   'and successful read. If repair changes generation/content/read or the lock still '
                                   'mismatches, report a concrete gap rather than repeat source rebind.',
                    'resume': 'Revalidate this same workflow lock once after the audited repair.'},
                'request_filter_error': {
                    'when': 'Original request confirms this workflow source and only writeback filters were mistyped.',
                    'action': 'correct_request_filters_not_source',
                    'instruction': 'Do not discard an explicit user source constraint to make an unrelated workflow fit.'},
                'unknown': {'action': 'report_task_source_identity_gap', 'source_write_allowed': False}},
            instruction='Missing CSV/file binding does not authorize Feishu/sheets migration. First distinguish a '
                        'mislinked workflow from a confirmed same-task source change. Preserve every old lock and '
                        'execution record, but an unrelated old workflow must not define the current task scope.')
    return recovery


def _writeback(rows, position, source):
    from mino_nexus.contract.workflow_results import terminal_decision
    native = bool(source.get('provider')) or source.get('kind') == 'sheets'
    if not native:
        return None
    # One spreadsheet row represents the case across all required targets.
    if not rows or not all(terminal_decision(r) for r in rows):
        return None
    outcomes = [(r.get('status'), r.get('disposition')) for r in rows]
    allowed = {('passed', 'verified'), ('failed', 'product_mismatch'), ('failed', 'bug')}
    if any(pair not in allowed and pair[0] != 'blocked' for pair in outcomes):
        return None
    return {'verdict': 'blocked' if any(s == 'blocked' for s, _ in outcomes) else 'passed' if all(s == 'passed' for s, _ in outcomes) else 'failed',
            'provider': source.get('provider') or 'lark', 'source_ref': source['reference'],
            'source_revision': source.get('revision', ''), **({'spreadsheet_token': source['spreadsheet_token']} if source.get('spreadsheet_token') else {}), **position,
            'receipt_ids': [r['receipt_id'] for r in rows[:10]], 'receipt_count': len(rows),
            'receipt_set_hash': digest(sorted(r['receipt_id'] for r in rows)),
            'task_ids': sorted({r['task_id'] for r in rows if r.get('task_id')})[:10]}


def _next(state, row, actions, ready_parts, receipts, *, case_serial):
    unit, target = row['case_id'], row['target']
    env = target['environment']
    reuse = ((state.get('reuse_plan') or {}).get('envs') or {}).get(env) or {}
    binding = ((state.get('incremental_bindings') or {}).get(env) or {}).get(unit)
    if binding and not state.get('testing_plan'):
        reuse = {'cases': {unit: binding['script_path']}, 'script_revision': binding['script_revision'], 'source': {'content_sha256': binding['source_content_hash'], 'read_id': binding['source_read_id']}}
    pending = next((r for r in receipts if r.get('task_id') and r.get('status') in {'pending', 'queued', 'running'}), None)
    if pending:
        return {'action': 'wait_formal', 'task_id': pending['task_id']}
    if any(r.get('resource_isolated') or r.get('business_baseline_pending') or r.get('execution_started') == 'unknown'
           for r in receipts):
        return {'action': 'blocked', 'reason_code': 'reconcile_original_attempt'}
    action = actions.get(unit, '')
    if action not in {'', 'run_formal', 'implement'}:
        if (state.get('execution_policy') or {}).get('execution_strategy') == 'case_first' and action not in {'wait_dependency', 'reconcile_original_attempt'}:
            return {'action': action, 'case_id': unit, 'preparation_scope': 'current_case'}
        return {'action': 'blocked', 'reason_code': action}
    scope = reuse.get('source') or {}
    if reuse and (scope.get('content_sha256') != state['source']['content_hash']
            or scope.get('read_id') not in ('', None, state['source_read_id'])):
        return {'action': 'blocked', 'reason_code': 'workflow_reuse_plan_source_mismatch'}
    if unit not in (reuse.get('cases') or {}):
        if (state.get('execution_policy') or {}).get('execution_strategy') == 'case_first' and action == 'implement':
            return {'action': 'author_current_case', 'reason_code': 'script_binding_missing'}
        return {'action': 'blocked', 'reason_code': 'script_binding_missing'}
    if unit not in (state.get('verification_plans') or {}):
        return {'action': 'blocked', 'reason_code': 'verification_plan_required'}
    if state.get('testing_plan'):
        parts = [p for p in state['testing_plan']['parts'] if target_key(p['target']) == target_key(target)
                 and any(r['case_id'] == unit for r in p['rows'])]
        if not parts:
            return {'action': 'blocked', 'reason_code': 'script_revision_missing'}
        if case_serial and (len(parts) != 1 or {r['case_id'] for r in parts[0]['rows']} != {unit}):
            return {'action': 'blocked', 'reason_code': 'sealed_plan_not_case_serial'}
        part = next((p for pid in ready_parts for p in parts if p['part_id'] == pid), parts[0])
        if reuse.get('script_revision') and reuse['script_revision'] != part['script_commit']:
            return {'action': 'blocked', 'reason_code': 'workflow_reuse_plan_script_revision_mismatch'}
        if part['part_id'] not in ready_parts:
            return {'action': 'blocked', 'reason_code': 'sealed_plan_part_not_ready', 'part_id': part['part_id']}
        required = {cid for t in state['target_matrix'] if t['environment'] == env for cid in t['case_ids']}
        scripts = set(reuse.get('cases') or {})
        if scripts != required or reuse.get('scope') != 'environment':
            return {'action': 'blocked', 'reason_code': 'workflow_environment_reuse_scope_mismatch',
                    'missing_script_bindings': sorted(required - scripts)[:10], 'part_id': part['part_id']}
        missing_plans = {r['case_id'] for r in part['rows']} - set(state.get('verification_plans') or {})
        if missing_plans:
            return {'action': 'blocked', 'reason_code': 'verification_plan_required',
                    'missing_verification_plans': sorted(missing_plans)[:10], 'part_id': part['part_id']}
        return {'action': 'run_full_manifest', 'part_id': part['part_id'], 'revision': part['script_commit']}
    revisions = {e.get('script_commit', '') for c in (state.get('task_contexts') or {}).values()
                 for e in c.get('executions', []) if e.get('unit') == unit
                 and target_matches(target, e.get('target') or {}, e.get('inputs_hash', ''))}
    if reuse.get('script_revision'):
        revisions = {reuse['script_revision']}
    if len(revisions) != 1 or not SHA.fullmatch(next(iter(revisions))):
        return {'action': 'blocked', 'reason_code': 'script_revision_missing' if not revisions else 'script_revision_unresolved'}
    return {'action': 'run_formal', 'revision': next(iter(revisions)),
            'script_targets': [{'requirement_id': state.get('requirement_id', ''), 'case_ids': [unit]}]}


def validate_rerun_query(args):
    units, request = args.get('rerun_case_ids'), args.get('rerun_request_id', '')
    if units is None and not request:
        return []
    if (not isinstance(units, list) or not 1 <= len(units) <= 1000
            or any(not isinstance(u, str) or not u.strip() or u != u.strip() or len(u) > 128 for u in units)
            or len(set(units)) != len(units)):
        raise ValueError('workflow_rerun_case_ids_invalid')
    if (not isinstance(request, str) or not request or len(request) > 128
            or not all(c.isalnum() or c in '_.:-' for c in request)):
        raise ValueError('workflow_rerun_request_id_required')
    if args.get('section') not in {'execution', 'work_package'} or args.get('cursor') or args.get('report_id'):
        raise ValueError('workflow_rerun_live_execution_only')
    return units


def _rerun(state, item, requested, request, part_progress, receipts, *, owner, db, case_serial, active, unknown):
    unit, target = item['case_id'], item['target']
    if not state.get('testing_plan'):
        from mino_nexus.assistant.workflow_rerun import legacy
        return legacy(state, item, request, receipts, owner=owner, db=db, active=active, unknown=unknown)
    parts = [p for p in state['testing_plan']['parts'] if target_key(p['target']) == target_key(target)
             and any(r['case_id'] == unit for r in p['rows'])]
    if len(parts) != 1:
        return {'action': 'blocked', 'reason_code': 'workflow_rerun_part_ambiguous'}
    part = parts[0]
    if case_serial or not {r['case_id'] for r in part['rows']} <= set(requested):
        from mino_nexus.assistant.workflow_rerun import subset
        return subset(state, item, requested, request, part, owner=owner, db=db, active=active, unknown=unknown, case_serial=case_serial)
    part_units = {r['case_id'] for r in part['rows']}
    contexts = {tid: ctx for tid, ctx in state.get('task_contexts', {}).items()
                if ctx.get('plan_part_id') == part['part_id']}
    client_id = 'workflow-rerun-' + digest({'workflow': state['workflow_id'], 'source': state['source_read_id'],
        'plan_hash': state['testing_plan']['plan_hash'], 'part_id': part['part_id'],
        'target': target, 'revision': part['script_commit'], 'rerun_request_id': request})
    from mino_nexus.models.run_admission import RunAdmission
    admitted = db.query(RunAdmission).filter_by(owner_user_id=owner, request_id=client_id).first()
    context = (contexts.get(admitted.run_id) or {}) if admitted else {}
    safe = (context.get('plan_hash') == state['testing_plan']['plan_hash'] and context.get('full_manifest')
            and context.get('manifest_hash') == part['manifest_hash'])
    if admitted and not safe:
        return {'action': 'blocked', 'reason_code': 'reconcile_original_attempt',
                'task_id': admitted.run_id, 'client_request_id': client_id}
    related = [*receipts, *(r for tid in contexts for r in state.get('testing_run_receipts', {}).get(tid, []))]
    if unknown & part_units or any(r.get('resource_isolated') or r.get('business_baseline_pending')
                                  or r.get('execution_started') == 'unknown' for r in related):
        return {'action': 'blocked', 'reason_code': 'reconcile_original_attempt'}
    pending = next((r for r in related if r.get('task_id') and r.get('status') in {'pending', 'queued', 'running'}), None)
    if pending:
        return {'action': 'wait_formal', 'task_id': pending['task_id'],
                **({'client_request_id': client_id} if admitted and admitted.run_id == pending['task_id'] else {})}
    if active & part_units:
        return {'action': 'blocked', 'reason_code': 'workflow_attempt_in_progress'}
    if not part_units <= set(requested):
        return {'action': 'blocked', 'reason_code': 'workflow_rerun_full_manifest_scope_required',
                'required_action': {'action': 'authorize_complete_manifest', 'part_id': part['part_id'],
                                    'required_case_ids': sorted(part_units)}}
    if admitted:
        original_rows = state.get('testing_run_receipts', {}).get(admitted.run_id, [])
        expected = {(r['case_id'], r['inputs_hash']) for r in part['rows']}
        settled = (len(original_rows) == len(expected)
                   and {(r['unit'], r['inputs_hash']) for r in original_rows} == expected
                   and all(r.get('finished_at') for r in original_rows))
        from mino_nexus.contract.workflow_results import terminal_decision
        reviewed = settled and all(
            terminal_decision(r)
            and r.get('task_id') == admitted.run_id and r.get('script_commit') == part['script_commit']
            and target_matches(target, r.get('target') or {}, r.get('inputs_hash', ''))
            and not r.get('script_repair_stale') for r in original_rows)
        return {'action': 'reviewed_formal' if reviewed else 'review_formal' if settled else 'wait_formal',
                'task_id': admitted.run_id, 'part_id': part['part_id'], 'client_request_id': client_id,
                'reason_code': 'rerun_request_already_admitted'}
    from mino_nexus.contract.testing_rerun import current_rows
    from mino_nexus.contract.workflow_results import terminal_decision
    original = current_rows(state, part)
    if not original['valid'] or not all(terminal_decision(r) for r in original['rows']):
        return {'action': 'blocked', 'reason_code': 'workflow_rerun_part_not_settled'}
    full_contexts = [c for c in contexts.values() if c.get('plan_hash') == state['testing_plan']['plan_hash']]
    from mino_nexus.contract.testing_plan import run_budget_exhausted
    if run_budget_exhausted(state, part, full_contexts, full=True):
        return {'action': 'blocked', 'reason_code': 'testing_plan_retry_budget_exhausted',
                'required_action': {'action': 'adjust_budget', 'part_id': part['part_id'],
                                    'expected_revision': state.get('testing_control', {}).get('revision', 0)}}
    from mino_nexus.contract.testing_plan import preparation_blocked, run_recipe
    if preparation_blocked(state, part) or any(d['unit'] in part_units and d['status'] in {'waiting', 'failed', 'unknown'}
                                             for d in state.get('dependencies', [])):
        return {'action': 'blocked', 'reason_code': 'testing_plan_part_not_ready'}
    step = _next(state, item, {unit: 'run_formal'}, {part['part_id']: 0}, related, case_serial=case_serial)
    if step['action'] == 'run_full_manifest':
        step.update(client_request_id=client_id, rerun_request_id=request,
                    run={**run_recipe(state, part), 'platform': target['platform'], 'client_request_id': client_id})
    return step


def formal_writebacks(state, source, output=None, case_id=''):
    """Aggregate the current admitted formal lineage across every required target."""
    from mino_nexus.contract.agent_workflow import coverage
    from mino_nexus.contract.workflow_results import receipt_index
    progress = coverage(state)
    output = output or source
    by_unit = receipt_index(state)
    if state.get('testing_plan'):
        by_unit = {}
        parts = {p['part_id']: p for p in (progress.get('testing_plan') or {}).get('parts', [])}
        for part in state['testing_plan']['parts']:
            actual = {(r['unit'], r['inputs_hash']): r for r in parts.get(part['part_id'], {}).get('receipts', [])
                      if r.get('target') and target_key(r['target']) == target_key(part['target'])}
            for row in part['rows']:
                receipt = actual.get((row['case_id'], row['inputs_hash']))
                by_unit.setdefault(row['case_id'], []).append(receipt or {})
    result = []
    for unit in state['expected_units']:
        if case_id and unit != case_id:
            continue
        candidate = _writeback(by_unit.get(unit, []), output['source_positions'].get(unit, {}), output['source'])
        if candidate:
            result.append({'case_id': unit, **candidate})
    return result


def project(state, summary, *, owner, db, args):
    from mino_nexus.casework.case_sources import resolve_successful_read
    from mino_nexus.contract.workflow_results import receipt_index

    rerun_units = validate_rerun_query(args)
    case_order = args.get('case_order', 'locked')
    if case_order not in {'locked', 'source_asc', 'source_desc'}:
        raise ValueError('workflow_case_order_invalid')
    base = {'workflow_id': state['workflow_id'], 'revision': summary['revision'],
            'source_read_id': state.get('source_read_id', ''), 'case_order': case_order}
    if rerun_units:
        base.update(rerun_case_ids=list(rerun_units), rerun_request_id=args['rerun_request_id'])
    def finish(view, source=None):
        from mino_nexus.contract.workflow_paging import scope_manifest
        view['scope_manifest'] = scope_manifest(state)
        view['business_progress'] = deepcopy(summary['coverage'].get('business_progress', {}))
        if rerun_units:
            from mino_nexus.contract.workflow_results import current_formal_index
            retained = [r for unit, rows in current_formal_index(state).items() if unit not in set(rerun_units) for r in rows
                        if r.get('status') == 'passed' and r.get('judged') and r.get('receipt_id')]
            view['rerun_scope'] = {'case_ids': list(rerun_units), 'request_id': args['rerun_request_id'],
                                   'expected_source_count': len(state['expected_units']),
                                   'retained_pass_receipts': len(retained), 'retained_receipts_hash': digest(sorted(r['receipt_id'] for r in retained)),
                                   'source_and_matrix_unchanged': True}
        active = [a for a in state.get('attempts', []) if not a.get('outcome')]
        unknown = summary.get('unresolved_writes') or []
        task_ids = sorted(state.get('task_contexts', {}))
        view['execution_state'] = {
            'active_attempt_count': len(active), 'unresolved_write_count': len(unknown),
            'admitted_task_count': len(task_ids), 'admitted_task_ids': task_ids[:8],
            'active_attempts': [{k: a[k] for k in ('attempt_id', 'unit', 'stage', 'task_id') if k in a}
                                for a in active[:8]],
            'unresolved_writes': [{k: a[k] for k in ('attempt_id', 'unit', 'task_id') if k in a}
                                  for a in unknown[:8]],
            'complete': len(active) <= 8 and len(unknown) <= 8 and len(task_ids) <= 8,
            'instruction': 'Read original task calls and workflow attempts/receipts before recovery writes; '
                           'this preview never settles or discards an execution.'}
        guides = {}
        for step in view.get('items', []):
            recovery = _recovery(state, step, args)
            if recovery:
                reason = recovery['reason_code']
                guides.setdefault(reason, recovery)
                step.update(recovery={'reason_code': reason, 'automatic': False,
                                      'guide_ref': 'recovery_guides.' + reason},
                            required_action=recovery['required_action'])
        if guides:
            view['recovery_guides'] = guides
        step = view['next_action']
        recovery = _recovery(state, step, args)
        if recovery:
            step.update(recovery=recovery, required_action=recovery['required_action'])
            view.update(recovery=deepcopy(recovery), required_action=deepcopy(step['required_action']))
        elif step.get('required_action'):
            view['required_action'] = deepcopy(step['required_action'])
        if args.get('section') != 'work_package':
            return view
        from mino_nexus.assistant.workflow_work_package import build
        return build(state, view, source=source, db=db, args=args, workflow_summary=summary)

    def blocked(reason, **detail):
        return finish({**base, **({'selected': len(rerun_units), 'pending': len(rerun_units)} if rerun_units else {}),
                       'next_action': {'action': 'blocked', 'reason_code': reason, **detail}, 'items': []})

    control = (state.get('testing_control') or {}).get('status', 'running')
    if control != 'running':
        return blocked('testing_plan_not_running', control_status=control)
    try:
        source = resolve_successful_read(base['source_read_id'], owner, db=db)
    except ValueError as exc:
        return blocked('workflow_source_unverified', source_error=str(exc))
    if sorted(source['expected_units']) != sorted(state.get('expected_units', [])):
        return blocked('workflow_scope_source_mismatch')
    source_info = source['source']
    if source_info != state.get('source'):
        return blocked('workflow_source_identity_mismatch')
    from mino_nexus.assistant.workflow_sheet_binding import resolve_output
    try:
        output = resolve_output(db, owner, state, source)
    except ValueError as exc:
        output = source
        base['output_gap'] = {'reason_code': 'native_output_rebinding_required', 'detail': str(exc)}
    output_info = output['source']
    base.update(output_source_read_id=output['read_id'], output_source=deepcopy(output_info))
    sheet_id = args.get('expected_sheet_id', '')
    spreadsheet_token = args.get('expected_spreadsheet_token', '')
    if ((sheet_id or spreadsheet_token) and output_info.get('kind') != 'sheets'
            or sheet_id and output_info.get('sheet_id') != sheet_id
            or spreadsheet_token and output_info.get('spreadsheet_token') != spreadsheet_token):
        return blocked('workflow_writeback_source_mismatch',
                       locked_source=deepcopy(source_info),
                       requested_output={'sheet_id': sheet_id, 'spreadsheet_token': spreadsheet_token},
                       writeback_supported=False,
                       instruction='Native result delivery requires a locked source or an audited equivalent output; '
                                   'a CSV/file lock is not an output binding. A formal run cannot fix this. '
                                   'Do not try a write to discover compatibility, recreate this workflow, '
                                   'or mutate the source registry to replace its immutable lock.')
    positions = source['source_positions']
    candidates = {}
    filters = {k: args.get(k, '') for k in ('environment', 'app_id', 'surface')}
    for target in state.get('target_matrix', []):
        if _matches(target, filters):
            for unit in target['case_ids']:
                candidates.setdefault(unit, []).append(target)
    if not candidates:
        return blocked('workflow_target_missing')
    distinct = {tuple(t.get(k, '') for k in TARGET_KEYS) for targets in candidates.values() for t in targets}
    if len(distinct) != 1 or any(len(ts) != 1 for ts in candidates.values()):
        return blocked('workflow_target_ambiguous')
    selected = set((state.get('selection') or {}).get('case_ids', state['expected_units']))
    units = [u for u in (state.get('source_order') or state['expected_units']) if u in candidates and u in selected]
    if case_order != 'locked':
        keys = [(positions.get(u, {}).get('sheet_id', ''), positions.get(u, {}).get('row')) for u in units]
        if (any(type(r) is not int or r < 1 for _, r in keys) or len(set(keys)) != len(keys)
                or len({s for s, _ in keys}) != 1):
            return blocked('source_row_order_unverified')
        units = [u for _, u in sorted(zip(keys, units), reverse=case_order == 'source_desc')]
    if not units:
        return blocked('workflow_target_missing')
    if rerun_units:
        if not set(rerun_units) <= set(units):
            raise ValueError('workflow_rerun_scope_mismatch')
        if rerun_units != [u for u in units if u in set(rerun_units)]:
            raise ValueError('workflow_rerun_case_order_mismatch')
        units = rerun_units
    progress = summary['coverage']
    from mino_nexus.contract.agent_workflow import _business_attention as case_attention
    attention = case_attention({**state, 'source_order': units, 'attempts': [a for a in state.get('attempts', []) if a['unit'] in units]},
                               {**progress, 'next_actions': [a for a in progress.get('next_actions', []) if a['unit'] in units]})
    preferred_unit = attention.get('current_case_id')
    actions = {a['unit']: a['action'] for a in progress.get('next_actions', [])}
    closed = set(units) - set(progress['verification_missing'])
    planned = (progress.get('testing_plan') or {}).get('next_actions') or []
    ready_parts = {p['part_id']: i for i, p in enumerate(planned)}
    active_units = {a['unit'] for a in state.get('attempts', []) if not a.get('outcome')}
    unknown_units = {a['unit'] for a in summary.get('unresolved_writes', [])}
    closed -= active_units | unknown_units
    receipts = receipt_index(state)
    # Only an admitted incremental lineage may overlay a frozen full execution.
    part_progress = {p['part_id']: p for p in (progress.get('testing_plan') or {}).get('parts', [])}
    planned_rows = {}
    unfinished = set()
    for part in (state.get('testing_plan') or {}).get('parts', []):
        actual = {(r['unit'], r['inputs_hash']): r for r in part_progress.get(part['part_id'], {}).get('receipts', [])
                  if r.get('target') and target_key(r['target']) == target_key(part['target'])}
        for row in part['rows']:
            unit = row['case_id']
            receipt = actual.get((unit, row['inputs_hash']))
            planned_rows.setdefault(unit, []).append(receipt or {})
            if not receipt or not receipt.get('judged') or not receipt.get('evidence_bound'):
                unfinished.add(unit)
    closed -= unfinished
    items, writebacks, emitted_parts = [], [], set()
    pending_rerun_units = set()
    managed = None
    writeback_case_id = args.get('writeback_case_id', '')
    limit = min(args.get('limit', 20), 20)
    for unit in units:
        target = candidates[unit][0]
        position = positions.get(unit, {})
        item = {'case_id': unit, 'source_position': position,
                'target': {k: target[k] for k in TARGET_KEYS}}
        rows = receipts.get(unit, [])
        verdict_rows = planned_rows.get(unit, []) if state.get('testing_plan') else rows
        writeback = _writeback(verdict_rows, output['source_positions'].get(unit, {}), output_info) if unit not in active_units | unknown_units else None
        if (writeback and not rerun_units and unit not in closed and len(writebacks) < limit
                and (not writeback_case_id or unit == writeback_case_id)):
            writebacks.append({'case_id': unit, **writeback})
        if unit in closed and not rerun_units:
            if writeback and len(writebacks) < limit and (not writeback_case_id or unit == writeback_case_id):
                writebacks.append({'case_id': unit, **writeback})
            continue
        if not rerun_units and len(items) >= limit and (case_order != 'locked' or not ready_parts) and unit != preferred_unit:
            continue
        current = [r for r in rows if target_matches(target, r.get('target', {}), r.get('inputs_hash', ''))]
        if rerun_units:
            item.update(_rerun(state, item, rerun_units, args['rerun_request_id'], part_progress, current,
                               owner=owner, db=db, case_serial=case_order != 'locked',
                               active=active_units, unknown=unknown_units))
            if item['action'] == 'reviewed_formal':
                current_verdicts = [r for r in verdict_rows if r.get('task_id') == item['task_id']]
                if current_verdicts and writeback:
                    item.update(action='report', rerun_reviewed=True)
                    item.pop('reason_code', None)
                    writebacks.append({'case_id': unit, **writeback})
                elif current_verdicts and output_info.get('kind') != 'sheets' and not output_info.get('provider'):
                    item.update(action='report', rerun_reviewed=True)
                    item.pop('reason_code', None)
                else:
                    item.update(action='blocked', reason_code='rerun_review_requires_current_workflow_review')
                if item['action'] == 'blocked':
                    item['required_action'] = {
                        'action': 'query_current_review', 'tool': 'agent_workflow_get',
                        'arguments': {k: v for k, v in {**args, 'workflow_id': state['workflow_id'],
                                                      'section': 'execution'}.items()
                                      if k not in {'rerun_case_ids', 'rerun_request_id'}},
                        'instruction': 'Review the current locked workflow without the completed rerun query; '
                                       'never dispatch again with this admitted request identity.'}
            if item['action'] != 'report':
                pending_rerun_units.add(unit)
            emission = item.get('client_request_id') or item.get('part_id')
            if emission and emission in emitted_parts and item['action'] in {'run_formal', 'run_full_manifest', 'wait_formal'}:
                continue
            if emission:
                emitted_parts.add(emission)
        else:
            item.update(_next(state, item, actions, ready_parts, current, case_serial=case_order != 'locked'))
        gaps = [g for g in state.get('business_gaps', {}).values() if unit in g['affected_units'] and g['status'] != 'resolved']
        if gaps:
            item.update(action='verify_business_answer' if any(g['status'] in {'answered', 'acknowledged'} for g in gaps) else 'waiting_business_answer',
                        question_id=gaps[0]['question_id'], agent_task_id=gaps[0]['agent_task_id'])
            item.pop('script_targets', None)
        if unit in unknown_units:
            item.update(action='blocked', reason_code='reconcile_original_attempt')
            item.pop('script_targets', None)
        if unit in active_units and item['action'] != 'wait_formal' and item.get('reason_code') != 'reconcile_original_attempt':
            item.update(action='blocked', reason_code='workflow_attempt_in_progress')
            item.pop('script_targets', None)
        if item['action'] in {'run_formal', 'run_full_manifest'} and not rerun_units:
            if item['action'] == 'run_full_manifest':
                prior = sorted(tid for tid, ctx in state.get('task_contexts', {}).items()
                               if ctx.get('plan_part_id') == item['part_id']
                               and ctx.get('plan_hash') == state['testing_plan']['plan_hash']
                               and ctx.get('full_manifest'))
            else:
                prior = sorted({r['task_id'] for r in current if r.get('task_id')})
            item['client_request_id'] = 'workflow-' + digest({
                'workflow': state['workflow_id'], 'source': base['source_read_id'], 'target': item['target'],
                'unit': unit if item['action'] == 'run_formal' else item['part_id'],
                'revision': item['revision'], 'previous_tasks': prior})
        if case_order == 'locked' and item['action'] == 'run_full_manifest' and not rerun_units:
            if managed is None or ready_parts[item['part_id']] < ready_parts[managed['part_id']]:
                managed = item
        if rerun_units or len(items) < limit:
            items.append(item)
        elif unit == preferred_unit:
            items[-1] = item
    if writebacks:
        for candidate in writebacks:
            writes = state.get('native_writes', {})
            matching = [r for r in writes.values() if r['case_id'] == candidate['case_id'] and r['receipt_set_hash'] == candidate['receipt_set_hash']]
            if matching:
                candidate['writeback'] = {'status': 'confirmed' if matching[-1]['status'] == 'verified' else matching[-1]['status'], 'writeback_id': matching[-1]['request_id'], 'native': True}
        from mino_nexus.assistant.workflow_sheet_writeback import receipt_identity
        from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
        from mino_nexus.models.workflow_sheet_writeback import WorkflowSheetWriteback
        snapshot = db.get(CaseSourceSnapshot, base['output_source_read_id'])
        cfg = snapshot.configuration if snapshot else {}
        if cfg.get('result_column') and cfg.get('result_header'):
            for candidate in writebacks:
                candidate['result_binding'] = {k: cfg[k] for k in ('result_column', 'result_header')}
        identities = {receipt_identity(owner, base['workflow_id'], c['case_id'], base['output_source_read_id'], c['receipt_set_hash']): c
                      for c in writebacks}
        from mino_nexus.contract.native_reconciliation import reconciled, legacy_context
        for stored in db.query(WorkflowSheetWriteback).filter(WorkflowSheetWriteback.id.in_(identities)).all():
            if reconciled(state, stored.id) or (identities[stored.id].get('writeback') or {}).get('native'):
                continue
            identities[stored.id]['writeback'] = {'writeback_id': stored.id, 'status': stored.status,
                                                  'reason_code': stored.reason_code}
        if rerun_units:
            # Slot guards also cover an older unknown write, not just this receipt set.
            prior = db.query(WorkflowSheetWriteback).filter(
                WorkflowSheetWriteback.owner_user_id == owner,
                WorkflowSheetWriteback.workflow_id == base['workflow_id'],
                WorkflowSheetWriteback.case_id.in_([c['case_id'] for c in writebacks]),
                WorkflowSheetWriteback.status.in_(['writing', 'unknown'])).order_by(
                    WorkflowSheetWriteback.updated_at, WorkflowSheetWriteback.id).all()
            for candidate in writebacks:
                unresolved = next((r for r in prior if r.case_id == candidate['case_id'] and not reconciled(state, r.id)
                    and all(r.binding.get(k) == candidate.get(k)
                            for k in ('spreadsheet_token', 'sheet_id', 'row'))), None)
                if unresolved:
                    read_id = unresolved.binding.get('source_read_id')
                    original_snapshot = db.get(CaseSourceSnapshot, read_id) if read_id else None
                    original = legacy_context(unresolved.id, unresolved.binding, original_snapshot.configuration) if original_snapshot else {}
                    candidate['unresolved_writeback'] = {'writeback_id': unresolved.id, 'status': unresolved.status,
                                                         'reason_code': unresolved.reason_code, 'original': original}
    pending = len(units) - len(closed)
    if rerun_units:
        pending_rerun_units.update(c['case_id'] for c in writebacks if c.get('unresolved_writeback')
                                  or (c.get('writeback') or {}).get('status') != 'confirmed')
        pending = len(pending_rerun_units)
        # Keep the bounded preview actionable as earlier rows/parts finish.
        items.sort(key=lambda i: (i['action'] == 'report', i['action'] in {'blocked', 'waiting_business_answer'}))
        writebacks.sort(key=lambda c: not (c.get('unresolved_writeback')
                        or (c.get('writeback') or {}).get('status') != 'confirmed'))
        items, writebacks = items[:limit], writebacks[:limit]
    first = items[0] if items else {'action': 'report'}
    if rerun_units:
        if first['action'] == 'report':
            pending_write = next((c for c in writebacks if c.get('unresolved_writeback')
                                  or (c.get('writeback') or {}).get('status') != 'confirmed'), None)
            if pending_write:
                stored = pending_write.get('unresolved_writeback') or pending_write.get('writeback')
                first = {**first, 'case_id': pending_write['case_id'],
                         'source_position': positions.get(pending_write['case_id'], {}),
                         'action': 'reconcile_writeback' if stored else 'writeback',
                         'required_action': {
                             'action': 'reconcile_writeback' if stored else 'writeback',
                             'tool': 'integration_entries',
                             'arguments': {'project_id': state['project_id']},
                             'receipt_context': {'workflow_id': state['workflow_id'], 'case_id': pending_write['case_id'],
                                                 'provider': pending_write['provider'], 'source_ref': pending_write['source_ref'],
                                                 'receipt_set_hash': pending_write['receipt_set_hash'], 'verdict': pending_write['verdict'],
                                                 **({**stored.get('original', {}), 'reconciles_request_id': stored['writeback_id']} if stored else {})},
                             'instruction': 'Use the native skill to reconcile the original write read-only, then submit source_write_receipt with reconciles_request_id; never replay an unknown write.'
                                 if stored else 'Write with the official native skill after verifying the original row/object identity, then submit matching hashes and original write/readback references to source_write_receipt.'}}
    if rerun_units and first['action'] == 'report' and pending == 0:
        first['rerun_completed'] = True
    if managed is not None and first['action'] != 'wait_formal' and first.get('reason_code') not in {
            'reconcile_original_attempt', 'workflow_attempt_in_progress'}:
        first = managed
    answer_step = attention.get('next_action') or {}
    if answer_step.get('action') == 'verify_business_answer':
        item = next((i for i in items if i['case_id'] == attention.get('current_case_id')), None)
        if item:
            item.update(answer_step)
            item.pop('script_targets', None)
            first = item
    elif attention.get('all_waiting') and not rerun_units and first.get('action') != 'wait_formal':
        first = {'action': 'waiting_business_answer', 'affected_units': attention.get('blocked_case_ids', []), 'tool': 'agent_task_inbox'}
    if not rerun_units and (state.get('execution_policy') or {}).get('execution_strategy') == 'case_first' and first.get('action') not in {'wait_formal', 'reconcile_writeback', 'writeback'}:
        preferred = next((item for item in items if item['case_id'] == attention.get('current_case_id')), None)
        if preferred is not None and preferred.get('reason_code') != 'reconcile_original_attempt':
            first = preferred
    return finish({**base, 'source': source_info, 'selected': len(units), 'pending': pending,
                   'items': items, 'next_action': first, 'writeback_candidates': writebacks}, source)
