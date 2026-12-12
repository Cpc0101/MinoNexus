#!/usr/bin/env python3
"""Disposable task-board admission and read-model integration smoke."""
import json
import os
import sys
import tempfile
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-board-contract-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        from mino_nexus.assistant import agent_tasks as tasks
        from mino_nexus.assistant.agent_task_runtime import tracked_mcp
        from mino_nexus.contract.agent_workflow import transition
        from mino_nexus.models.agent_workflow import AgentWorkflow
        from mino_nexus.api.rMcp import _task_schema
        calls = []

        @tracked_mcp
        def execute(uid, name, args):
            calls.append((uid, name, args))
            return {'content': [{'type': 'text', 'text': '{"ok":true}'}]}

        def rejected(args, reason, tool_name='debug_case_execute'):
            previous = len(calls)
            result = execute('fixture-owner', tool_name, args)
            assert result['isError']
            assert json.loads(result['content'][0]['text'])['reason_code'] == reason
            assert len(calls) == previous, 'admission must precede side effects'

        with patch('mino_nexus.assistant.assistant_reports.configuration', return_value={'effective_url': 'https://fixture.invalid', 'source': 'fixture'}):
            # Tier 1: unattached debug_case_execute runs directly without creating a task board.
            tier1 = execute('fixture-owner', 'debug_case_execute', {})
            assert not tier1.get('isError') and len(calls) == 1
            assert tasks.listing('fixture-owner', view_kind='all')['total'] == 0
            # Tier 2: formal case_run without agent_task_id is still rejected.
            rejected({}, 'agent_task_binding_required', tool_name='case_run')
            task = tasks.create('fixture-owner', 'business', 'Fixture scope', scope='Requirement A', environment='pre', include_readiness=True)
            assert task['requires_visible_startup'] is False
            assert task['readiness']['section'] == 'readiness' and task['readiness']['owner_scoped'] is True
            assert task['presentation']['activities'] == []
            design = tasks.create('plan-owner', 'design-only', 'Design only',
                                  activity_plan=['analysis', 'case_design'])
            assert [a['phase'] for a in design['presentation']['activities']] == ['analysis', 'case_design']
            assert not design['presentation']['phase']
            run_only = tasks.create('plan-owner', 'run-only', 'Existing assets',
                                    activity_plan=['preparation', 'verification', 'report'])
            assert [a['phase'] for a in run_only['presentation']['activities']] == ['preparation', 'verification', 'report']
            startup = tasks.create('plan-owner', 'execute-startup', 'Execute startup', intent='execute_only',
                                   activity_plan=['preparation', 'verification', 'report'])
            assert '准备环境与数据（待开始）' in startup['startup_message'], startup
            assert '核对已锁定工作流与首条用例的执行绑定' in startup['startup_message'], startup
            assert not startup['phase'] and not startup['current_action'], startup
            if startup['board_url']:
                confirmed = tasks.mutate('plan-owner', 'execute-startup', 'event', {
                    'event_id': 'startup', 'startup_delivered': True, 'summary': '看板 ' + startup['board_url']})
                assert confirmed['startup_delivered'] and not confirmed['current_action'], confirmed
            try:
                tasks.mutate('plan-owner', 'run-only', 'event',
                             {'event_id': 'outside-plan', 'summary': 'Out of scope', 'phase': 'analysis'})
            except ValueError:
                pass
            else:
                raise AssertionError('Out-of-plan activity accepted')
            try:
                tasks.create('plan-owner', 'bad-intent', 'Bad intent', intent='execute_only',
                             activity_plan=['analysis', 'verification'])
            except ValueError as exc:
                assert 'execute_only_scope' in str(exc), exc
            else:
                raise AssertionError('execute_only accepted a design activity plan')
            legacy = tasks.create('plan-owner', 'legacy-exec', 'Legacy design plan',
                                  activity_plan=['analysis', 'authoring', 'preparation',
                                                 'verification', 'report'])
            assert 'analysis' in [a['phase'] for a in legacy['presentation']['activities']]
            upgraded = tasks.create('plan-owner', 'legacy-exec', 'Legacy design plan',
                                    intent='execute_only')
            assert [a['phase'] for a in upgraded['presentation']['activities']] == \
                ['preparation', 'verification', 'report'], upgraded['presentation']
            tasks.create('plan-owner', 'legacy-narrow', 'Legacy design plan',
                         activity_plan=['analysis', 'preparation', 'verification', 'report'])
            tasks.mutate('plan-owner', 'legacy-narrow', 'event',
                         {'event_id': 're-read', 'summary': 'Re-read the source sheet',
                          'phase': 'analysis', 'next_action': 'Read the wiki cells'})
            narrowed = tasks.create('plan-owner', 'legacy-narrow', 'Legacy design plan',
                                    intent='execute_only',
                                    activity_plan=['preparation', 'verification', 'report'])
            assert narrowed['activity_plan'] == ['preparation', 'verification', 'report'], narrowed
            assert [a['phase'] for a in narrowed['presentation']['activities']] == \
                ['preparation', 'verification', 'report'], narrowed['presentation']
            assert narrowed['presentation']['phase'] == 'preparation', narrowed['presentation']
            assert narrowed['presentation']['action'] == '尚未收到业务进度上报', narrowed['presentation']
            assert narrowed['presentation']['next_action'] == '下一步尚未上报', narrowed['presentation']
            tasks.create('plan-owner', 'legacy-conflict', 'Legacy design plan',
                         activity_plan=['analysis', 'preparation', 'verification', 'report'])
            try:
                tasks.create('plan-owner', 'legacy-conflict', 'Legacy design plan',
                             intent='execute_only',
                             activity_plan=['preparation', 'verification'])
            except ValueError as exc:
                assert 'plan differs' in str(exc), exc
            else:
                raise AssertionError('execute_only narrowing beyond dropped design stages accepted')
            class _Flow:
                def __init__(self, state):
                    self.state = state
                    self.owner_user_id = 'plan-owner'

            class _EmptyQuery:
                def filter_by(self, **kwargs):
                    return self
                def filter(self, *args):
                    return self
                def all(self):
                    return []

            class _FlowDB:
                def query(self, *args):
                    return _EmptyQuery()
                def get(self, model, key):
                    return _Flow({'workflow_id': 'sealed', 'expected_units': ['U1'], 'units': ['U1'], 'source_read_id': 'read',
                                  'attempts': [], 'resolutions': [], 'stage_budget': 3}) \
                        if model.__name__ == 'AgentWorkflow' else None

            class _DeclaredRow:
                owner_user_id = 'plan-owner'
                state = {'title': 'Legacy', 'scope': 'S', 'environment': 'test',
                         'intent': 'execute_only', 'phase': 'analysis',
                         'activity_plan': ['preparation', 'verification', 'report'],
                         'activity_dependencies': None, 'next_action': 'Read the wiki cells',
                         'current_action': 'Reading the wiki cells',
                         'status': 'running', 'activity_progress': {}, 'questions': [],
                         'links': [{'kind': 'workflow', 'id': 'sealed'}]}

            from mino_nexus.assistant.agent_task_projection import project as project_task
            import mino_nexus.assistant.agent_task_projection as projection_module
            flow_summary = {'scope': 'S', 'source_status': 'locked', 'coverage': {}, 'units': [],
                            'attempts': [], 'help_requests': [], 'draft_actions': [],
                            'findings': [], 'dependencies': [], 'closeout': '',
                            'delivery_status': 'in_progress', 'recovery': None, 'delivery_blocked': False}
            with patch.object(projection_module, 'summary', return_value=flow_summary):
                projected = project_task(_FlowDB(), _DeclaredRow())
            assert projected['phase'] == 'preparation', projected
            assert projected['action'] == '尚未收到业务进度上报', projected
            assert projected['next_action'] == '下一步尚未上报', projected
            assert [a['phase'] for a in projected['activities']] == \
                ['preparation', 'verification', 'report'], projected['activities']
            from types import SimpleNamespace
            running = SimpleNamespace(owner_user_id='plan-owner', state={**_DeclaredRow.state,
                'phase': 'preparation', 'links': [{'kind': 'execution', 'id': 'run'}]})
            run_db = SimpleNamespace(get=lambda *_: SimpleNamespace(owner_user_id='plan-owner', payload={}))
            debug_case = {'case_id': 'debug', 'session_id': 'debug-session', 'step': ''}
            formal_case = {'case_id': 'C1', 'session_id': 'formal-session', 'step': 'Check result'}
            with patch.object(projection_module, 'receipts', return_value={
                    'active_cases': [debug_case], 'debug_sessions': [debug_case]}):
                projected = project_task(run_db, running)
                assert projected['phase'] == 'preparation' and '非正式执行' in projected['action'], projected
            with patch.object(projection_module, 'receipts', return_value={
                    'active_cases': [debug_case, formal_case], 'debug_sessions': [debug_case]}):
                projected = project_task(run_db, running)
                assert projected['phase'] == 'verification' and projected['action'] == 'C1：Check result', projected
            for bad in ({'event_id': 'design', 'summary': 'Re-read', 'phase': 'analysis'},
                        {'event_id': 'replan', 'summary': 'Replan',
                         'activity_plan': ['analysis', 'verification']}):
                try:
                    tasks.mutate('plan-owner', 'legacy-exec', 'event', bad)
                except ValueError as exc:
                    assert 'execute_only_scope' in str(exc), exc
                else:
                    raise AssertionError('execute_only accepted design mutation %r' % (bad,))
            assert tasks.mutate('plan-owner', 'legacy-exec', 'event', {
                'event_id': 'run-locked', 'summary': 'Run locked cases',
                'phase': 'preparation'})['presentation']['phase'] == 'preparation'
            tasks.create('plan-owner', 'graph', 'Parallel preparation',
                         activity_plan=['authoring', 'preparation', 'verification'],
                         activity_dependencies={'verification': ['authoring', 'preparation']})
            def stage(phase, status):
                return tasks.mutate('plan-owner', 'graph', 'event',
                    {'event_id': phase + ':' + status, 'summary': phase, 'phase': phase, 'activity_status': status})
            stage('authoring', 'running')
            parallel = stage('preparation', 'running')
            assert [a['status'] for a in parallel['presentation']['activities']] == ['running', 'running', 'pending']
            stage('authoring', 'completed')
            try:
                stage('verification', 'running')
            except ValueError as exc:
                assert str(exc) == 'Activity dependencies not completed'
            else:
                raise AssertionError('Dependent activity started early')
            stage('preparation', 'completed')
            assert stage('verification', 'running')['presentation']['activities'][-1]['status'] == 'running'
            # No longer blocked by agent_task_startup_required; bound debug still enforces locked workflow.
            rejected({'agent_task_id': 'business'}, 'case_source_not_locked')
            rejected({'agent_task_id': 'other-owner-task'}, 'agent_task_binding_invalid')
            try:
                tasks.mutate('fixture-owner', 'business', 'event', {'event_id': 'bad', 'summary': 'no URL', 'startup_delivered': True})
            except ValueError:
                pass
            else:
                raise AssertionError('Missing announcement URL accepted')
            tasks.mutate('fixture-owner', 'business', 'event', {'event_id': 'announce', 'summary': 'Published ' + task['board_url'], 'startup_delivered': True, 'phase': 'case_design', 'next_action': 'Publish source cases'})
            state, _ = transition(None, 'bootstrap', 'draft', {'scope': 'Requirement A', 'project_id': 'fixture-project'}, tasks.now())
            with session_scope() as db:
                db.add(AgentWorkflow(owner_user_id='fixture-owner', workflow_id='draft', state=state, revision=0, updated_at=tasks.now()))
                from mino_nexus.models.agent_task import AgentTask
                row = db.get(AgentTask, ('fixture-owner', 'business'))
                row.state = {**row.state, 'links': [{'kind': 'workflow', 'id': 'draft'}]}
            rejected({'agent_task_id': 'business'}, 'case_source_not_locked')
            assert tasks.get('fixture-owner', 'business')['presentation']['phase'] == 'case_design'
            locked, _ = transition(None, 'init', 'draft', {'scope': 'Requirement A', 'source_read_id': 'fixture-read', 'source': {'kind': 'fixture', 'reference': 'offline'}, 'expected_units': ['A'], 'target_matrix': [{'case_ids': ['A'], 'app_id': 'fixture-app', 'platform': 'web', 'environment': 'pre', 'surface': 'fixture-channel', 'build': 'fixture-build'}]}, tasks.now())
            with session_scope() as db:
                row = db.get(AgentWorkflow, ('fixture-owner', 'draft'))
                row.state = locked
            accepted = execute('fixture-owner', 'debug_case_execute', {'agent_task_id': 'business'})
            assert not accepted.get('isError') and calls[-1][2] == {}
            from mino_nexus.assistant.agent_tasks import GRACE_SECONDS
            from mino_nexus.contract.workflow_results import TARGET_KEYS
            from mino_nexus.models.agent_task import AgentTask
            assert GRACE_SECONDS == {'running': 600, 'waiting_tool': 90}, GRACE_SECONDS
            implemented, gate = transition(locked, 'start', 'wf', {
                'attempt_id': 'fixture-author', 'unit': 'A', 'stage': 'authoring',
                'action': 'Implement frozen fixture case'}, tasks.now())
            assert gate['allowed'] is True
            implemented, _ = transition(implemented, 'finish', 'wf', {
                'attempt_id': 'fixture-author', 'outcome': 'complete',
                'evidence': ['fixture-script']}, tasks.now())
            implemented['execution_receipts'] = {'A': [{
                'unit': 'A', 'implemented': True, 'inputs_hash': '',
                'target': {key: implemented['target_matrix'][0][key] for key in TARGET_KEYS}}]}
            with session_scope() as db:
                db.add(AgentWorkflow(owner_user_id='routing-owner', workflow_id='wf', state=implemented,
                                     revision=0, updated_at=tasks.now()))
            from mino_nexus.contract.agent_workflow import pending_impact_units
            impact = {'created_at': '2026-12-01T00:00:00Z', 'affected_units': ['A']}
            assert pending_impact_units({'testing_impacts': [impact], 'attempts': []}) == {'A'}
            repaired_impact = {'testing_impacts': [impact], 'attempts': [
                {'unit': 'A', 'stage': 'authoring', 'outcome': 'complete', 'finished_at': '2026-12-01T00:01:00Z'}]}
            assert pending_impact_units(repaired_impact) == set()
            reopened = {**repaired_impact, 'testing_impacts': [impact, {**impact, 'created_at': '2026-12-01T00:02:00Z'}]}
            assert pending_impact_units(reopened) == {'A'}
            tasks.create('routing-owner', 'empty-progress', 'Dependency completion fixture',
                         source='nexus_agent', activity_plan=['preparation', 'verification'],
                         activity_dependencies={'verification': ['preparation']})
            try:
                tasks.mutate('routing-owner', 'empty-progress', 'event',
                             {'event_id': 'early-completion', 'summary': 'Completed without activity receipts', 'status': 'completed'})
            except ValueError as exc:
                assert str(exc) == 'Activity plan is not completed'
            else:
                raise AssertionError('Empty activity progress bypassed completion gate')
            active_design, _ = transition(locked, 'start', 'active-design', {
                'attempt_id': 'write-active', 'unit': 'A', 'stage': 'authoring', 'action': 'Implement locked case'}, tasks.now())
            tasks.create('routing-owner', 'active-design', 'Authoring fixture')
            with session_scope() as db:
                db.add(AgentWorkflow(owner_user_id='routing-owner', workflow_id='active-design', state=active_design,
                                     revision=0, updated_at=tasks.now()))
                task_row = db.get(AgentTask, ('routing-owner', 'active-design'))
                task_row.state = {**task_row.state, 'links': [{'kind': 'workflow', 'id': 'active-design'}]}
            design_event = {'event_id': 'writing', 'summary': 'Writing script', 'phase': 'authoring'}
            writing = tasks.mutate('routing-owner', 'active-design', 'event', design_event)
            assert writing['presentation']['phase'] == 'authoring'
            assert 'authoring' in [a['phase'] for a in writing['presentation']['activities']]
            completed_design, _ = transition(active_design, 'finish', 'active-design', {
                'attempt_id': 'write-active', 'outcome': 'complete', 'evidence': ['fixture-script']}, tasks.now())
            with session_scope() as db:
                db.get(AgentWorkflow, ('routing-owner', 'active-design')).state = completed_design
            repeated = tasks.mutate('routing-owner', 'active-design', 'event', design_event)
            assert repeated['presentation']['phase'] == 'verification', repeated['presentation']
            assert 'authoring' not in [a['phase'] for a in repeated['presentation']['activities']]
            gate_state, gate = transition(implemented, 'start', 'wf', {
                'attempt_id': 'gate', 'unit': 'A', 'stage': 'analysis', 'action': 're-read requirement'}, tasks.now())
            assert gate['allowed'] is False and gate['reason'] == 'design_not_required', gate
            assert gate['next'] == 'case_run', gate
            tasks.create('routing-owner', 'implemented', 'Sealed implemented workflow')
            with session_scope() as db:
                row = db.get(AgentTask, ('routing-owner', 'implemented'))
                row.state = {**row.state, 'links': [{'kind': 'workflow', 'id': 'wf'}],
                             'activity_plan': ['analysis', 'case_design', 'authoring',
                                               'preparation', 'verification', 'report']}
            declared_plan = tasks.get('routing-owner', 'implemented')['presentation']
            assert [a['phase'] for a in declared_plan['activities']] == ['preparation', 'verification', 'report'], declared_plan
            assert not declared_plan['activities'][0].get('derived'), declared_plan
            for stale_phase in ('analysis', 'authoring', 'case_design'):
                with session_scope() as db:
                    row = db.get(AgentTask, ('routing-owner', 'implemented'))
                    row.state = {**row.state, 'phase': stale_phase, 'current_action': 'stale design report'}
                shown = tasks.get('routing-owner', 'implemented')['presentation']
                phases = [a['phase'] for a in shown['activities']]
                assert shown['phase'] in phases, (stale_phase, shown)
                assert shown['phase'] not in {'analysis', 'case_design', 'authoring'}, (stale_phase, shown)
            from mino_nexus.assistant.agent_task_projection import _derived_activities
            sealed_no_plan = {'expected_units': ['A'], 'source_read_id': 'fixture-read', 'attempts': []}
            run_sequence = _derived_activities(sealed_no_plan, {'verification_missing': ['A'], 'next_actions': []})
            assert run_sequence == ['preparation', 'verification', 'report'], run_sequence
            author_sequence = _derived_activities(sealed_no_plan, {'missing': ['A'], 'verification_missing': ['A'], 'next_actions': []})
            assert author_sequence == ['authoring', 'preparation', 'verification', 'report'], author_sequence
            try:
                tasks.mutate('routing-owner', 'implemented', 'event',
                             {'event_id': 'analysis', 'summary': 'Re-read requirement', 'phase': 'analysis'})
            except ValueError as exc:
                assert str(exc).startswith('design_not_required'), exc
            else:
                raise AssertionError('Analysis accepted for a sealed, fully implemented workflow')
            rerun = tasks.mutate('routing-owner', 'implemented', 'event',
                                 {'event_id': 'run', 'summary': 'Run locked cases', 'phase': 'verification'})
            assert rerun['presentation']['phase'] == 'verification'
            tasks.mutate('plan-owner', 'run-only', 'event',
                         {'event_id': 'prep-start', 'summary': 'Prepare', 'phase': 'preparation', 'activity_status': 'running'})
            try:
                tasks.mutate('plan-owner', 'run-only', 'event',
                             {'event_id': 'verify-early', 'summary': 'Verify', 'phase': 'verification', 'activity_status': 'running'})
            except ValueError as exc:
                assert str(exc) == 'Activity dependencies not completed', exc
            else:
                raise AssertionError('Sequential activity dependencies were not enforced')
            tasks.mutate('plan-owner', 'run-only', 'event',
                         {'event_id': 'prep-done', 'summary': 'Prepared', 'phase': 'preparation', 'activity_status': 'completed'})
            sequential = tasks.mutate('plan-owner', 'run-only', 'event',
                                      {'event_id': 'verify-start', 'summary': 'Verify', 'phase': 'verification', 'activity_status': 'running'})
            assert [a['status'] for a in sequential['presentation']['activities']] == ['completed', 'running', 'pending']
            # Phase-only clients report a start, not completed prerequisites.
            phases = ['analysis', 'case_design', 'report']
            fresh = tasks.create('state-owner', 'phase-only', 'Phase only', activity_plan=phases)
            assert fresh['lifecycle_status'] == 'running' and fresh['runtime_status'] == 'running'
            assert [a['status'] for a in fresh['presentation']['activities']] == ['pending'] * 3
            first_args = {'event_id': 'first', 'summary': 'Read requirements', 'phase': 'analysis'}
            first = tasks.mutate('state-owner', 'phase-only', 'event', first_args)
            assert first['activity_progress'] == {'analysis': 'running'}
            assert tasks.mutate('state-owner', 'phase-only', 'event', first_args)['revision'] == first['revision']
            later_args = {'event_id': 'later', 'summary': 'Draft cases', 'phase': 'case_design'}
            later = tasks.mutate('state-owner', 'phase-only', 'event', later_args)
            assert later['activity_progress'] == {'analysis': 'running'}, later
            assert [a['phase'] for a in later['presentation']['activities']] == phases
            assert later['presentation']['activities'][1]['status'] == 'running'
            assert later['presentation']['activities'][1]['status_source'] == 'phase_report'
            assert later['presentation']['activities'][0]['status'] != 'completed'
            assert tasks.mutate('state-owner', 'phase-only', 'event', later_args)['revision'] == later['revision']
            try:
                tasks.mutate('state-owner', 'phase-only', 'event', {
                    'event_id': 'blocked', 'summary': 'Start cases', 'phase': 'case_design', 'activity_status': 'running'})
            except ValueError as exc:
                assert str(exc) == 'Activity dependencies not completed'
            else:
                raise AssertionError('Observed phase bypassed authoritative dependency gate')
            tasks.mutate('state-owner', 'phase-only', 'event', {
                'event_id': 'first-done', 'summary': 'Requirements reviewed', 'phase': 'analysis', 'activity_status': 'completed'})
            eligible = tasks.mutate('state-owner', 'phase-only', 'event', {
                'event_id': 'eligible', 'summary': 'Draft cases', 'phase': 'case_design'})
            assert eligible['activity_progress'] == {'analysis': 'completed', 'case_design': 'running'}
            # Legacy observations remain read-only and never manufacture a ledger.
            with session_scope() as db:
                row = db.get(AgentTask, ('state-owner', 'phase-only'))
                row.state = {**row.state, 'activity_progress': {}}
            legacy_phase = tasks.get('state-owner', 'phase-only')
            assert legacy_phase['activity_progress'] == {} and legacy_phase['presentation']['activities'][1]['status'] == 'running'
            assert legacy_phase['presentation']['activities'][0]['status'] == 'pending'
            with patch.object(projection_module, 'summary', return_value={**flow_summary,
                    'attempts': [{'unit': 'U1', 'stage': 'authoring', 'action': 'Write U1', 'outcome': ''}]}):
                observed_row = SimpleNamespace(owner_user_id='plan-owner', state={**_DeclaredRow.state,
                    'intent': 'full', 'activity_plan': ['preparation', 'authoring', 'verification', 'report'],
                    'phase': '', 'current_action': '', 'next_action': ''})
                observed_flow = _FlowDB().get(AgentWorkflow, None)
                observed_flow.state['attempts'] = [{'unit': 'U1', 'stage': 'authoring', 'action': 'Write U1', 'outcome': ''}]
                observed_db = SimpleNamespace(get=lambda model, key: observed_flow if model is AgentWorkflow else None, query=lambda *_: _EmptyQuery())
                observed = project_task(observed_db, observed_row)
                assert observed['activities'][1]['status_source'] == 'workflow_attempt', observed
                assert observed['activities'][0]['status'] == 'pending', observed
                assert not observed_row.state['activity_progress']
            assert all(a['status'] == 'pending' for a in startup['presentation']['activities'])
            tasks.create('state-owner', 'completion-fence', 'Activity completion fence',
                         source='tool_call', activity_plan=['preparation'])
            started = tasks.mutate('state-owner', 'completion-fence', 'event', {
                'event_id': 'prepare', 'summary': 'Prepare', 'phase': 'preparation'})
            try:
                tasks.mutate('state-owner', 'completion-fence', 'event', {
                    'event_id': 'early-end', 'summary': 'End', 'status': 'completed'})
            except ValueError as exc:
                assert str(exc) == 'Activity plan is not completed', exc
            else:
                raise AssertionError('Incomplete activity plan completed without a workflow gate')
            assert tasks.get('state-owner', 'completion-fence')['revision'] == started['revision']
            finished = tasks.mutate('state-owner', 'completion-fence', 'event', {
                'event_id': 'prepared', 'summary': 'Prepared', 'phase': 'preparation',
                'activity_status': 'completed', 'status': 'completed'})
            assert finished['activity_progress'] == {'preparation': 'completed'}
            assert finished['lifecycle_status'] == 'ended' and finished['task_outcome'] == 'completed'
            # Runtime waits, questions and tool callbacks cannot pause or end a task.
            tasks.create('state-owner', 'legacy-receipt', 'Legacy receipt', activity_plan=['preparation', 'verification'])
            legacy_args = {'event_id': 'started', 'summary': 'Prepare', 'phase': 'preparation', 'activity_status': 'running'}
            original = tasks.mutate('state-owner', 'legacy-receipt', 'event', legacy_args)
            from mino_nexus.models.agent_task import AgentTaskEvent
            with session_scope() as db:
                receipt = db.query(AgentTaskEvent).filter_by(owner_user_id='state-owner', task_id='legacy-receipt', event_id='started').one()
                receipt.payload = {**receipt.payload, 'activity_dependencies': original['activity_dependencies']}
            assert tasks.mutate('state-owner', 'legacy-receipt', 'event', legacy_args)['revision'] == original['revision']
            tasks.create('state-owner', 'states', 'Lifecycle fixture')
            for runtime in ('running', 'waiting_tool', 'waiting_user'):
                state_view = tasks.mutate('state-owner', 'states', 'event', {
                    'event_id': runtime, 'summary': runtime, 'status': runtime})
                assert state_view['lifecycle_status'] == 'running' and not state_view['task_outcome']
            assert state_view['status'] == 'waiting_agent' and state_view['runtime_status'] == 'waiting_agent'
            assert state_view['resume_required']
            paused = tasks.mutate('state-owner', 'states', 'event', {'event_id': 'pause', 'summary': 'Pause', 'status': 'paused'})
            assert paused['lifecycle_status'] == paused['runtime_status'] == 'paused'
            tasks.tool_begin('state-owner', 'states', 'paused-read', 'resource.env.get', 'Read', allow_paused=True)
            tasks.mutate('state-owner', 'states', 'question', {'event_id': 'ask', 'question_id': 'q', 'question': 'Endpoint?'})
            tasks.mutate('state-owner', 'states', 'answer', {'event_id': 'answer', 'question_id': 'q', 'answer': 'Fixture'})
            tasks.mutate('state-owner', 'states', 'acknowledge', {'event_id': 'ack', 'question_id': 'q'})
            tasks.mutate('state-owner', 'states', 'event', {'event_id': 'wait-paused', 'summary': 'Wait', 'status': 'waiting_tool'})
            tasks.tool_end('state-owner', 'states', 'paused-read', 'resource.env.get', True, 1)
            still_paused = tasks.mutate('state-owner', 'states', 'event', {'event_id': 'note-paused', 'summary': 'Note'})
            assert still_paused['status'] == still_paused['lifecycle_status'] == 'paused'
            late = tasks.mutate('state-owner', 'states', 'event', {
                'event_id': 'late-running', 'summary': 'Late running update', 'status': 'running',
                'expected_revision': still_paused['revision']})
            assert late['status'] == late['lifecycle_status'] == 'paused'
            resume = {'event_id': 'resume', 'summary': 'Resume', 'status': 'running'}
            try:
                tasks.mutate('state-owner', 'states', 'resume', {**resume, 'expected_revision': still_paused['revision']})
            except ValueError as exc:
                assert str(exc) == 'agent_task_revision_conflict', exc
            else:
                raise AssertionError('Stale revision resumed a paused task')
            resumed = tasks.mutate('state-owner', 'states', 'resume', {**resume, 'expected_revision': late['revision']})
            assert resumed['status'] == resumed['lifecycle_status'] == 'running'
            repeated = tasks.mutate('state-owner', 'states', 'resume', {**resume, 'expected_revision': late['revision']})
            assert repeated['revision'] == resumed['revision']
            # Full admission of normal calls still leaves two slots for a linked original stop.
            from mino_nexus.models.scout_record import ScoutRecord
            with session_scope() as db:
                db.add(ScoutRecord(session_id="debug-seat", attempt_id="attempt-seat", task_id="run-seat",
                    owner_user_id="state-owner", node_id="local", case_id="C", sn="fixture", updated_at=tasks.now()))
            tasks.link('state-owner', 'states', 'debug', 'debug-seat')
            for n in range(64):
                tasks.tool_begin('state-owner', 'states', f'active-{n}', 'fixture.read', 'Read')
            tasks.mutate('state-owner', 'states', 'event', {'event_id':'saturated-pause', 'status':'paused', 'summary':'Pause'})
            for op, args, expected in (
                ('debug.case.cancel', {'session_id':'not-linked'}, 'agent_task_stop_target_not_bound'),
                ('debug.case.close', {'session_id':'debug-seat','review_unknown':True}, 'agent_task_paused'),
                ('fixture.read', {}, 'Agent active call limit reached'),
            ):
                try:
                    tasks.tool_begin('state-owner','states','refused',op,'Refused',args=args,allow_paused=op=='fixture.read')
                except ValueError as exc:
                    assert str(exc) == expected, exc
                else:
                    raise AssertionError(op)
            for n, op in enumerate(('debug.case.cancel', 'debug.case.close')):
                tasks.tool_begin('state-owner','states',f'stop-{n}',op,'Stop',args={'session_id':'debug-seat'})
            try:
                tasks.tool_begin('state-owner','states','extra','debug.case.cancel','Stop',args={'session_id':'debug-seat'})
            except ValueError as exc:
                assert str(exc) == 'Agent active call limit reached', exc
            else:
                raise AssertionError('unbounded cancellation reserve')
            for outcome in ('completed', 'failed', 'cancelled'):
                tasks.create('state-owner', outcome, outcome)
                args = {'event_id': 'end', 'summary': outcome, 'status': outcome}
                terminal = tasks.mutate('state-owner', outcome, 'event', args)
                assert terminal['lifecycle_status'] == terminal['runtime_status'] == 'ended'
                assert terminal['task_outcome'] == outcome and not terminal['resume_required']
                assert tasks.mutate('state-owner', outcome, 'event', args)['revision'] == terminal['revision']
                assert tasks.mutate('state-owner', outcome, 'heartbeat', {})['lifecycle_status'] == 'ended'
            from mino_nexus.contract.agent_task_policy import lifecycle
            assert lifecycle({'status': 'waiting_tool', 'started_at': 'legacy'}) == 'running'
            assert lifecycle({'status': 'waiting_user', 'started_at': 'legacy'}) == 'running'
            assert lifecycle({'status': 'paused', 'started_at': 'legacy'}) == 'paused'
            assert lifecycle({'status': 'running', 'lifecycle_status': 'not_started'}) == 'not_started'
            compact_states = tasks.listing('state-owner', detail='summary')['items']
            assert all({'lifecycle_status', 'runtime_status', 'task_outcome'} <= item.keys() for item in compact_states)
            tasks.create('routing-owner', 'liveness', 'Liveness fixture')

            def rebase(age_sec, status):
                with session_scope() as db:
                    row = db.get(AgentTask, ('routing-owner', 'liveness'))
                    row.state = {**row.state, 'status': status,
                                 'last_heartbeat_at': (datetime.now(timezone.utc) - timedelta(seconds=age_sec))
                                 .isoformat().replace('+00:00', 'Z')}
                return tasks.get('routing-owner', 'liveness')
            long_running = rebase(599, 'running')
            assert long_running['liveness'] == 'active' and long_running['status'] == 'running', long_running
            assert long_running['heartbeat_grace_sec'] == 600
            stale = rebase(601, 'waiting_tool')
            assert stale['liveness'] == 'stale' and stale['status'] == 'unknown', stale
            assert stale['reported_status'] == 'waiting_tool' and stale['heartbeat_state'] == 'stale'
            tool_running = rebase(60, 'waiting_tool')
            assert tool_running['liveness'] == 'active' and tool_running['status'] == 'waiting_tool', tool_running
            # A live Nexus call keeps pulsing independently of the external client.
            # A retained start receipt alone must not suppress stale detection.
            tasks.tool_begin('routing-owner', 'liveness', 'long-call', 'debug.case.execute', 'Long device call')
            long_call = rebase(1800, 'waiting_tool')
            assert long_call['liveness'] == 'stale' and long_call['status'] == 'unknown', long_call
            assert long_call['in_flight_tools'] == [] and long_call['unconfirmed_tools'] == ['debug.case.execute'], long_call
            assert long_call['resume_required'] and 'long-call' in long_call['active_calls'], long_call
            assert long_call['lifecycle_status'] == 'running' and long_call['runtime_status'] == 'waiting_agent'
            assert not long_call['startup_protocol']['continuation_required']
            assert not long_call['startup_protocol']['continue_in_same_turn']
            tasks.mutate('routing-owner', 'liveness', 'heartbeat', {})
            pulsing = tasks.get('routing-owner', 'liveness')
            assert pulsing['liveness'] == 'active' and pulsing['in_flight_tools'] == ['debug.case.execute'], pulsing
            assert pulsing['unconfirmed_tools'] == [], pulsing
            for began in ('garbage', '', (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()):
                assert not tasks._call_open({'started_at': began}, datetime.now(timezone.utc))
            tasks.tool_end('routing-owner', 'liveness', 'long-call', 'debug.case.execute', True, 1800000)
            after_call = rebase(1800, 'waiting_tool')
            assert after_call['liveness'] == 'stale' and after_call['in_flight_tools'] == [], after_call
            # A crashed client can leave an open call behind; the ceiling must end
            # that trust instead of hiding the task as active forever.
            with session_scope() as db:
                row = db.get(AgentTask, ('routing-owner', 'liveness'))
                row.state = {**row.state, 'status': 'waiting_tool',
                             'active_calls': {'ghost': {'tool': 'debug.case.execute',
                                                        'started_at': (datetime.now(timezone.utc) - timedelta(seconds=tasks.IN_FLIGHT_CEILING_SECONDS + 60))
                                                        .isoformat().replace('+00:00', 'Z'),
                                                        'return_status': 'waiting_tool'}}}
            ghost = rebase(7200, 'waiting_tool')
            assert ghost['liveness'] == 'stale' and ghost['in_flight_tools'] == [], ghost
            assert ghost['unconfirmed_tools'] == ['debug.case.execute'] and 'ghost' in ghost['active_calls'], ghost
            with session_scope() as db:
                row = db.get(AgentTask, ('routing-owner', 'liveness'))
                row.state = {**row.state, 'active_calls': {}}
            tasks.create('routing-owner', 'heartbeat', 'Heartbeat recovery fixture')
            heartbeat_calls = {'attempts': 0, 'ok': 0}
            real_heartbeat = tasks.touch_heartbeat

            def flaky(owner, task_id, *, db):
                heartbeat_calls['attempts'] += 1
                if heartbeat_calls['attempts'] == 1:
                    raise RuntimeError('transient heartbeat write failure')
                heartbeat_calls['ok'] += 1
                return real_heartbeat(owner, task_id, db=db)

            import logging
            from mino_nexus.assistant.agent_task_runtime import bound
            logger = logging.getLogger('mino_nexus.assistant.agent_task_runtime')
            previous_level = logger.level
            logger.setLevel(logging.CRITICAL)
            try:
                with patch.object(tasks, 'touch_heartbeat', flaky), patch(
                        'mino_nexus.assistant.agent_task_runtime.HEARTBEAT_INTERVAL_SEC', 0.05):
                    with bound('routing-owner', 'heartbeat', heartbeat=True):
                        time.sleep(0.8)
            finally:
                logger.setLevel(previous_level)
            assert heartbeat_calls['ok'] >= 2, heartbeat_calls
            assert tasks.get('routing-owner', 'heartbeat')['status'] == 'running'
            tasks.create('other-owner', 'foreign', 'Other scope')
            rejected({'agent_task_id': 'foreign'}, 'agent_task_binding_invalid')
            tasks.create('fixture-owner', 'finished', 'Finished task')
            tasks.mutate('fixture-owner', 'finished', 'event', {'event_id': 'done', 'summary': 'Stopped before testing', 'status': 'cancelled'})
            rejected({'agent_task_id': 'finished'}, 'agent_task_binding_invalid')
            tasks.mutate('fixture-owner', 'business', 'question' , {'event_id': 'question', 'question_id': 'otp', 'question': 'Provide OTP configuration', 'missing': 'OTP', 'evidence': ['fixture has no OTP']})
            before = tasks.get('fixture-owner', 'business')['current_action']
            tasks.tool_begin('fixture-owner', 'business', 'read', 'resource.env.get', 'technical title')
            tasks.tool_end('fixture-owner', 'business', 'read', 'resource.env.get', True, 1)
            current = tasks.get('fixture-owner', 'business')
            assert current['status'] == 'waiting_user' and current['current_action'] == before
            tasks.mutate('fixture-owner', 'business', 'answer', {'event_id': 'answer', 'question_id': 'otp', 'answer': 'Fixture answer'})
            tasks.tool_begin('fixture-owner', 'business', 'read2', 'resource.env.get', 'technical title')
            tasks.tool_end('fixture-owner', 'business', 'read2', 'resource.env.get', True, 1)
            assert tasks.get('fixture-owner', 'business')['status'] == 'waiting_agent'
            result = execute('fixture-owner', 'resource_env_get', {'agent_task_id': 'business'})
            receipt = json.loads(result['content'][0]['text'])
            assert receipt['agent_task_id'] == 'business' and receipt['board_url'] == task['board_url']
            execute('fixture-owner', 'resource_env_get', {})
            assert tasks.listing('fixture-owner')['total'] == 2
            assert tasks.listing('fixture-owner', view_kind='calls')['total'] == 0
            assert tasks.listing('other-owner')['total'] == 1
            assert 'agent_task_id' in _task_schema({'id': 'case.run'})['required']
            assert 'agent_task_id' not in _task_schema({'id': 'debug.case.execute'}).get('required', [])
            for i in range(105):
                tasks.mutate('fixture-owner', 'business', 'event', {'event_id': f'e{i}', 'summary': f'Business progress {i}'})
            page = tasks.events('fixture-owner', 'business')
            assert page['has_more'] and page['items'][0]['summary'] == 'Business progress 104'
            incremental = tasks.events('fixture-owner', 'business', after_seq=page['high_watermark'])
            assert incremental['items'] == []
            tasks.create('fixture-owner', 'lifecycle', 'Message lifecycle fixture')
            tasks.mutate('fixture-owner', 'lifecycle', 'question', {'event_id': 'ask', 'question_id': 'real', 'question': 'Which endpoint is in scope?', 'missing': 'endpoint'})
            tasks.mutate('fixture-owner', 'lifecycle', 'answer', {'event_id': 'answer', 'question_id': 'real', 'answer': 'fixture endpoint'})
            tasks.mutate('fixture-owner', 'lifecycle', 'event', {'event_id': 'end', 'summary': 'Cancelled fixture', 'status': 'cancelled'})
            ended = tasks.get('fixture-owner', 'lifecycle')
            assert ended['status'] == 'cancelled' and not ended['resume_required']
            assert ended['questions'][0]['status'] == 'answered' and not ended['questions'][0]['acknowledged_at']
            assert not ended['questions'][0]['actionable'] and ended['questions'][0]['history_reason'] == 'task_ended'
            assert '历史' in ended['presentation']['next_action']
            from mino_nexus.contract.agent_question_policy import internal_question
            from mino_nexus.assistant.assistant_tools import _run_tool_owned
            for field in ('task_id', 'run_id', 'session_id', 'task_id、endpoint'):
                assert internal_question(field)
                try:
                    tasks.mutate('fixture-owner', 'business', 'question', {
                        'event_id': 'internal-' + field, 'question_id': field,
                        'question': '请补充本次的任务。', 'missing': field})
                except ValueError as exc:
                    assert 'agent_internal_parameter_requires_repair' in str(exc)
                else:
                    raise AssertionError('Internal parameter question accepted')
                for answered in (False, True):
                    legacy = {'question_id': 'legacy-internal', 'summary': '请补充本次的任务。',
                              'missing': field, 'evidence': [],
                              'status': 'answered' if answered else 'open',
                              'answer': '继续测试' if answered else '',
                              'answered_at': tasks.now() if answered else '', 'acknowledged_at': ''}
                    with session_scope() as db:
                        row = db.get(AgentTask, ('fixture-owner', 'business'))
                        row.state = {**row.state, 'status': 'waiting_user', 'questions': [legacy]}
                    legacy_view = tasks.get('fixture-owner', 'business')
                    assert legacy_view['status'] == 'waiting_agent'
                    question = legacy_view['questions'][0]
                    assert not question['actionable'] and question['history_reason'] == 'internal_precondition'
                    assert question['status'] == legacy['status'] and question['answer'] == legacy['answer']
                    assert not question['acknowledged_at']
                    assert '无需用户补充' in legacy_view['presentation']['next_action']
                    assert next(item for item in tasks.listing('fixture-owner')['items'] if item['task_id'] == 'business')['pending_questions'] == 0
            assert not internal_question('project_id') and not internal_question('endpoint')
            for field in ('task_id', 'run_id'):
                spec = {'id': 'fixture.lookup', 'risk': 'read', 'route': 'GET /fixture/{' + field + '}',
                        'params_schema': {'properties': {field: {}}, 'required': [field]}}
                with patch('mino_nexus.assistant.store.ensure_assistant_token', side_effect=AssertionError('No request allowed')):
                    result = _run_tool_owned(spec, {}, user_id='fixture-owner', surface='mcp')
                assert not result.ok and not result.ask and result.status == 422
                assert result.data['reason_code'] == 'agent_tool_arguments_required'
                assert result.data['missing'] == [field]
        print('PASS: lifecycle/runtime/outcome separation; stale calls retain original receipts without startup continuation; phase-only/legacy observations preserve dependency gates; stable pause/resume and legacy event idempotency')
        print('PASS: task binding and announcement gates precede side effects; source drafting gate; sealed-workflow rerun routing; derived empty-plan activity fallback; sequential activity dependencies; heartbeat grace and pulse recovery; owned business projection; question state; persistent link receipts; diagnostic filtering; latest/incremental event pagination')
        print('No device/UI execution or client-display claim.')


if __name__ == '__main__':
    main()
