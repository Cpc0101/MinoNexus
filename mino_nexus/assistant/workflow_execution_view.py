"""Bounded execute-only projection of one locked workflow and its source receipt."""
from mino_nexus.contract.testing_plan import SHA, target_key
from mino_nexus.contract.quality import digest
from mino_nexus.contract.workflow_results import TARGET_KEYS, target_matches


def _matches(target, filters):
    return all(not value or target.get(key) == value for key, value in filters.items())


def _writeback(rows, position, source):
    if (source.get('kind') != 'sheets' or not source.get('spreadsheet_token') or not position.get('sheet_id')
            or position.get('sheet_id') != source.get('sheet_id') or type(position.get('row')) is not int):
        return None
    # One spreadsheet row represents the case across all required targets.
    if not rows or any(not (r.get('judged') and r.get('executed') and r.get('evidence_bound')
                            and r.get('receipt_id') and r.get('finished_at')) or r.get('resource_isolated')
                       or r.get('business_baseline_pending') or r.get('execution_started') == 'unknown'
                       for r in rows):
        return None
    outcomes = [(r.get('status'), r.get('disposition')) for r in rows]
    allowed = {('passed', 'verified'), ('failed', 'product_mismatch'), ('failed', 'bug')}
    if not set(outcomes) <= allowed:
        return None
    return {'verdict': 'passed' if all(s == 'passed' for s, _ in outcomes) else 'failed',
            'spreadsheet_token': source['spreadsheet_token'], **position,
            'receipt_ids': [r['receipt_id'] for r in rows[:10]], 'receipt_count': len(rows),
            'receipt_set_hash': digest(sorted(r['receipt_id'] for r in rows)),
            'task_ids': sorted({r['task_id'] for r in rows if r.get('task_id')})[:10]}


def _next(state, row, actions, ready_parts, receipts, *, case_serial):
    unit, target = row['case_id'], row['target']
    env = target['environment']
    reuse = ((state.get('reuse_plan') or {}).get('envs') or {}).get(env) or {}
    pending = next((r for r in receipts if r.get('task_id') and r.get('status') in {'pending', 'queued', 'running'}), None)
    if pending:
        return {'action': 'wait_formal', 'task_id': pending['task_id']}
    if any(r.get('resource_isolated') or r.get('business_baseline_pending') or r.get('execution_started') == 'unknown'
           for r in receipts):
        return {'action': 'blocked', 'reason_code': 'reconcile_original_attempt'}
    action = actions.get(unit, '')
    if action not in {'', 'run_formal', 'implement'}:
        return {'action': 'blocked', 'reason_code': action}
    if unit not in (reuse.get('cases') or {}):
        return {'action': 'blocked', 'reason_code': 'script_binding_missing'}
    scope = reuse.get('source') or {}
    if (scope.get('content_sha256') != state['source']['content_hash']
            or scope.get('read_id') not in ('', None, state['source_read_id'])):
        return {'action': 'blocked', 'reason_code': 'workflow_reuse_plan_source_mismatch'}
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


