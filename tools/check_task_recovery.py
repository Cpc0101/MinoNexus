#!/usr/bin/env python3
"""Disposable task correction, reference isolation and HTTP/MCP contract checks."""
import os
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-task-recovery-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.assistant import agent_tasks as tasks
        from mino_nexus.assistant.agent_task_runtime import observe_links
        from mino_nexus.contract.agent_workflow import transition
        from mino_nexus.models.agent_task import AgentTask
        from mino_nexus.models.agent_workflow import AgentWorkflow
        from mino_nexus.api.rAgentTasks import router, current_session
        from mino_nexus.api.rMcp import _catalog_payload
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        with patch('mino_nexus.assistant.assistant_reports.configuration', return_value={'effective_url': 'https://fixture.invalid', 'source': 'fixture'}):
            plan = ['preparation', 'verification', 'report']
            tasks.create('owner', 'task', 'Manual cases exist', scope='Original source', environment='test',
                         intent='execute_only', activity_plan=plan)
            workflow, _ = transition(None, 'init', 'scope-flow', {
                'scope': 'Original manual cases', 'source_read_id': 'source-read',
                'source': {'kind': 'fixture', 'reference': 'offline'}, 'expected_units': ['C1'],
                'target_matrix': [{'case_ids': ['C1'], 'app_id': 'fixture-app', 'platform': 'web',
                                   'environment': 'test', 'surface': '', 'build': ''}]}, tasks.now())
            with session_scope() as db:
                db.add(AgentWorkflow(owner_user_id='owner', workflow_id='scope-flow', state=workflow, revision=0, updated_at=tasks.now()))
                historic = deepcopy(workflow)
                historic['scope'] = 'Unrelated historic cases'
                db.add(AgentWorkflow(owner_user_id='owner', workflow_id='historic', state=historic, revision=0, updated_at=tasks.now()))
                row = db.get(AgentTask, ('owner', 'task'))
                row.state = {**row.state, 'links': [{'kind': 'workflow', 'id': 'scope-flow'}],
                             'active_calls': {'pending': {'tool': 'case.run', 'started_at': tasks.now(), 'return_status': 'running'}}}
            before = tasks.get('owner', 'task')
            correction = {'event_id': 'operator-correction', 'expected_revision': before['revision'],
                          'intent': 'full', 'activity_plan': ['authoring', *plan],
                          'summary': 'Manual cases already exist; Agent implements scripts'}
            corrected = tasks.reconfigure('owner', 'task', correction)
            assert corrected['intent'] == 'full' and corrected['activity_plan'][0] == 'authoring'
            for field in ('scope', 'environment', 'links', 'active_calls', 'started_at', 'questions'):
                assert corrected[field] == before[field], field
            assert tasks.reconfigure('owner', 'task', correction)['revision'] == corrected['revision']
            for bad, error in (({**correction, 'summary': 'different'}, 'already used'),
                               ({**correction, 'event_id': 'stale'}, 'revision_conflict'),
                               ({**correction, 'event_id': 'scope-change', 'scope': 'different'}, 'cannot change')):
                try:
                    tasks.reconfigure('owner', 'task', bad)
                except ValueError as exc:
                    assert error in str(exc), exc
                else:
                    raise AssertionError(bad)
            try:
                tasks.reconfigure('other-owner', 'task', correction)
            except ValueError as exc:
                assert 'not found' in str(exc)
            else:
                raise AssertionError('foreign task correction accepted')
            try:
                tasks.reconfigure('owner', 'task', {**correction, 'event_id': 'reopen-analysis', 'expected_revision': corrected['revision'], 'activity_plan': ['analysis', 'authoring', *plan]})
            except ValueError as exc:
                assert 'design_not_required' in str(exc)
            else:
                raise AssertionError('Mode correction reopened locked requirements')
            tasks.create('owner', 'terminal', 'Completed local fixture')
            terminal = tasks.mutate('owner', 'terminal', 'event', {'event_id': 'cancel', 'summary': 'No run created', 'status': 'cancelled'})
            try:
                tasks.reconfigure('owner', 'terminal', {**correction, 'expected_revision': terminal['revision']})
            except ValueError as exc:
                assert 'active external' in str(exc)
            else:
                raise AssertionError('Terminal task reopened')
            resumed = tasks.mutate('owner', 'task', 'event', {'event_id': 'writing', 'phase': 'authoring', 'summary': 'Implement original C1'})
            assert resumed['presentation']['phase'] == 'authoring'
            with session_scope() as db:
                assert db.get(AgentWorkflow, ('owner', 'scope-flow')).state == workflow
            with patch.object(tasks, 'link') as linked, patch.object(tasks, 'assign_project') as assigned:
                for tool in ('agent.workflow.get', 'agent.workflow.list', 'task.get', 'task.snapshot', 'session.record'):
                    observe_links('owner', 'task', {'workflow_id': 'historic', 'project_id': 'foreign'},
                                  SimpleNamespace(ok=True, tool_id=tool, data={'workflow_id': 'historic', 'task_id': 'other'}))
                assert not linked.called and not assigned.called
                observe_links('owner', 'task', {'workflow_id': 'scope-flow'}, SimpleNamespace(ok=True, tool_id='agent.workflow.start', data={}))
                linked.assert_called_once_with('owner', 'task', 'workflow', 'scope-flow')
            with patch('mino_nexus.assistant.agent_workflow.operate', return_value={'project_id': ''}):
                related = tasks.link('owner', 'task', 'workflow', 'historic', 'reference', 'make-reference')
                assert [f['workflow_id'] for f in related['presentation']['workflows']] == ['scope-flow']
                assert related['presentation']['related_workflows'][0]['workflow_id'] == 'historic'
                assert tasks.link('owner', 'task', 'workflow', 'historic')['revision'] == related['revision']
                linked_scope = tasks.link('owner', 'task', 'workflow', 'historic', 'scope')
                assert len(linked_scope['presentation']['workflows']) == 2
                replayed = tasks.link('owner', 'task', 'workflow', 'historic', 'reference', 'make-reference')
                assert len(replayed['presentation']['workflows']) == 2 and replayed['revision'] == linked_scope['revision']
                try:
                    tasks.link('owner', 'task', 'workflow', 'historic', 'scope', 'make-reference')
                except ValueError as exc:
                    assert 'already used' in str(exc)
                else:
                    raise AssertionError('role audit replay changed parameters')
                demoted = tasks.link('owner', 'task', 'workflow', 'historic', 'dependency')
                assert len(demoted['presentation']['workflows']) == 1
                assert len([l for l in demoted['links'] if l['id'] == 'historic']) == 1
            removed = tasks.unlink('owner', 'task', 'workflow', 'historic', 'remove-mislink')
            assert len(removed['links']) == 1 and removed['active_calls'] == before['active_calls']
            assert tasks.unlink('owner', 'task', 'workflow', 'historic', 'remove-mislink')['revision'] == removed['revision']
            with patch('mino_nexus.assistant.agent_workflow.operate', return_value={'project_id': ''}):
                relinked = tasks.link('owner', 'task', 'workflow', 'historic', 'reference')
                repeated = tasks.unlink('owner', 'task', 'workflow', 'historic', 'remove-mislink')
                assert repeated['revision'] == relinked['revision'] and any(l['id'] == 'historic' for l in repeated['links'])
            with session_scope() as db:
                assert db.get(AgentWorkflow, ('owner', 'historic')) is not None
            app = FastAPI()
            app.include_router(router, prefix='/assistant')
            app.dependency_overrides[current_session] = lambda: {'user_id': 'owner'}
            with TestClient(app) as client:
                latest = tasks.get('owner', 'task')
                body = {**correction, 'event_id': 'http-correction', 'expected_revision': latest['revision']}
                response = client.post('/assistant/agent-tasks/task/reconfigure', json=body)
                assert response.status_code == 200, response.text
                assert client.post('/assistant/agent-tasks/task/reconfigure', json=body).status_code == 200
                assert client.post('/assistant/agent-tasks/task/reconfigure', json={**body, 'event_id': 'http-stale'}).status_code == 409
                assert client.post('/assistant/agent-tasks/task/reconfigure', json={**body, 'expected_revision': True}).status_code == 422
                assert client.post('/assistant/agent-tasks/task/unlink', json={'kind': 'workflow', 'reference': 'historic', 'event_id': 'http-unlink', 'expected_revision': tasks.get('owner', 'task')['revision']}).status_code == 200
            catalog = {t['name']: t['inputSchema'] for t in _catalog_payload()}
            assert 'expected_revision' in catalog['agent_task_reconfigure']['required']
            assert 'event_id' in catalog['agent_task_unlink']['required']
            assert catalog['agent_task_link']['properties']['relation']['enum'] == ['scope', 'reference', 'dependency']
            events = tasks.events('owner', 'task', limit=100)['items']
            audit = next(e for e in events if e['event_id'] == 'operator-correction')
            assert audit['previous_configuration']['intent'] == 'execute_only'
            assert any(e['kind'] == 'unlink' for e in events)
        print('PASS: audited CAS/idempotent mode correction; source/scope/active-call preservation; authoring recovery; read-only isolation; reference coverage exclusion; non-destructive unlink; HTTP and MCP schemas')
        print('Disposable fixtures only; no business task or device execution.')


if __name__ == '__main__':
    main()
