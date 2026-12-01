#!/usr/bin/env python3
"""Offline MCP wire/guard/byte-budget smoke with an isolated synthetic database."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def unpack(result):
    return json.loads(result['content'][0]['text'])


def check():
    import mino_nexus.startup
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from mino_nexus.core.database import DB_PATH, ensure_db
    assert DB_PATH.resolve().parent == Path(os.environ['MINO_NEXUS_DATA_DIR']).resolve()
    ensure_db()
    from mino_nexus.api import rMcp, rCaseRunner, rAssistant
    from mino_nexus.assistant.assistant_tools import ToolOutcome
    from mino_nexus.assistant.agent_contract import AGENT_INSTRUCTIONS, FULL_AGENT_INSTRUCTIONS
    from mino_nexus.assistant.agent_guide import agent_guide, GUIDE_SECTIONS
    from mino_nexus.assistant.tool_discovery import invocation, search, schema_hash, SEARCH_BYTES
    from mino_nexus.casework.task_snapshot import snapshot, PAGE_BYTES
    from mino_nexus.platform.identity import execution_user

    catalog, entry = rMcp._catalog_payload(), rMcp._tools_payload()
    assert len(entry) == 6 and len(catalog) > 100
    assert {row['name'] for row in entry} == {'tool_search', 'tool_invoke', 'agent_guide', 'agent_workflow_get', 'task_snapshot', 'task_wait'}
    assert len(AGENT_INSTRUCTIONS) < 1000
    assert len(json.dumps(agent_guide(), ensure_ascii=False).encode()) < 5000
    for section in GUIDE_SECTIONS:
        assert agent_guide(section=section)['section'] == section
    assert agent_guide(section='rules')['rules'] == FULL_AGENT_INSTRUCTIONS
    assert agent_guide(section='extensions', topic='api')['topic'] == 'api'
    for kwargs in ({'section': 'missing'}, {'section': 'routing', 'topic': 'api'}, {'section': 'extensions', 'topic': 'missing'}):
        try:
            agent_guide(**kwargs)
        except ValueError:
            pass
        else:
            raise AssertionError(kwargs)
    with patch.dict(os.environ, {'MINO_MCP_TOOL_MODE': 'full'}):
        assert len(rMcp._tools_payload()) == len(catalog) + 2

    seen, offset, version = [], 0, ''
    while True:
        page = search(catalog, {'offset': offset, 'limit': 5, 'catalog_version': version})
        assert len(page['items']) <= 5 and len(json.dumps(page).encode()) < SEARCH_BYTES
        assert all('inputSchema' not in row for row in page['items'])
        seen.extend(row['name'] for row in page['items'])
        offset, version = page['next_offset'], page['catalog_version']
        if not page['has_more']:
            break
    assert seen == sorted(row['name'] for row in catalog)
    assert search(catalog, {'catalog_version': 'stale'})['code'] == 'catalog_changed'
    for row in catalog:
        exact = search(catalog, {'name': row['name']})
        assert exact['items'][0]['inputSchema'] == row['inputSchema']
        assert exact['items'][0]['schema_hash'] == schema_hash(row)
    for args in ({'limit': 11}, {'offset': -1}, {'limit': True}, {'query': []}):
        try:
            search(catalog, args)
        except ValueError:
            pass
        else:
            raise AssertionError(args)
    for invalid in ({'schema_hash': []}, {'agent_task_id': []}, {'schema_hash': 1}):
        try:
            invocation(catalog, {'name': 'project_list', 'arguments': {}, **invalid})
        except ValueError:
            pass
        else:
            raise AssertionError('Malformed gateway metadata was accepted')
    selected = search(catalog, {'name': 'case_run'})['items'][0]
    assert 'agent_task_id' in selected['inputSchema']['required']
    try:
        invocation(catalog, {'name': 'case_run', 'arguments': {}, 'schema_hash': 'stale'})
    except ValueError as exc:
        assert str(exc) == 'tool_schema_changed'
    else:
        raise AssertionError('Stale schema was executed')

    app = FastAPI()
    app.include_router(rMcp.router)
    app.include_router(rAssistant.router)
    app.include_router(rCaseRunner.router)
    app.dependency_overrides[rAssistant.current_session] = lambda: {'user_id': 'fixture-owner'}
    with TestClient(app) as client, patch.object(rMcp.assistant_store, 'resolve_probe_token', return_value=None), patch.object(rMcp.assistant_store, 'resolve_mcp_token', return_value='fixture-owner'):
        headers = {'Authorization': 'Bearer mino_mcp_fixture'}
        def rpc(name, arguments):
            response = client.post('/mcp', headers=headers, json={'jsonrpc': '2.0', 'id': 'fixture', 'method': 'tools/call', 'params': {'name': name, 'arguments': arguments}})
            assert response.status_code == 200, response.text
            return response.json()['result']
        assert client.get('/assistant/agent-guide', params={'section': 'extensions', 'topic': 'api'}).status_code == 200
        assert client.get('/assistant/agent-guide', params={'section': 'missing'}).status_code == 422
        fixture = {'run_id': 'fixture-http', 'status': 'running', 'cases': [{'case_id': 'C', 'status': 'pending', 'summary': 'x' * 10000}]}
        with patch.object(rCaseRunner.run_store, 'get', return_value=fixture):
            response = client.get('/case-runner/tasks/fixture-http/snapshot', params={'view': 'summary'})
            assert response.status_code == 200 and response.json()['data']['items'] == []
            version = response.json()['data']['version']
            response = client.get('/case-runner/tasks/fixture-http/wait', params={'after_version': version, 'timeout_sec': 0})
            assert response.status_code == 200 and response.json()['data']['wait_timed_out']
            assert len(response.content) < 1500
            assert client.get('/case-runner/tasks/fixture-http/snapshot', params={'view': 'invalid'}).status_code == 422
        discovered = unpack(rpc('tool_search', {'name': 'case_run'}))
        assert discovered['items'][0]['schema_hash'] == selected['schema_hash']
        assert discovered['context_usage']['external_agent_tokens'] is None
        with patch.object(rMcp, 'run_tool', side_effect=AssertionError('Guard bypassed')):
            for name, args in [('case_run', {}), ('tool_invoke', {'name': 'case_run', 'arguments': {}})]:
                result = rpc(name, args)
                assert result['isError'] and unpack(result)['reason_code'] == 'agent_task_binding_required'
            denied = rpc('tool_invoke', {'name': 'case_run', 'arguments': {}, 'schema_hash': 'stale'})
            assert unpack(denied)['code'] == 'tool_schema_changed'
            conflict = rpc('tool_invoke', {'name': 'case_run', 'arguments': {'agent_task_id': 'other'}, 'agent_task_id': 'fixture-task'})
            assert unpack(conflict)['code'] == 'agent_task_binding_conflict'
        rows = []
        with patch.object(rMcp.assistant_store, 'get_profile', return_value={}), patch.object(rMcp.assistant_store, 'save_turn', side_effect=rows.append), patch.object(rMcp, 'run_tool', return_value=ToolOutcome(True, data={'projects': []})):
            direct = rpc('project_list', {})
            progressive = rpc('tool_invoke', {'name': 'project_list', 'arguments': {}})
            assert unpack(direct)['data'] == unpack(progressive)['data']
            assert all(row['steps'][0]['context_usage']['external_agent_tokens'] is None for row in rows)

    for width in (0, 100, 500, 1000, 30000):
        doc = {'run_id': 'fixture-run', 'status': 'running', 'cases': [
            {'case_id': f'C{i}', 'execution_unit_id': f'U{i}', 'session_id': f'S{i}', 'status': 'pending', 'summary': 'x' * width, 'phases': []} for i in range(100)]}
        before, offset, seen = deepcopy(doc), 0, []
        summary = snapshot(doc, view='summary')
        assert not summary['items'] and summary['total'] == 100 and summary['has_more']
        assert len(json.dumps(summary).encode()) < 1200
        while True:
            page = snapshot(doc, offset=offset)
            assert page['version'] == summary['version']
            assert len(json.dumps(page, ensure_ascii=False).encode()) <= PAGE_BYTES
            seen.extend(item['case_id'] for item in page['items'])
            assert page['next_offset'] > offset
            offset = page['next_offset']
            if not page['has_more']:
                break
        assert seen == [f'C{i}' for i in range(100)] and doc == before
        if width == 30000:
            assert all(item.get('projection_omitted') for item in page['items'])
        with patch.object(rCaseRunner.run_store, 'get', return_value=doc), execution_user('fixture-owner'):
            result = asyncio.run(rCaseRunner.wait_task('fixture-run', after_version=summary['version'], timeout_sec=0.01, _sess={'user_id': 'fixture-owner'}))['data']
            assert not result['changed'] and result['wait_timed_out'] and not result['items']
            assert len(json.dumps(result).encode()) < 1500
        changed = deepcopy(doc)
        changed['cases'][0]['resource_isolated'] = True
        assert snapshot(changed, view='summary')['version'] != summary['version']
        changed = deepcopy(doc)
        changed['cases'][0]['elapsed_ms'] = 20000
        assert snapshot(changed, view='summary')['version'] == summary['version']
        changed['status'] = 'pass'
        with patch.object(rCaseRunner.run_store, 'get', return_value=changed), execution_user('fixture-owner'):
            terminal = asyncio.run(rCaseRunner.wait_task('fixture-run', after_version=summary['version'], timeout_sec=0, _sess={'user_id': 'fixture-owner'}))['data']
            assert terminal['changed'] and not terminal['execution_pending'] and not terminal['wait_timed_out']
    print(json.dumps({'catalog_tools': len(catalog), 'initial_tools': len(entry),
                      'catalog_bytes': len(json.dumps(catalog, ensure_ascii=False).encode()),
                      'initial_tools_bytes': len(json.dumps(entry, ensure_ascii=False).encode()),
                      'instructions_chars_before': len(FULL_AGENT_INSTRUCTIONS), 'instructions_chars_after': len(AGENT_INSTRUCTIONS),
                      'guide_brief_bytes': len(json.dumps(agent_guide(), ensure_ascii=False).encode())}))
    print('PASS: progressive catalog/schema paging, exact guarded invocation, legacy direct calls, guide sections, unchanged waits, bounded complete pages, transport-only usage')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='mino-progressive-mcp-') as folder:
        os.environ.update(MINO_NEXUS_DATA_DIR=folder, MINO_NEXUS_DEV_DATA_DIR=folder, MINO_NEXUS_PUBLIC_URL='https://nexus.example.invalid')
        check()
