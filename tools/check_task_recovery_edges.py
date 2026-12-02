#!/usr/bin/env python3
"""Disposable concurrency, project-provenance and activity-graph repair checks."""
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-task-repair-edges-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup
        from mino_nexus.core.database import ensure_db, session_scope, DB_PATH
        from mino_nexus.assistant import agent_tasks as tasks
        from mino_nexus.models.agent_task import AgentTask
        from mino_nexus.assistant.assistant_tools import _run_tool_owned, tool_by_function_name
        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        config = {'effective_url': 'https://fixture.invalid', 'source': 'fixture'}
        with patch('mino_nexus.assistant.assistant_reports.configuration', return_value=config):
            tasks.create('owner', 'projects', 'Scope provenance')
            with patch('mino_nexus.assistant.agent_workflow.operate', return_value={'project_id': 'historical-project'}):
                related = tasks.link('owner', 'projects', 'workflow', 'old', 'reference')
                assert related['project_id'] == ''
            with patch('mino_nexus.assistant.agent_workflow.operate', return_value={'project_id': 'current-project'}):
                scoped = tasks.link('owner', 'projects', 'workflow', 'actual', 'scope')
                assert scoped['project_id'] == 'current-project'
                removed = tasks.unlink('owner', 'projects', 'workflow', 'actual', 'unlink-current', scoped['revision'])
                assert removed['project_id'] == ''
            with patch('mino_nexus.resources.project_store.require_project', return_value={}):
                tasks.create('owner', 'explicit', 'Explicit identity', project_id='explicit-project')
                tasks.assign_project('owner', 'explicit', 'explicit-project')
                assert tasks.get('owner', 'explicit')['project_binding']['kind'] == 'explicit'
            with patch('mino_nexus.assistant.agent_workflow.operate', return_value={'project_id': 'elsewhere'}):
                explicit = tasks.link('owner', 'explicit', 'workflow', 'reference', 'reference')
                assert explicit['project_id'] == 'explicit-project'
                repeated = tasks.link('owner', 'explicit', 'workflow', 'reference')
                assert repeated['revision'] == explicit['revision'] and repeated['links'] == explicit['links']
                for role in ('scope',):
                    try:
                        tasks.link('owner', 'explicit', 'workflow', 'reference', role)
                    except ValueError as exc:
                        assert 'project mismatch' in str(exc)
                    else:
                        raise AssertionError('Cross-project reference promoted to scope')
                dependency = tasks.link('owner', 'explicit', 'workflow', 'dependency', 'dependency')
                repeated_dependency = tasks.link('owner', 'explicit', 'workflow', 'dependency')
                assert repeated_dependency['revision'] == dependency['revision']
                assert repeated_dependency['links'] == dependency['links']
                clean = tasks.unlink('owner', 'explicit', 'workflow', 'reference', 'remove-reference', dependency['revision'])
                assert clean['project_id'] == 'explicit-project'
            tasks.create('owner', 'legacy', 'Legacy polluted project', activity_plan=['preparation', 'verification'])
            tasks.create('owner', 'design-reference', 'Reference is not delivery', activity_plan=['case_design'])
            with session_scope() as db:
                row = db.get(AgentTask, ('owner', 'design-reference'))
                row.state = {**row.state, 'activity_progress': {'case_design': 'completed'},
                             'links': [{'kind': 'design_baseline', 'id': 'synthetic-baseline', 'relation': 'reference'}]}
            try:
                tasks.mutate('owner', 'design-reference', 'event', {
                    'event_id': 'invalid-reference-closeout', 'status': 'completed', 'summary': 'Reference is not scope'})
            except ValueError as exc:
                assert 'Published design baseline required' in str(exc)
            else:
                raise AssertionError('Reference design baseline counted as delivery')
            with session_scope() as db:
                row = db.get(AgentTask, ('owner', 'legacy'))
                row.project_id = 'historical-project'
                state = dict(row.state)
                state.pop('project_binding', None)
                row.state = state
            legacy = tasks.get('owner', 'legacy')
            with patch('mino_nexus.resources.project_store.require_project', return_value={}):
                fixed = tasks.reconfigure('owner', 'legacy', {'event_id': 'correct-legacy-project', 'expected_revision': legacy['revision'],
                    'intent': 'full', 'activity_plan': legacy['activity_plan'], 'summary': 'Confirm actual project after removing mislink',
                    'project_id': 'current-project'})
                assert fixed['project_id'] == 'current-project' and fixed['project_binding']['kind'] == 'explicit'
            tasks.create('owner', 'concurrency', 'Association CAS')
            with patch('mino_nexus.assistant.agent_workflow.operate', return_value={'project_id': ''}):
                before = tasks.link('owner', 'concurrency', 'workflow', 'old', 'reference')
                changed = tasks.link('owner', 'concurrency', 'workflow', 'old', 'scope')
                try:
                    tasks.unlink('owner', 'concurrency', 'workflow', 'old', 'delayed-unlink', before['revision'])
                except ValueError as exc:
                    assert 'revision_conflict' in str(exc)
                else:
                    raise AssertionError('Delayed unlink removed new scope')
                assert tasks.get('owner', 'concurrency')['links'] == changed['links']
            plan = ['preparation', 'verification', 'report']
            graph = {'verification': ['preparation'], 'report': ['verification']}
            task = tasks.create('owner', 'parallel', 'Preserve dependencies', activity_plan=plan, activity_dependencies=graph)
            with session_scope() as db:
                row = db.get(AgentTask, ('owner', 'parallel'))
                row.state = {**row.state, 'activity_progress': dict.fromkeys(plan, 'completed')}
            same = tasks.reconfigure('owner', 'parallel', {'event_id': 'same-plan', 'expected_revision': task['revision'],
                'intent': 'full', 'activity_plan': plan, 'summary': 'Preserve omitted graph'})
            assert same['activity_dependencies'] == {'preparation': [], **graph}
            assert set(same['activity_progress'].values()) == {'completed'}
            repaired = tasks.reconfigure('owner', 'parallel', {'event_id': 'add-authoring', 'expected_revision': same['revision'],
                'intent': 'full', 'activity_plan': ['authoring', *plan], 'summary': 'Repair scripts without redoing completed preparation'})
            assert repaired['activity_progress']['preparation'] == 'completed'
            assert repaired['activity_progress']['verification'] == 'pending'
            assert repaired['activity_dependencies']['verification'] == ['preparation', 'authoring']
            spec = tool_by_function_name('agent_task_reconfigure')
            with patch('mino_nexus.assistant.store.ensure_assistant_token', side_effect=AssertionError('Malformed repair reached transport')):
                out = _run_tool_owned(spec, {'task_id': 'parallel', 'event_id': 'bad', 'expected_revision': repaired['revision'],
                    'intent': 'full', 'activity_plan': ['authoring', *plan], 'summary': 'Invalid scope mutation', 'scope': 'NEW'}, user_id='owner', surface='mcp')
                assert not out.ok and out.status == 422 and out.data['unknown_fields'] == ['scope']
        print('PASS: reference project isolation; explicit/inferred provenance; audited legacy project correction; stale association CAS; omitted graph preservation; authoring dependency invalidation; malformed MCP repair rejected before dispatch')
        print('Disposable state only; no live task mutation.')


if __name__ == '__main__':
    main()
