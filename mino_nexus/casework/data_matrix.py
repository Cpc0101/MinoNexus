"""Explicit input rows expand into independently identified execution units."""
from __future__ import annotations
from copy import deepcopy
import re
import json
from mino_nexus.core.protocol import validate_runtime_data

_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z')


def validate(value):
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > 200:
        raise ValueError('case_matrix_invalid')
    out, size = {}, 0
    for target, rows in value.items():
        if not isinstance(target, str) or not target or len(target) > 1024 or not isinstance(rows, list) or not 1 <= len(rows) <= 100:
            raise ValueError('case_matrix_invalid')
        seen, items = set(), []
        for row in rows:
            if not isinstance(row, dict) or set(row) != {'id', 'inputs'} or not isinstance(row['id'], str) or not _ID.fullmatch(row['id']) or row['id'] in seen:
                raise ValueError('case_matrix_row_invalid')
            seen.add(row['id'])
            item = {'id': row['id'], 'inputs': validate_runtime_data(row['inputs'])}
            size += len(json.dumps(item, ensure_ascii=False).encode()) + len(target.encode())
            if size > 1024 * 1024:
                raise ValueError('case_matrix_too_large')
            items.append(item)
        out[target] = items
    return out


def expand(cases, matrix):
    matrix = validate(matrix)
    known = {str(case.get(key) or '') for case in cases for key in ('case_id', 'script_path')}
    if set(matrix) - known:
        raise ValueError('case_matrix_target_unknown')
    expanded = []
    for case in cases:
        cid, path = str(case['case_id']), str(case.get('script_path') or '')
        if cid in matrix and path in matrix and cid != path:
            raise ValueError('case_matrix_target_ambiguous')
        rows = matrix.get(path, matrix.get(cid))
        if rows is None:
            expanded.append(deepcopy(case))
            if len(expanded) > 10000:
                raise ValueError('case_matrix_too_large')
            continue
        for row in rows:
            variant = deepcopy(case)
            variant['matrix_variant_id'] = row['id']
            variant['inputs'] = validate_runtime_data({**variant.get('inputs', {}), **row['inputs']})
            expanded.append(variant)
            if len(expanded) > 10000:
                raise ValueError('case_matrix_too_large')
    return expanded
