"""Bounded MCP catalog projections; invocation stays on the original guarded path."""
from __future__ import annotations

import hashlib
import json
import re

CORE_TOOLS = frozenset({'agent_guide', 'agent_workflow_get', 'task_snapshot', 'task_wait'})
SEARCH_BYTES = 32768
SEARCH_TERMS = {
    'session_events': 'session events log logs read notes stdout assertions evidence',
    'session_record': 'session record summary assertions evidence read',
    'session_artifact': 'session artifact evidence json stdout nodes read',
    'debug_case_status': 'debug case status command result read',
    'agent_task_events': 'agent task events registration timeline read',
}


def _search_text(row):
    return (row['name'] + ' ' + row.get('title', '') + ' ' + row.get('description', '')
            + ' ' + SEARCH_TERMS.get(row['name'], '')).lower()


def entry_tools():
    return [
        {'name': 'tool_search', 'title': 'Discover tools and schemas on demand',
         'description': 'Search names by query or group first, then fetch the schema for a selected name. Results are paginated; do not scan the entire catalog.',
         'inputSchema': {'type': 'object', 'additionalProperties': False, 'properties': {
             'query': {'type': 'string', 'maxLength': 256}, 'group': {'type': 'string', 'maxLength': 256},
             'name': {'type': 'string', 'maxLength': 256, 'description': 'Exact tool name; returns its complete inputSchema.'},
             'offset': {'type': 'integer', 'minimum': 0, 'default': 0},
             'limit': {'type': 'integer', 'minimum': 1, 'maximum': 10, 'default': 5},
             'catalog_version': {'type': 'string', 'maxLength': 256, 'description': 'Retain the returned catalog version for subsequent pages.'}}},
         'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True, 'openWorldHint': False}},
        {'name': 'tool_invoke', 'title': 'Invoke a tool with its discovered schema',
         'description': 'Invoke the original tool using name and inputSchema from tool_search. Preserve permissions, task binding, idempotency, and evidence gates.',
         'inputSchema': {'type': 'object', 'additionalProperties': False, 'properties': {
             'name': {'type': 'string'}, 'arguments': {'type': 'object'},
             'schema_hash': {'type': 'string', 'description': 'Optional; must match tool_search or invocation is rejected.'},
             'agent_task_id': {'type': 'string', 'description': 'Original business task ID for testing actions.'}},
             'required': ['name', 'arguments']},
         'annotations': {'readOnlyHint': False, 'destructiveHint': True, 'idempotentHint': False, 'openWorldHint': True}},
    ]


def schema_hash(row):
    return hashlib.sha256(json.dumps(row['inputSchema'], sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def search(rows, args):
    allowed = {'query', 'group', 'name', 'offset', 'limit', 'catalog_version'}
    if set(args) - allowed:
        raise ValueError('tool_search_arguments_invalid')
    for key in ('query', 'group', 'name', 'catalog_version'):
        if key in args and (not isinstance(args[key], str) or len(args[key]) > 256):
            raise ValueError('tool_search_arguments_invalid')
    offset, limit = args.get('offset', 0), args.get('limit', 5)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError('tool_search_page_invalid')
    rows = sorted(rows, key=lambda row: row['name'])
    version = hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if args.get('catalog_version') and args['catalog_version'] != version:
        return {'code': 'catalog_changed', 'catalog_version': version, 'retryable': True,
                'items': [], 'hint': '目录已变更；重新查当前工具，不重放写操作。'}
    name = args.get('name', '').replace('.', '_')
    tokens = re.findall(r'[^\s]+', args.get('query', '').lower().replace('.', '_'))
    group = args.get('group', '').replace('.', '_')
    selected = [row for row in rows if (not name or row['name'] == name)
                and (not group or row['name'].startswith(group + '_'))
                and all(token in _search_text(row) for token in tokens)]
    items = []
    for row in selected[offset:offset + limit]:
        item = dict(row) if name else {key: row.get(key) for key in ('name', 'title', 'description', 'annotations')}
        item['schema_hash'] = schema_hash(row)
        if not name:
            item['description'] = str(item['description'] or '')[:160]
        if len(json.dumps(items + [item], ensure_ascii=False).encode()) > SEARCH_BYTES:
            if not items:
                return {'code': 'tool_schema_too_large', 'items': [], 'catalog_version': version,
                        'retryable': False, 'hint': '工具schema超过有界目录预算；维护该工具的参数schema后再调用。'}
            break
        items.append(item)
    end = offset + len(items)
    response = {'catalog_version': version, 'total': len(selected), 'items': items,
            'next_offset': end, 'has_more': end < len(selected),
            'groups': sorted({row['name'].split('_', 1)[0] for row in rows}),
            'next_action': '按name精确读取inputSchema，然后tool_invoke；缓存同一schema_hash。'}
    if not selected:
        ranked = []
        for row in rows:
            if group and not row['name'].startswith(group + '_'):
                continue
            matched = [token for token in tokens if token in _search_text(row)]
            if not matched:
                continue
            ranked.append((len(matched), row['name'], {
                'name': row['name'], 'title': str(row.get('title', '') or '')[:160],
                'matched_terms': matched, 'unmatched_terms': [token for token in tokens if token not in matched]}))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        response.update(search_complete=True, match_policy='all_query_terms',
                        suggestions=[item[2] for item in ranked[:3]],
                        hint='无全词匹配不证明工具缺失；缩短 query 或使用返回的 group，再按精确 name 取 schema。建议不是已选工具，不自动调用。')
    return response


def invocation(rows, args):
    if set(args) - {'name', 'arguments', 'schema_hash', 'agent_task_id'}:
        raise ValueError('tool_invoke_arguments_invalid')
    name, arguments = args.get('name'), args.get('arguments')
    if not isinstance(name, str) or not name or len(name) > 256 or not isinstance(arguments, dict):
        raise ValueError('tool_invoke_arguments_invalid')
    for key in ('schema_hash', 'agent_task_id'):
        if key in args and (not isinstance(args[key], str) or len(args[key]) > 256):
            raise ValueError('tool_invoke_arguments_invalid')
    name = name.replace('.', '_')
    row = next((row for row in rows if row['name'] == name), None)
    if row is None:
        raise ValueError('tool_not_found')
    if args.get('schema_hash') and args['schema_hash'] != schema_hash(row):
        raise ValueError('tool_schema_changed')
    arguments = dict(arguments)
    binding = args.get('agent_task_id')
    if binding:
        if not isinstance(binding, str) or arguments.get('agent_task_id', binding) != binding:
            raise ValueError('agent_task_binding_conflict')
        arguments['agent_task_id'] = binding
    return name, arguments
