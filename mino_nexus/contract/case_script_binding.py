"""Incremental fixed-revision script bindings without narrowing the source manifest."""
from copy import deepcopy
import re
from pathlib import PurePosixPath
from mino_nexus.contract.agent_workflow import text, facts


def update(state, args, now):
    if (state.get('execution_policy') or {}).get('execution_strategy') != 'case_first':
        raise ValueError('case_first_binding_policy_required')
    unit = args.get('unit')
    environment = text(args.get('environment'), 'environment', 200)
    if unit not in state.get('expected_units', []) or not any(t['environment'] == environment and unit in t['case_ids'] for t in state.get('target_matrix', [])):
        raise ValueError('case_script_binding_scope_invalid')
    revision = text(args.get('script_revision'), 'script_revision', 64)
    path = text(args.get('script_path'), 'script_path', 1000)
    pure = PurePosixPath(path)
    evidence = facts(args.get('evidence', []))
    if not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', revision) or pure.is_absolute() or '..' in pure.parts or '\\' in path or not path.startswith('tests/') or not path.endswith('.py') or not evidence:
        raise ValueError('case_script_binding_fixed_revision_required')
    request = text(args.get('request_id'), 'request_id', 128)
    expected = args.get('expected_revision', 0)
    if type(expected) is not int or expected < 0:
        raise ValueError('case_script_binding_revision_invalid')
    bindings = state.setdefault('incremental_bindings', {}).setdefault(environment, {})
    previous = bindings.get(unit)
    value = {'unit': unit, 'environment': environment, 'script_path': path, 'script_revision': revision,
             'evidence': evidence, 'source_read_id': state['source_read_id'], 'source_content_hash': state['source']['content_hash']}
    if previous:
        replay = next((h for h in previous['history'] if h['request_id'] == request), None)
        if replay:
            if replay['value'] != value:
                raise ValueError('case_script_binding_request_conflict')
            return deepcopy(previous)
    if (previous['revision'] if previous else 0) != expected:
        raise ValueError('case_script_binding_revision_conflict')
    for attempt in state.get('attempts', []):
        if attempt['unit'] == unit and (not attempt.get('outcome') or attempt.get('write_outcome') == 'unknown' and attempt['attempt_id'] not in state.get('resolutions', {})):
            raise ValueError('case_script_binding_original_attempt_pending')
    entry = {**value, 'revision': expected + 1, 'updated_at': now,
             'history': (deepcopy(previous['history']) if previous else []) + [{'request_id': request, 'value': value, 'at': now}]}
    bindings[unit] = entry
    return deepcopy(entry)
