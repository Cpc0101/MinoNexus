#!/usr/bin/env python3
"""Disposable startup handshake smoke; no cloud calls, real tasks or devices."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-exec-startup-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        from mino_nexus.assistant import agent_tasks as tasks
        from mino_nexus.assistant.agent_task_runtime import tracked_mcp, tracked_tool, bound
        from mino_nexus.platform.llm.repo import load_all, list_assistant_tools
        load_all()  # Parse and validate the production catalog, not a hand-built YAML fixture.
        spec = next(item for item in list_assistant_tools() if item['id'] == 'agent.task.start')
        assert 'include_readiness' in spec['params_schema']['properties']
        assert 'board_url' in spec['description']
        assert spec['params_schema']['additionalProperties'] is False
        assert set(spec['params_schema']['required']) == {'task_id', 'title'}
        from mino_nexus.contract.agent_startup import startup_protocol
        incomplete = startup_protocol('fixture-task', '', False, active=True, phase='verification',
            workflow_ids=['fixture-flow'], progress={'workflow_id': 'fixture-flow'})
        assert not incomplete['phase_reported'] and not incomplete['startup_ready']
        calls = []

        @tracked_mcp
        def dispatch(uid, name, args):
            calls.append(name)
            return {'content': [{'type': 'text', 'text': '{"ok":true}'}]}

        with patch('mino_nexus.assistant.assistant_reports.configuration', return_value={
                'effective_url': 'https://fixture.invalid', 'source': 'fixture'}):
            task = tasks.create('fixture-owner', 'fixture-exec', 'Offline execution startup',
                intent='execute_only', activity_plan=['preparation', 'verification', 'report'],
                include_readiness=True)
            assert task['readiness']['section'] == 'readiness'
            protocol = task['startup_protocol']
            assert protocol['contract'] == 'agent_startup.v1'
            assert not protocol['required'] and protocol['continue_in_same_turn']
            assert protocol['progress_channel'] == 'commentary'
            assert protocol['next_tool'] is None
            assert protocol['task_id'] == task['task_id'] and protocol['board_url'] == task['board_url']
            assert protocol['requires_current_request_binding']
            assert not protocol['startup_is_completion']
            assert not protocol['execution_authorized'] and not protocol['automatic_resume']
            assert task['presentation']['workflows'] == []
            # Bound debug_case_execute still requires a locked workflow (not blocked by startup_delivered).
            rejected = dispatch('fixture-owner', 'debug_case_execute', {'agent_task_id': task['task_id']})
            assert rejected['isError'] and not calls, rejected
            assert json.loads(rejected['content'][0]['text'])['reason_code'] == 'case_source_not_locked'
            # Optional startup_delivered=True remains backward-compatible and recorded.
            declared = tasks.mutate('fixture-owner', task['task_id'], 'event', {
                'event_id': 'fixture-startup', 'startup_delivered': True,
                'summary': 'Displayed ' + task['board_url'], 'phase': 'preparation',
                'next_action': 'Verify current authorized workflow binding'})
            assert declared['startup_delivered']
            assert not declared['startup_protocol']['required']
            assert declared['startup_protocol']['continue_in_same_turn']
            assert declared['startup_protocol']['next_tool'] is None
            assert declared['startup_protocol']['after_declaration'] == \
                'verify_current_workflow_binding_then_authorized_next_action'
            assert declared['reported_status'] == 'running' and not declared['finished_at']
            assert declared['presentation']['workflows'] == []
            # Read-only views do not mutate event/revision state or grant authorization.
            reread = tasks.get('fixture-owner', task['task_id'])
            assert reread['revision'] == declared['revision']
            assert not reread['startup_protocol']['execution_authorized']
            def completion_rejected(stage):
                try:
                    tasks.mutate('fixture-owner', task['task_id'], 'event', {
                        'event_id': 'premature-' + stage, 'status': 'completed', 'summary': 'Only startup'})
                except ValueError as error:
                    assert 'agent_startup_incomplete' in str(error), error
                else:
                    raise AssertionError('Startup-only task was completed: ' + stage)
            completion_rejected('unbound')
            from mino_nexus.models.agent_workflow import AgentWorkflow
            from mino_nexus.contract.agent_workflow import transition
            flow = transition(None, 'init', 'fixture-flow', {'scope': 'Offline fixture',
                'source': {'kind': 'fixture', 'reference': 'offline'}, 'source_read_id': 'fixture-read',
                'expected_units': ['C1'], 'target_matrix': [{'case_ids': ['C1'], 'app_id': 'fixture-app',
                    'platform': 'web', 'environment': 'test', 'surface': '', 'build': ''}]}, tasks.now())[0]
            with session_scope() as db:
                db.add(AgentWorkflow(owner_user_id='fixture-owner', workflow_id='fixture-flow',
                    state=flow, revision=1, updated_at=tasks.now()))
            linked = tasks.link('fixture-owner', task['task_id'], 'workflow', 'fixture-flow')
            assert linked['startup_protocol']['stage'] == 'workflow_bound'
            completion_rejected('lookup-only')
            with bound('fixture-owner', task['task_id']):
                outcome = SimpleNamespace(ok=True, status=200, args={'workflow_id': 'fixture-flow'},
                    data={'workflow_id': 'fixture-flow'}, ask='', tool_id='agent.workflow.get')
                tracked_tool(lambda: outcome, {'id': 'agent.workflow.get', 'risk': 'read'},
                    outcome.args, owner='fixture-owner')
            assert not tasks.get('fixture-owner', task['task_id'])['startup_protocol']['startup_ready']
            with bound('fixture-owner', task['task_id']):
                outcome.tool_id = 'agent.workflow.start'
                tracked_tool(lambda: outcome, {'id': 'agent.workflow.start', 'risk': 'write'},
                    outcome.args, owner='fixture-owner')
            advancing = tasks.get('fixture-owner', task['task_id'])
            assert advancing['startup_protocol']['stage'] == 'progressing'
            assert advancing['startup_protocol']['progress_receipt']['workflow_id'] == 'fixture-flow'
            assert advancing['startup_protocol']['continuation_required']
            try:
                tasks.mutate('fixture-owner', task['task_id'], 'event', {
                    'event_id': 'no-closeout', 'status': 'completed', 'summary': 'Only first action done'})
            except ValueError as error:
                assert 'report' in str(error).lower() or 'unfinished' in str(error).lower(), error
            else:
                raise AssertionError('Unfinished workflow incorrectly completed')
            # Large history is optional startup discovery, not a fatal lifecycle event.
            for index in range(80):
                tasks.create('fixture-owner', 'history-' + str(index), '界' * 400,
                    scope='界' * 1900, environment='界' * 1900,
                    activity_plan=['preparation', 'verification', 'report'])
            ids, offset = set(), 0
            while True:
                page = tasks.listing('fixture-owner', limit=100, offset=offset, detail='summary')
                assert len(json.dumps(page, ensure_ascii=False).encode()) < 42000
                for item in page['items']:
                    assert item['task_id'] not in ids
                    ids.add(item['task_id'])
                    assert item['detail_tool'] == 'agent_task_get'
                assert page['next_offset'] > offset
                if not page['has_more']:
                    break
                offset = page['next_offset']
            assert len(ids) == 81
            from mino_nexus.api.rAgentTasks import list_agent_tasks
            api_default = list_agent_tasks(limit=1, offset=0, sess={'user_id': 'fixture-owner'})
            assert api_default['data']['detail'] == 'full'
            api_summary = list_agent_tasks(limit=10, offset=0, detail='summary', sess={'user_id': 'fixture-owner'})
            assert api_summary['data']['detail'] == 'summary'
            from mino_nexus.api import rMcp
            def local_read(spec, args, **kwargs):
                data = tasks.listing('fixture-owner', limit=args.get('limit', 50),
                    offset=args.get('offset', 0), detail=args['detail'])
                return SimpleNamespace(ok=True, summary='fixture', data=data, ask='',
                    options=[], elapsed_ms=0, status=200)
            with patch.object(rMcp, 'run_tool', side_effect=local_read), \
                 patch.object(rMcp.assistant_store, 'get_profile', return_value={}), \
                 patch.object(rMcp.assistant_store, 'save_turn'):
                full = rMcp._call('fixture-owner', 'agent_task_list', {'limit': 100, 'detail': 'full'})
                body = json.loads(full['content'][0]['text'])
                assert body['code'] == 'response_too_large' and body['retryable'] and body['operation_ok']
                compact = rMcp._call('fixture-owner', 'agent_task_list', {'limit': 100})
                assert not compact['isError']
                assert len(compact['content'][0]['text'].encode()) < 65536
                missing = SimpleNamespace(ok=False, summary='missing fixture', data={}, ask='', options=[], elapsed_ms=0, status=404)
                with patch.object(rMcp, 'run_tool', return_value=missing):
                    failed = rMcp._call('fixture-owner', 'agent_task_get', {'task_id': 'missing-old-candidate'})
                failure = json.loads(failed['content'][0]['text'])
                assert failure['code'] == 'not_found' and '当前必需task_id' in failure['hint']
            try:
                tasks.get('fixture-owner', 'missing-old-candidate')
            except ValueError:
                pass
            else:
                raise AssertionError('Missing old candidate unexpectedly found')
            assert tasks.get('fixture-owner', task['task_id'])['reported_status'] == 'running'
            design = tasks.create('fixture-owner', 'fixture-design', 'Design only closeout',
                activity_plan=['analysis', 'case_design'])
            try:
                tasks.mutate('fixture-owner', design['task_id'], 'event', {
                    'event_id': 'design-no-baseline', 'status': 'completed', 'summary': 'Design complete'})
            except ValueError as error:
                assert str(error) == 'Published design baseline required before completing design task', error
            else:
                raise AssertionError('Design-only completion skipped the published baseline contract')
            internal = tasks.create('fixture-owner', 'fixture-diagnostic', 'Diagnostic call', source='tool_call')
            assert not internal['startup_protocol']['required']
            assert not internal['startup_protocol']['continue_in_same_turn']
            assert internal['startup_protocol']['next_tool'] is None
            for status in ('paused', 'waiting_user', 'failed', 'cancelled'):
                current = tasks.create('fixture-owner', 'fixture-' + status, 'Offline ' + status,
                    activity_plan=['preparation', 'verification', 'report'])
                checkpoint = tasks.mutate('fixture-owner', current['task_id'], 'event', {
                    'event_id': 'checkpoint-' + status, 'status': status,
                    'summary': 'Fixture dependency unavailable', 'next_action': 'Wait for resolution'})
                assert not checkpoint['startup_protocol']['continue_in_same_turn']
                assert checkpoint['startup_protocol']['next_tool'] is None
                assert not checkpoint['startup_protocol']['execution_authorized']
        print('PASS: same-turn nonterminal protocol; exact task/link; unchanged delivery admission; '
              'announcement does not bind workflow/complete task; read-only revision unchanged; '
              'diagnostics/checkpoints do not request continuation; actual progression and closeout gates; '
              'bounded summary pagination across 81 tasks; large-read recovery and missing history do not stop current task; '
              'production catalog parsed.')
        print('No cloud, UI, device, business case execution or visible-client-delivery claim.')


if __name__ == '__main__':
    main()
