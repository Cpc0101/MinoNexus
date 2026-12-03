#!/usr/bin/env python3
"""Authenticated file-source registration through tracked tools, on a disposable DB."""
import json
import os
from pathlib import Path
import sys
import tempfile
from time import monotonic
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-source-registration-') as tmp:
        root = Path(tmp)
        os.environ.update(MINO_NEXUS_MODE='development', MINO_NEXUS_DATA_DIR=str(root),
                          MINO_NEXUS_DEV_DATA_DIR=str(root))
        from fastapi.testclient import TestClient
        from mino_nexus.app import create_app
        from mino_nexus.assistant import assistant_tools, agent_tasks
        from mino_nexus.assistant.agent_task_runtime import bound
        from mino_nexus.core.database import engine, session_scope
        from mino_nexus.core import protocol as P
        from mino_nexus.models.project import App, Project
        from mino_nexus.models.project_requirement import ProjectRequirement
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.platform.llm import dispatch_log
        from mino_nexus.resources.node_registry import get_registry

        app = create_app()
        assistant_tools.bind_app(app)
        client = TestClient(app, raise_server_exceptions=True)
        try:
            client.headers['X-Mino-Client'] = 'workbench'
            response = client.post('/auth/register', json={'email': 'source@fixture.example.test',
                'password': 'Source-Registration-Fixture-123!', 'name': 'Source owner'})
            assert response.status_code == 200, response.text
            owner = response.json()['data']['user_id']
            assert Path(engine.url.database).resolve().parent == root.resolve()
            at = '2026-12-03T00:00:00Z'
            with session_scope() as db:
                db.add(Project(id='p', name='File source fixture', created_by=owner))
                db.add(App(id='a', name='Web fixture', project_id='p', platforms='web', created_by=owner))
                db.add(ProjectRequirement(uid='rq', project_id='p', requirement_id='REQ', title='Recovery',
                    app_ids=['a'], source_url='', cases_url='', revision=1,
                    created_by=owner, created_at=at, updated_at=at))
            registry = get_registry()
            registry.register(P.Register(node_id='sourcefixture0001', token='fixture', platform='',
                scout_version='fixture', host={'os': 'mac'}, platform_contract_version=1,
                runtime_capabilities=[], scout_process_generation='fixture-process', plugins_ready=True),
                lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('registration dispatched Scout')),
                owner_user_id=owner)
            source_file = root / 'source.csv'
            source_file.write_text('external_case_no,steps_raw,expected_raw\nP0-2,compact,recover\n')
            args = {'project_id': 'p', 'requirement_id': 'REQ', 'kind': 'file',
                'configuration': {'node_id': 'sourcefixture0001', 'app_id': 'a', 'path': str(source_file),
                    'header_rows': 1, 'columns': {'external_case_no': 0, 'steps_raw': 1, 'expected_raw': 2}}}
            spec = assistant_tools.tool_by_function_name('case_source_save')
            assert spec and spec['id'] == 'case.source.save'
            with execution_user(owner):
                task = agent_tasks.create(owner, 'source-registration', 'Source fixture', project_id='p', source='tool_call')
                token = dispatch_log.bind(assistant_mutation_scope='file-source-registration-fixture')
                try:
                    start = monotonic()
                    with bound(owner, task['task_id'], heartbeat=True):
                        result = assistant_tools.run_tool(spec, args, user_id=owner, surface='mcp')
                    elapsed = monotonic() - start
                    assert result.ok, (result.status, result.summary, result.data)
                    source_id = result.data['source_id']
                    assert result.data['generation'] == 1
                    from mino_nexus.casework import case_sources
                    saved = case_sources.listing('p', summary=True, requirement_id='REQ')
                    assert saved['total'] == 1 and saved['items'][0]['source_id'] == source_id
                    with bound(owner, task['task_id']), patch.object(assistant_tools, '_asgi_request',
                            side_effect=AssertionError('replay dispatched HTTP')):
                        replay = assistant_tools.run_tool(spec, args, user_id=owner, surface='mcp')
                    assert replay.ok and replay.data['source_id'] == source_id
                    assert replay.data['generation'] == 1
                    assert replay.data['project_id'] == 'p' and replay.data['requirement_id'] == 'REQ'
                    assert set(replay.data) == {'source_id', 'project_id', 'requirement_id', 'generation'}
                    assert case_sources.listing('p', summary=True, requirement_id='REQ')['total'] == 1
                    state = agent_tasks.get(owner, task['task_id'])
                    assert not state['active_calls']
                    assert elapsed < 10, elapsed
                    with session_scope() as db:
                        db.add(ProjectRequirement(uid='rq-unknown', project_id='p', requirement_id='REQ-UNKNOWN',
                            title='Lost response fixture', app_ids=['a'], source_url='', cases_url='', revision=1,
                            created_by=owner, created_at=at, updated_at=at))
                    unknown_args = {**args, 'requirement_id': 'REQ-UNKNOWN'}
                    original_http = assistant_tools._asgi_request
                    dispatched = []
                    def lose_response(*args, **kwargs):
                        response = original_http(*args, **kwargs)
                        assert response.status_code == 200
                        dispatched.append(True)
                        raise TimeoutError('fixture response lost after transaction committed')
                    unknown_token = dispatch_log.bind(assistant_mutation_scope='lost-source-response-fixture')
                    try:
                        with bound(owner, task['task_id']), patch.object(assistant_tools, '_asgi_request',
                                side_effect=lose_response):
                            unknown = assistant_tools.run_tool(spec, unknown_args, user_id=owner, surface='mcp')
                        assert not unknown.ok and unknown.status == 503
                        with bound(owner, task['task_id']), patch.object(assistant_tools, '_asgi_request',
                                side_effect=AssertionError('unknown write dispatched again')):
                            fenced = assistant_tools.run_tool(spec, unknown_args, user_id=owner, surface='mcp')
                        assert not fenced.ok and fenced.status == 503
                        recovered = case_sources.listing('p', summary=True, requirement_id='REQ-UNKNOWN')
                        assert len(dispatched) == 1 and recovered['total'] == 1
                        assert recovered['items'][0]['requirement_id'] == 'REQ-UNKNOWN'
                    finally:
                        dispatch_log.reset(unknown_token)
                    print(json.dumps({'ok': True, 'elapsed_seconds': round(elapsed, 3),
                        'checks': ['authenticated internal ASGI route', 'file source/app/node ownership',
                            'tracked task receipt', 'stable write receipt replay', 'single persisted source',
                            'lost-response write fence and read-only recovery fixture', 'no Scout dispatch', 'disposable database'], 'production_acceptance': False}))
                finally:
                    dispatch_log.reset(token)
        finally:
            client.close()


if __name__ == '__main__':
    main()
