"""Bounded workflow projections with revision/hash-stable section cursors."""
from copy import deepcopy
import base64
import binascii
import json
from mino_nexus.core.protocol import execution_digest

PAGE_BYTES = 120000


def scope_manifest(view):
    expected = view.get('expected_units', [])
    selected = (view.get('selection') or {}).get('case_ids', expected)
    targets = view.get('target_matrix', [])
    covered = {u for t in targets for u in t['case_ids']}
    from mino_nexus.contract.testing_plan import required_units
    required = required_units(view) if view.get('testing_plan') else set(selected)
    return {'authority': 'full_locked_state_not_preview',
            'expected': {'count': len(expected), 'hash': execution_digest(expected), 'section': 'expected_units'},
            'selected': {'count': len(selected), 'hash': execution_digest(selected)},
            'targets': [{**{k: t.get(k, '') for k in ('app_id', 'platform', 'environment', 'surface', 'build', 'inputs_hash')},
                         'case_count': len(t['case_ids']), 'case_ids_hash': execution_digest(t['case_ids'])} for t in targets[:8]],
            'target_count': len(targets), 'matrix_hash': execution_digest(targets),
            'target_preview_complete': len(targets) <= 8,
            'missing_target_count': len(required - covered), 'target_section': 'target_matrix',
            'preview_is_not_admission_input': True}


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode())


def sections(view):
    values = {k: view.get(k, []) for k in ('units', 'attempts', 'contexts', 'help_requests', 'reports',
        'dependencies', 'calibrations', 'target_matrix', 'findings', 'decisions', 'expected_units', 'draft_actions', 'unresolved_writes', 'wakes', 'testing_diagnoses', 'testing_impacts', 'testing_plan_history')}
    values.update(atoms=(view.get('coverage', {}).get('obligations') or {}).get('items', []),
        remaining=view.get('coverage', {}).get('next_actions', []),
        receipts=[{'unit': unit, **r} for unit, rows in view.get('execution_receipts', {}).items() for r in rows],
        plans=[{'unit': unit, 'plan': plan} for unit, plan in view.get('verification_plans', {}).items()],
        recovery_actions=(view.get('recovery') or {}).get('next_actions', []),
        diagnosis_candidates=(view.get('recovery') or {}).get('diagnosis_candidates', []),
        testing_parts=(view.get('testing_plan') or {}).get('parts', []),
        testing_scopes=(view.get('testing_plan') or {}).get('scopes', []),
        testing_preparations=[{'key': k, **v} for k, v in (view.get('testing_preparations') or {}).items()],
        task_contexts=[{'task_id': k, **v} for k, v in view.get('task_contexts', {}).items()])
    return values


def _preview(value, limit=20):
    if isinstance(value, list):
        return [_preview(v, limit) for v in value[:limit]]
    if isinstance(value, dict):
        return {k: _preview(v, limit) for k, v in list(value.items())[:100]}
    return value


def compact(view, *, preview_limit=20, maximum=PAGE_BYTES):
    result = _preview(deepcopy(view), preview_limit)
    # Reports are separate immutable SQL rows; their metadata is the only inline projection.
    result['reports'] = [{k: v for k, v in r.items() if k != 'snapshot'} for r in view.get('reports', [])[-preview_limit:]]
    values = sections(view)
    result['pages'] = {k: {'total': len(v), 'preview_limit': preview_limit, 'complete': len(v) <= preview_limit}
                       for k, v in values.items()}
    result['response_complete'] = all(p['complete'] for p in result['pages'].values()) and _preview(view, preview_limit) == view
    for key, value in values.items():
        if _preview(value, preview_limit) != value:
            result['pages'][key]['complete'] = False
    if _size(result) > maximum:
        result = _preview(result, 3)
        result['pages'] = {k: {'total': len(v), 'preview_limit': 3, 'complete': _preview(v, 3) == v} for k, v in values.items()}
        result['response_complete'] = False
    if _size(result) > maximum:
        # Keep machine aggregate booleans/counters and identity, never claim the details were delivered.
        coverage = view.get('coverage', {})
        result = {k: deepcopy(view[k]) for k in ('workflow_id', 'scope', 'revision', 'updated_at', 'delivery_status', 'source_status', 'continuation',
            'budget_control', 'attempts_used', 'total_remaining', 'reference_total_remaining') if k in view}
        result.update({k: [] for k in ('units', 'attempts', 'help_requests', 'contexts', 'reports', 'expected_units', 'dependencies', 'draft_actions', 'findings', 'unresolved_writes', 'decisions')})
        if 'calibration_metrics' in view:
            result['calibration_metrics'] = deepcopy(view['calibration_metrics'])
        result.update(closeout='', task_contexts={}, execution_receipts={}, coverage={**{k: v for k, v in coverage.items() if isinstance(v, (bool, int))}, 'missing': [], 'verification_missing': [], 'blocked_units': []},
                      pages={k: {'total': len(v), 'preview_limit': 0, 'complete': False} for k, v in values.items()},
                      response_complete=False, detail_required=True)
    result['scope_manifest'] = scope_manifest(view)
    if 'business_progress' in view.get('coverage', {}):
        result.setdefault('coverage', {})['business_progress'] = deepcopy(view['coverage']['business_progress'])
    return result


def page(view, *, section, identity, cursor='', limit=20):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('workflow_page_limit_invalid')
    token_id = execution_digest(identity)
    offset = 0
    if cursor:
        if not isinstance(cursor, str) or len(cursor) > 2048:
            raise ValueError('workflow_cursor_invalid')
        try:
            record = json.loads(base64.urlsafe_b64decode(cursor.encode()))
            if set(record) != {'identity', 'section', 'offset'} or record['identity'] != token_id or record['section'] != section:
                raise ValueError('workflow_cursor_stale')
            offset = record['offset']
            if type(offset) is not int or offset < 0:
                raise ValueError('workflow_cursor_invalid')
        except (TypeError, KeyError, json.JSONDecodeError, UnicodeError, ValueError, binascii.Error) as exc:
            raise ValueError('workflow_cursor_stale_or_invalid') from exc
    if section == 'export':
        raw = json.dumps(view, ensure_ascii=False, sort_keys=True, allow_nan=False)
        chunks = [raw[i:i+24000] for i in range(0, len(raw), 24000)]
        values = chunks
        limit = 1
    else:
        values = sections(view).get(section)
        if values is None:
            raise ValueError('workflow_section_invalid')
    if offset > len(values):
        raise ValueError('workflow_cursor_invalid')
    rows = []
    for item in values[offset:offset+limit]:
        if _size(rows + [item]) > PAGE_BYTES:
            if not rows:
                return {'section': section, 'items': [], 'total': len(values), 'offset': offset,
                        'complete': False, 'oversized_item': True, 'next_action': 'read_export_chunks', **identity}
            break
        rows.append(deepcopy(item))
    end = offset + len(rows)
    next_cursor = '' if end >= len(values) else base64.urlsafe_b64encode(json.dumps(
        {'identity': token_id, 'section': section, 'offset': end}).encode()).decode()
    return {'section': section, 'items': rows, 'total': len(values), 'offset': offset,
            'complete': end >= len(values), 'next_cursor': next_cursor, **identity}
