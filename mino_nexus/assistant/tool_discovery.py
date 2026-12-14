from __future__ import annotations

import hashlib
import json
import os
import re

GOLDEN_TOOL_ORDER = (
    'agent_guide',
    'project_list',
    'fabric_devices',
    'fabric_run',
    'fabric_run_status',
    'fabric_runs_list',
    'fabric_run_cancel',
    'resource_account_list',
    'resource_account_otp',
)
GOLDEN_TOOLS = frozenset(GOLDEN_TOOL_ORDER)
MCP_TOOL_MODES = frozenset({'golden', 'progressive', 'full'})
CORE_TOOLS = frozenset({'agent_guide', 'agent_workflow_get', 'fabric_devices', 'fabric_run', 'fabric_run_status', 'fabric_runs_list'})
SEARCH_BYTES = 32768
SEARCH_TERMS = {
    'case_list': 'case list scripts tests 用例 列表 脚本',
    'agent_task_start': 'agent task start register board 任务 启动 注册 看板',
    'agent_task_event': 'agent task event phase progress startup_delivered 事件 阶段 进展',
    'agent_task_events': 'agent task events registration timeline read 任务 事件 时间线',
    'agent_task_get': 'agent task get status revision answers 任务 状态 答案',
    'agent_task_list': 'agent task list boards 任务 列表',
    'agent_task_question': 'agent task question ask help gap 提问 缺口 求助',
    'agent_task_inbox': 'agent task inbox answers reply 收件箱 回答',
    'agent_task_reconfigure': 'agent task reconfigure mode execute_only full 改模式 纠正',
    'agent_workflow_init': 'agent workflow init lock source_read_id 工作流 初始化 锁定',
    'agent_workflow_execution': 'agent workflow execution rerun managed notify 工作流 执行 重跑',
    'agent_workflow_report': 'agent workflow report final delivery summary 工作流 报告 交付',
    'source_deliver': 'source deliver feishu lark meego snapshot 来源 飞书 交付 快照',
    'resource_account_list': 'resource account list pool 账号 号池 列表',
    'resource_account_otp': 'resource account otp verification code 验证码 邮箱 短信',
    'resource_account_select': 'resource account select choose candidate 选号 账号 筛选',
    'resource_account_create': 'resource account create add pool 补号 新增 账号',
    'project_list': 'project list workspace 项目 列表',
    'requirement_list': 'requirement list docs 需求 列表',
    'fabric_devices': 'fabric devices ccg list android ios web desktop mac windows 设备 列表',
    'fabric_run': 'fabric run dispatch execute ccg test cases desktop mac windows electron 执行 派单 跑批',
    'fabric_run_status': 'fabric run status detail artifacts download 状态 详情 产物',
    'fabric_runs_list': 'fabric runs list history recent 运行 列表 历史',
    'fabric_run_cancel': 'fabric run cancel stop abort 取消 停止',
}


def resolve_mcp_tool_mode(raw: str | None = None) -> str:
    value = os.environ.get('MINO_MCP_TOOL_MODE') if raw is None else raw
    mode = str(value or '').strip().lower()
    return mode if mode in MCP_TOOL_MODES else 'golden'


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
                'description': str(row.get('description', '') or '')[:160],
                'schema_hash': schema_hash(row),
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
