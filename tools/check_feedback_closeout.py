#!/usr/bin/env python3
"""Offline scope-completion gates, with disposable Nexus state only."""
from copy import deepcopy
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-feedback-closeout-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.assistant import agent_tasks
        from mino_nexus.contract.agent_workflow import transition, coverage
        from mino_nexus.contract.workflow_delivery import seal_report
        from mino_nexus.models.agent_task import AgentTask
        from mino_nexus.models.agent_workflow import AgentWorkflow
        from hardening_fixture import receipt_state
        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        initial, _ = transition(None, 'init', 'fixture', {'target_matrix': [{'case_ids': ['A', 'B'], 'app_id':'fixture-app', 'platform':'android', 'environment':'test', 'surface':'', 'build':''}], 'scope': 'offline fixture', 'source_read_id': 'fixture-read',
            'source': {'kind': 'fixture', 'reference': 'offline'}, 'expected_units': ['A', 'B']}, agent_tasks.now())
        with patch('mino_nexus.assistant.assistant_reports.configuration', return_value={'effective_url': 'https://fixture.invalid', 'source': 'fixture'}):
            def bind(task_id, state):
                agent_tasks.create('fixture-owner', task_id, 'Offline scope')
                with session_scope() as db:
                    db.add(AgentWorkflow(owner_user_id='fixture-owner', workflow_id=task_id, state=deepcopy(state), revision=0, updated_at=agent_tasks.now()))
                    task = db.get(AgentTask, ('fixture-owner', task_id))
                    task.state = {**task.state, 'links': [{'kind': 'workflow', 'id': task_id}]}
            def end(task_id, status):
                return agent_tasks.mutate('fixture-owner', task_id, 'event', {'event_id': 'end', 'summary': 'Offline closeout', 'status': status})
            def reject(task_id, expected):
                try:
                    end(task_id, 'completed')
                except ValueError as exc:
                    assert expected in str(exc), exc
                else:
                    raise AssertionError('unfinished task completed: ' + task_id)
                assert agent_tasks.get('fixture-owner', task_id)['reported_status'] == 'running'
            bind('no-report', initial)
            reject('no-report', 'Final workflow report required')
            gaps = deepcopy(initial)
            try:
                seal_report(gaps, agent_tasks.now(), final=True)
            except ValueError as exc:
                assert 'all_targets_judged' in str(exc)
            else:
                raise AssertionError('unfinished final report accepted')
            seal_report(gaps, agent_tasks.now(), final=False)
            assert not coverage(gaps)['testing_closed']
            bind('pending-cases', gaps)
            reject('pending-cases', 'Final workflow report required')
            assert end('pending-cases', 'failed')['reported_status'] == 'failed'
            bind('cancelled', gaps)
            assert end('cancelled', 'cancelled')['reported_status'] == 'cancelled'
            for disposition in ('script_repair', 'accepted_difference', 'precondition_creatable'):
                state = deepcopy(initial)
                state['observed_dispositions'] = {'A': disposition, 'B': 'verified'}
                seal_report(state, agent_tasks.now(), final=False)
                bind(disposition, state)
                reject(disposition, 'Final workflow report required')
            findings = receipt_state(initial, {'A':'fail','B':'pass'})
            findings['observed_dispositions']['A'] = 'bug'
            seal_report(findings, agent_tasks.now(), final=True)
            assert coverage(findings)['testing_closed'] and not coverage(findings)['all_verified']
            assert findings['delivery_status'] == 'delivered_with_findings'
            bind('findings', findings)
            assert end('findings', 'completed')['reported_status'] == 'completed'
            verified = receipt_state(initial, {'A':'pass','B':'pass'})
            seal_report(verified, agent_tasks.now(), final=True)
            bind('verified', verified)
            assert end('verified', 'completed')['reported_status'] == 'completed'
            unknown = deepcopy(verified)
            unknown['unresolved_writes'] = [{'task_id': 'fixture-task'}]
            seal_report(unknown, agent_tasks.now(), final=True)
            bind('unknown-write', unknown)
            reject('unknown-write', 'Unfinished workflow')
        print('PASS: final-report prerequisite, unfinished scope/script/data gaps and unknown writes reject completion; findings need not all pass; failed/cancelled gap delivery preserved')
        print('No target UI or business data was accessed; sealed historical reports were not modified.')


if __name__ == '__main__':
    main()