def project(state, summary, *, owner, db, args):
    from mino_nexus.casework.case_sources import resolve_successful_read
    from mino_nexus.contract.workflow_results import receipt_index

    case_order = args.get('case_order', 'locked')
    if case_order not in {'locked', 'source_asc', 'source_desc'}:
        raise ValueError('workflow_case_order_invalid')
    base = {'workflow_id': state['workflow_id'], 'revision': summary['revision'],
            'source_read_id': state.get('source_read_id', ''), 'case_order': case_order}
    def finish(view, source=None):
        if args.get('section') != 'work_package':
            return view
        from mino_nexus.assistant.workflow_work_package import build
        return build(state, view, source=source, db=db, args=args)

    def blocked(reason, **detail):
        return finish({**base, 'next_action': {'action': 'blocked', 'reason_code': reason, **detail}, 'items': []})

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
    sheet_id = args.get('expected_sheet_id', '')
    spreadsheet_token = args.get('expected_spreadsheet_token', '')
    if ((sheet_id or spreadsheet_token) and source_info.get('kind') != 'sheets'
            or sheet_id and source_info.get('sheet_id') != sheet_id
            or spreadsheet_token and source_info.get('spreadsheet_token') != spreadsheet_token):
        return blocked('workflow_writeback_source_mismatch')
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
    units = [u for u in state['expected_units'] if u in candidates and u in selected]
    if case_order != 'locked':
        keys = [(positions.get(u, {}).get('sheet_id', ''), positions.get(u, {}).get('row')) for u in units]
        if (any(type(r) is not int or r < 1 for _, r in keys) or len(set(keys)) != len(keys)
                or len({s for s, _ in keys}) != 1):
            return blocked('source_row_order_unverified')
        units = [u for _, u in sorted(zip(keys, units), reverse=case_order == 'source_desc')]
    if not units:
        return blocked('workflow_target_missing')
    progress = summary['coverage']
    actions = {a['unit']: a['action'] for a in progress.get('next_actions', [])}
    closed = set(units) - set(progress['verification_missing'])
    planned = (progress.get('testing_plan') or {}).get('next_actions') or []
    ready_parts = {p['part_id']: i for i, p in enumerate(planned)}
    active_units = {a['unit'] for a in state.get('attempts', []) if not a.get('outcome')}
    receipts = receipt_index(state)
    # For each case use the latest full execution of each required part, never
    # assemble a verdict from partial executions or an older complete run.
    part_progress = {p['part_id']: p for p in (progress.get('testing_plan') or {}).get('parts', [])}
    planned_rows = {}
    unfinished = set()
    for part in (state.get('testing_plan') or {}).get('parts', []):
        task_id = part_progress.get(part['part_id'], {}).get('run_id')
        actual = {(r['unit'], r['inputs_hash']): r for r in state.get('testing_run_receipts', {}).get(task_id, [])
                  if r.get('target') and target_key(r['target']) == target_key(part['target'])}
        for row in part['rows']:
            unit = row['case_id']
            receipt = actual.get((unit, row['inputs_hash']))
            if receipt and receipt.get('judged') and receipt.get('evidence_bound'):
                planned_rows.setdefault(unit, []).append(receipt)
            else:
                unfinished.add(unit)
    closed -= unfinished
    items, writebacks = [], []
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
        writeback = _writeback(verdict_rows, position, source_info) if unit in closed else None
        if unit in closed:
            if writeback and len(writebacks) < limit and (not writeback_case_id or unit == writeback_case_id):
                writebacks.append({'case_id': unit, **writeback})
            continue
        if len(items) >= limit and (case_order != 'locked' or not ready_parts):
            continue
        current = [r for r in rows if target_matches(target, r.get('target', {}), r.get('inputs_hash', ''))]
        item.update(_next(state, item, actions, ready_parts, current, case_serial=case_order != 'locked'))
        if unit in active_units and item['action'] in {'run_formal', 'run_full_manifest'}:
            item.update(action='blocked', reason_code='workflow_attempt_in_progress')
            item.pop('script_targets', None)
        if item['action'] in {'run_formal', 'run_full_manifest'}:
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
        if case_order == 'locked' and item['action'] == 'run_full_manifest':
            if managed is None or ready_parts[item['part_id']] < ready_parts[managed['part_id']]:
                managed = item
        if len(items) < limit:
            items.append(item)
    if writebacks:
        from mino_nexus.assistant.workflow_sheet_writeback import receipt_identity
        from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
        from mino_nexus.models.workflow_sheet_writeback import WorkflowSheetWriteback
        snapshot = db.get(CaseSourceSnapshot, base['source_read_id'])
        cfg = snapshot.configuration if snapshot else {}
        if cfg.get('result_column') and cfg.get('result_header'):
            for candidate in writebacks:
                candidate['result_binding'] = {k: cfg[k] for k in ('result_column', 'result_header')}
        identities = {receipt_identity(owner, base['workflow_id'], c['case_id'], base['source_read_id'], c['receipt_set_hash']): c
                      for c in writebacks}
        for stored in db.query(WorkflowSheetWriteback).filter(WorkflowSheetWriteback.id.in_(identities)).all():
            identities[stored.id]['writeback'] = {'writeback_id': stored.id, 'status': stored.status,
                                                  'reason_code': stored.reason_code}
    first = items[0] if items else {'action': 'report'}
    if managed is not None and first['action'] != 'wait_formal':
        first = managed
    return finish({**base, 'source': source_info, 'selected': len(units), 'pending': len(units) - len(closed),
                   'items': items, 'next_action': first, 'writeback_candidates': writebacks}, source)
