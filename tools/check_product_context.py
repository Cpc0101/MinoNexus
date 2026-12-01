#!/usr/bin/env python3
"""Authenticated HTTP/SQL source-context smoke with an isolated provider, not business QA."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-product-context-') as tmp:
        os.environ.update(MINO_NEXUS_MODE='development', MINO_NEXUS_DATA_DIR=tmp, MINO_NEXUS_DEV_DATA_DIR=tmp)
        from fastapi.testclient import TestClient
        from mino_nexus.app import create_app
        from mino_nexus.core.database import engine, session_scope
        from mino_nexus.contract.quality import digest
        from mino_nexus.platform.identity import require_user_id, execution_user
        from mino_nexus.knowledge import product_context
        from mino_nexus.api.rMcp import _catalog_payload
        client = TestClient(create_app())
        client.headers['X-Mino-Client'] = 'workbench'
        count = 0
        def req(method, path, body=None, expected=200):
            nonlocal count
            response = client.request(method, path, json=body)
            assert response.status_code == expected, (path, response.status_code, response.text[:1800])
            count += 1
            return response.json().get('data', response.json())
        owner = req('POST', '/auth/register', {'email': 'owner@source.example.test', 'password': 'Source-Fixture-123!', 'name': 'Owner'})
        other = req('POST', '/auth/register', {'email': 'other@source.example.test', 'password': 'Source-Fixture-123!', 'name': 'Other'})
        client.headers['Authorization'] = 'Bearer ' + owner['token']
        project = req('POST', '/project/create', {'name': 'Source smoke'})['id']
        app = req('POST', '/project/app/create', {'project_id': project, 'name': 'Web', 'platforms': 'web'})['id']
        q, p = f'/project/{project}/quality', f'/project/{project}'
        req('POST', p+'/requirements', {'title': 'Team invite', 'requirement_id': 'TEAM', 'app_ids': [app]})
        assert Path(engine.url.database).parent.resolve() == Path(tmp).resolve()
        def snapshot(version='v1', label='Invite'):
            ref = {'file_key': 'ABCDEF', 'version': version, 'node_id': '1:1'}
            value = {'schema_version': 1, 'kind': 'figma', 'file_key': 'ABCDEF', 'version': version,
                'name': 'Team', 'scope': {'kind': 'selected_nodes', 'root_ids': ['1:1'], 'complete': True, 'whole_file': False},
                'nodes': [{'id': '1:1', 'type': 'FRAME', 'name': label, 'source_ref': ref}],
                'interactions': [{'id': '1:1:0', 'source_node_id': '1:1', 'trigger': {'type': 'ON_CLICK'},
                    'actions': [{'type': 'NODE', 'destinationId': '2:1'}], 'runtime_verified': False,
                    'evidence': 'design_declared', 'source_ref': ref}], 'flow_starting_points': [],
                'gaps': [{'kind': 'destination_outside_snapshot', 'node_id': '2:1'}],
                'business_rules': 'not_inferred', 'test_result': 'not_executed'}
            value['content_hash'] = digest(value)
            return value
        provider_calls = []
        def provider(**kwargs):
            provider_calls.append(kwargs)
            assert require_user_id() == owner['user_id']
            assert kwargs['kind'] in ('mcp', 'cli')
            if kwargs['plugin_id'] == 'figma':
                params = kwargs['params']
                assert 'personal_access_token' not in params
                if params.get('action') == 'document_snapshot':
                    return {'ok': True, 'snapshot': snapshot(params['version'], 'New invite' if params['version'] == 'v2' else 'Invite')}
                return {'ok': True, 'version': 'v1', 'items': [{'id': '1:1', 'name': 'Team'}], 'complete': True, 'next_offset': 1}
            return {'ok': True, 'cli_version': 'fixture-3.5.2', 'command_supported': True, 'schema_hash': 'a'*64}
        with patch('mino_nexus.resources.node_plugin_call.call_plugin', side_effect=provider):
            catalog = {row['name'] for row in _catalog_payload()}
            assert {'figma_read', 'cli_capabilities', 'quality_document_figma'} <= catalog
            index = req('POST', '/runtime/figma/read', {'url': 'https://www.figma.com/design/ABCDEF/Team'})
            assert index['version'] == 'v1'
            assert req('POST', '/runtime/cli/capabilities', {'plugin': 'feishu', 'command': ['sheets', '+cells-get']})['command_supported']
            req('POST', '/runtime/figma/read', {'operation': 'delete'}, expected=422)
            body = {'request_id': 'figma-one', 'title': 'Team design', 'url': 'https://www.figma.com/design/ABCDEF/Team?node-id=1-1', 'version': 'v1'}
            doc = req('POST', q+'/documents/figma', body)
            calls = len(provider_calls)
            assert req('POST', q+'/documents/figma', body)['id'] == doc['id'] and len(provider_calls) == calls
            req('POST', q+'/documents/figma', {**body, 'version': 'v2'}, expected=409)
            req('POST', q+'/requirements/TEAM/documents', {'revision_id': doc['id'], 'role': 'design', 'app_ids': [app]})
            requirement = req('POST', q+'/documents', {'title': 'Business', 'content': 'Owner can invite a member.', 'completeness': 'complete'})
            req('POST', q+'/requirements/TEAM/documents', {'revision_id': requirement['id'], 'role': 'requirement', 'app_ids': [app]})
            context = req('POST', q+'/requirements/TEAM/context', {'request_id': 'context-one', 'mode': 'design', 'app_id': app, 'platform': 'web', 'environment': 'pre', 'build': 'fixture'})
            assert context['ready_for_generation'] and context['test_result'] == 'not_executed'
            nodes = req('GET', q+'/contexts/'+context['id']+'?section=design_nodes')
            assert nodes['items'][0]['name'] == 'Invite' and nodes['items'][0]['document_ref']['revision_id'] == doc['id']
            edge = req('GET', q+'/contexts/'+context['id']+'?section=design_interactions')['items'][0]
            assert edge['runtime_verified'] is False
            assert req('GET', q+'/contexts/'+context['id']+'?section=design_gaps')['items'][0]['kind'] == 'destination_outside_snapshot'
            updated = req('POST', q+'/documents/figma', {**body, 'request_id': 'figma-two', 'version': 'v2', 'document_id': doc['document_id'], 'expected_revision': doc['revision']})
            req('POST', q+'/requirements/TEAM/documents', {'revision_id': updated['id'], 'expected_revision_id': doc['id'], 'role': 'design', 'app_ids': [app]})
            assert req('GET', q+'/contexts/'+context['id']+'?section=design_nodes')['items'][0]['name'] == 'Invite'
            next_context = req('POST', q+'/requirements/TEAM/context', {'request_id': 'context-two', 'mode': 'design', 'app_id': app, 'platform': 'web'})
            assert req('GET', q+'/contexts/'+next_context['id']+'?section=design_nodes')['items'][0]['name'] == 'New invite'
            with execution_user(owner['user_id']), session_scope() as db:
                edits, gaps = product_context.changes(db, project, [{'revision_id': doc['id']}], [{'revision_id': updated['id']}])
                assert len(edits) == 1 and edits[0]['section'] == 'nodes' and not gaps
            client.headers['Authorization'] = 'Bearer ' + other['token']
            calls = len(provider_calls)
            req('POST', q+'/documents/figma', {**body, 'request_id': 'other'}, expected=404)
            req('GET', q+'/contexts/'+context['id']+'?section=design_nodes', expected=404)
            assert len(provider_calls) == calls
            client.headers['Authorization'] = 'Bearer ' + owner['token']
        with patch('mino_nexus.resources.node_plugin_call.call_plugin', return_value={'ok': False, 'status': 429, 'reason_code': 'figma_rate_limited', 'retry_after': '3'}):
            error = req('POST', '/runtime/figma/read', {'file_key': 'ABCDEF'}, expected=429)
            assert error['detail']['retry_after'] == '3'
        bad = snapshot(); bad['nodes'][0]['name'] = 'tampered'
        with patch('mino_nexus.resources.node_plugin_call.call_plugin', return_value={'ok': True, 'snapshot': bad}):
            error = req('POST', q+'/documents/figma', {**body, 'request_id': 'bad'}, expected=422)
            assert error['detail']['reason_code'] == 'figma_snapshot_hash_mismatch'
        for change, reason in (({'scope': []}, 'figma_snapshot_scope_invalid'),
                ({'scope': {'kind': 'selected_nodes', 'complete': True, 'whole_file': False, 'root_ids': [{}]}}, 'figma_snapshot_scope_invalid'),
                ({'nodes': [{**snapshot()['nodes'][0], 'source_ref': []}]}, 'figma_snapshot_source_mismatch'),
                ({'interactions': [{**snapshot()['interactions'][0], 'actions': [None]}]}, 'figma_snapshot_evidence_invalid')):
            bad = {**snapshot(), **change}; bad['content_hash'] = digest({k:v for k,v in bad.items() if k != 'content_hash'})
            with patch('mino_nexus.resources.node_plugin_call.call_plugin', return_value={'ok': True, 'snapshot': bad}):
                error = req('POST', q+'/documents/figma', {**body, 'request_id': 'invalid-'+reason}, expected=422)
                assert error['detail']['reason_code'] == reason, error
        wrong_source = snapshot(); wrong_source['file_key'] = 'WRONGKEY'
        for item in wrong_source['nodes'] + wrong_source['interactions']:
            item['source_ref']['file_key'] = 'WRONGKEY'
        wrong_source['content_hash'] = digest({k:v for k,v in wrong_source.items() if k != 'content_hash'})
        with patch('mino_nexus.resources.node_plugin_call.call_plugin', return_value={'ok': True, 'snapshot': wrong_source}):
            error = req('POST', q+'/documents/figma', {**body, 'request_id': 'wrong-source'}, expected=422)
            assert error['detail']['reason_code'] == 'figma_snapshot_source_mismatch'
        from types import SimpleNamespace
        before_snapshot, after_snapshot = snapshot(), snapshot('v2')
        rows = {key: SimpleNamespace(id=key, project_id=project, document_id='fixture-design',
            provenance={'kind': 'figma'}, content=json.dumps(value)) for key,value in
            (('before', before_snapshot), ('after', after_snapshot))}
        db = SimpleNamespace(get=lambda model, key: rows[key])
        left, right = [{'revision_id': 'before'}], [{'revision_id': 'after'}]
        assert product_context.changes(db, project, left, right) == ([], [])
        after_snapshot['scope']['root_ids'] = ['1:2']
        after_snapshot['nodes'].append({**deepcopy(after_snapshot['nodes'][0]), 'id': '1:2',
            'source_ref': {'file_key': 'ABCDEF', 'version': 'v2', 'node_id': '1:2'}})
        after_snapshot['content_hash'] = digest({k:v for k,v in after_snapshot.items() if k != 'content_hash'})
        rows['after'].content = json.dumps(after_snapshot)
        edits, gaps = product_context.changes(db, project, left, right)
        assert not edits and gaps[0]['kind'] == 'design_node_scope_changed'
        rows['after'].content = '{}'
        edits, gaps = product_context.changes(db, project, left, right)
        assert not edits and any(x['kind'] == 'figma_snapshot_invalid' for x in gaps)
        from mino_nexus.resources.node_registry import sanitize_plugins
        public = sanitize_plugins([{'class':'mcp', 'id':'figma', 'design_read_version':1},
            {'class':'cli', 'id':'feishu', 'cli_knowledge_version':1},
            {'class':'mcp', 'id':'figma', 'design_read_version':True}])
        assert public[0]['design_read_version'] == public[1]['cli_knowledge_version'] == 1
        assert 'design_read_version' not in public[2]
        assert product_context.validate_snapshot(snapshot())['scope']['whole_file'] is False
        print(json.dumps({'ok': True, 'http_checks': count, 'checks': ['authenticated imports/idempotent replay',
            'project isolation', 'immutable design sections', 'semantic design diff', 'MCP discovery', 'upstream errors/hash validation'],
            'database': 'temporary', 'live_provider_or_target_ui': False}))


if __name__ == '__main__':
    main()
