#!/usr/bin/env python3
"""Offline MCP origin, schema, response-budget and guide integration checks."""
import json
import os
import runpy
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-mcp-boundaries-') as root:
        with patch.dict(os.environ, {'MINO_NEXUS_DATA_DIR': root, 'MINO_NEXUS_DEV_DATA_DIR': root,
                                     'MINO_NEXUS_PUBLIC_URL': 'https://nexus.example.invalid'}):
            from fastapi import FastAPI, HTTPException
            from fastapi.testclient import TestClient
            from starlette.requests import Request
            import mino_nexus.startup
            from mino_nexus.core.database import DB_PATH, ensure_db
            assert DB_PATH.resolve().parent == Path(root).resolve()
            ensure_db()
            from mino_nexus.core.url_norm import canonical_origin
            from mino_nexus.platform.mcp_oauth import public_origin, same_resource, consent_target
            from mino_nexus.api import rMcp, rAssistant, rOAuth
            from mino_nexus.api.scout_install import public_nexus_url
            from mino_nexus.assistant.agent_guide import agent_guide

            def request(base='127.0.0.1:50104'):
                return Request({'type': 'http', 'scheme': 'http', 'path': '/', 'root_path': '',
                                'query_string': b'', 'headers': [(b'host', base.encode())],
                                'server': ('127.0.0.1', 50104)})

            for value in ('https://NEXUS.example.invalid:443/', 'https://NEXUS.example.invalid:8443/'):
                assert canonical_origin(value) == 'https://nexus.example.invalid'
            for value in ('https://user:password@example.invalid', 'https://example.invalid/path',
                          'https://example.invalid?query', 'https://example.invalid#fragment',
                          'https://example.invalid:bad', 'https://exam ple.invalid'):
                assert not canonical_origin(value), value
            assert canonical_origin('https://[2001:db8::1]:8443') == 'https://[2001:db8::1]'
            assert public_origin('http://127.0.0.1:50104') == 'https://nexus.example.invalid'
            assert public_nexus_url(request()) == 'https://nexus.example.invalid'
            assert same_resource('https://nexus.example.invalid:8443/mcp', 'https://nexus.example.invalid/mcp')
            assert not same_resource('https://other.example.invalid/mcp', 'https://nexus.example.invalid/mcp')
            assert not same_resource('https://nexus.example.invalid:bad/mcp', 'https://nexus.example.invalid/mcp')
            assert same_resource('https://[2001:db8::1]:443/mcp', 'https://[2001:db8::1]/mcp')
            with patch.dict(os.environ, {'MINO_NEXUS_PUBLIC_URL': 'https://bad.invalid/path'}):
                try:
                    public_origin('http://127.0.0.1:50104')
                except ValueError:
                    pass
                else:
                    raise AssertionError('Invalid configured origin fell back to an internal address')
                try:
                    public_nexus_url(request())
                except HTTPException as exc:
                    assert exc.status_code == 503
                else:
                    raise AssertionError('Invalid install origin accepted')
            with patch('mino_nexus.core.browser_origins.browser_origins', return_value=['https://workbench.example.invalid']):
                assert consent_target('https://nexus.example.invalid:8443') == 'https://workbench.example.invalid'
            from mino_nexus.platform.mcp_oauth import client_origin, discovery_origin, metadata, resource_metadata
            assert discovery_origin('https://nexus.example.invalid:8443/') == 'https://nexus.example.invalid:8443'
            assert discovery_origin('https://nexus.example.invalid/') == 'https://nexus.example.invalid'
            assert discovery_origin('https://other.example.invalid:8443/') == 'https://nexus.example.invalid'
            assert metadata('https://nexus.example.invalid:8443/')['issuer'] == 'https://nexus.example.invalid:8443'
            assert metadata('https://nexus.example.invalid:8443/')['token_endpoint'] == 'https://nexus.example.invalid:8443/oauth/token'
            assert metadata('https://nexus.example.invalid/')['issuer'] == 'https://nexus.example.invalid'
            assert resource_metadata('https://nexus.example.invalid:8443/')['authorization_servers'] == ['https://nexus.example.invalid:8443']
            assert resource_metadata('https://nexus.example.invalid:8443/')['resource'] == 'https://nexus.example.invalid:8443/mcp'
            assert resource_metadata('https://nexus.example.invalid/')['resource'] == 'https://nexus.example.invalid/mcp'
            assert client_origin('http://127.0.0.1:50104', '8443') == 'https://nexus.example.invalid:8443'
            assert client_origin('http://127.0.0.1:50104', '443') == 'https://nexus.example.invalid'
            assert client_origin('https://other.example.invalid:8443/', '443') == 'https://nexus.example.invalid'

            schema = {'type': 'object', 'properties': {
                'title': {'type': 'string', 'minLength': 1},
                'enum': {'type': 'object', 'default': {'title': 'preserve', 'minimum': 2},
                         'const': {'maxLength': 4}, 'enum': [{'pattern': 'literal'}]},
                'items': {'type': 'array', 'items': {'type': 'string', 'pattern': '^X'}}},
                '$defs': {'title': {'type': 'string', 'maxLength': 3}},
                'required': ['title'], 'additionalProperties': False}
            before = deepcopy(schema)
            compact = rMcp._compact_schema(schema)
            assert schema == before
            assert compact['properties']['title'] == schema['properties']['title']
            assert compact['properties']['enum'] == schema['properties']['enum']
            assert compact['properties']['items']['items'] == schema['properties']['items']['items']
            assert compact['$defs']['title'] == schema['$defs']['title']
            assert compact['required'] == ['title'] and compact['additionalProperties'] is False
            assert rMcp._result_budget('case.run') == 131072
            assert rMcp._result_budget('session.events') == 65536
            body = {'ok': True, 'data': {'task_id': 'fixture-original', 'payload': 'x' * 150000}}
            omitted = json.loads(rMcp._oversized_result(body, write=True)['content'][0]['text'])
            assert omitted['operation_ok'] and not omitted['retryable']
            assert omitted['data']['task_id'] == 'fixture-original' and '64KB' in omitted['summary']

            publish = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/publish-scout-release.py'))
            validate = publish['validate_public_url']
            assert validate('https://nexus.example.invalid:443/scout-release') == 'https://nexus.example.invalid/scout-release'
            try:
                validate('https://nexus.example.invalid:8443/scout-release')
            except ValueError:
                pass
            else:
                raise AssertionError('Legacy public release URL accepted')

            app = FastAPI()
            app.include_router(rMcp.router)
            app.include_router(rOAuth.router)
            app.include_router(rAssistant.router)
            app.dependency_overrides[rAssistant.current_session] = lambda: {'user_id': 'fixture-owner'}
            with TestClient(app, base_url='http://127.0.0.1:50104') as client:
                unauthorized = client.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'})
                assert unauthorized.status_code == 401
                challenge = unauthorized.headers['www-authenticate']
                assert 'https://nexus.example.invalid/' in challenge
                assert '50104' not in challenge and '8443' not in challenge
            with TestClient(app, base_url='https://nexus.example.invalid') as alias:
                unauthorized = alias.post(
                    '/mcp', headers={'X-Forwarded-Port': '8443'},
                    json={'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'})
                challenge = unauthorized.headers['www-authenticate']
                assert 'resource_metadata="https://nexus.example.invalid:8443/.well-known/oauth-protected-resource/mcp"' in challenge
                document = alias.get('/.well-known/oauth-protected-resource/mcp', headers={'X-Forwarded-Port': '8443'})
                assert document.json()['resource'] == 'https://nexus.example.invalid:8443/mcp'
                assert document.json()['authorization_servers'] == ['https://nexus.example.invalid:8443']
                issuer = alias.get('/.well-known/oauth-authorization-server', headers={'X-Forwarded-Port': '8443'})
                assert issuer.json()['issuer'] == 'https://nexus.example.invalid:8443'
                for detail in ('brief', 'full'):
                    response = client.get('/assistant/agent-guide', params={'detail': detail})
                    assert response.status_code == 200, response.text
                assert client.get('/assistant/agent-guide', params={'detail': 'invalid'}).status_code == 422
                assert client.get('/assistant/agent-guide').status_code == 200
            tools = {tool['name']: tool['inputSchema'] for tool in rMcp._catalog_payload()}
            assert {'tool_search', 'tool_invoke'} <= {tool['name'] for tool in rMcp._tools_payload()}
            assert 'quality_context_id' in tools['agent_workflow_get']['properties']
            assert not {'case_sheet_writeback', 'case_sheet_reconcile', 'cli_query', 'cli_execute', 'figma_read'} & tools.keys()
            assert 'agent_task_id' in tools['case_run']['required']
            assert 'agent_task_id' not in tools['source_delivery_receipt']['required']
            denied = rMcp._call('fixture-owner', 'case_run', {})
            assert denied['isError'] and json.loads(denied['content'][0]['text'])['reason_code'] == 'agent_task_binding_required'
            assert 'request_id' in tools['source_delivery_receipt']['properties']
            brief, full = agent_guide('brief'), agent_guide('full')
            assert 'execution_reuse' in brief and 'context_budget' in brief
            assert 'environment_boundary' in brief
            assert len(json.dumps(brief, ensure_ascii=False)) < len(json.dumps(full, ensure_ascii=False))
            try:
                agent_guide('invalid')
            except ValueError:
                pass
            else:
                raise AssertionError('Invalid guide mode accepted')
            print(json.dumps({'ok': True, 'tools': len(rMcp._tools_payload()),
                              'tools_list_chars': len(json.dumps(rMcp._tools_payload(), ensure_ascii=False)),
                              'guide_brief_chars': len(json.dumps(brief, ensure_ascii=False)),
                              'guide_full_chars': len(json.dumps(full, ensure_ascii=False))}))
            print('PASS: canonical origins, legacy audience migration, portless 401 challenge, consent routing, schema instance preservation, write receipt budget, public release validation, guide HTTP modes')
            print('Offline temporary-data checks only; no live MCP, client-rate-limit or business-execution claim.')


if __name__ == '__main__':
    main()
