#!/usr/bin/env python3
"""Cancelled cases without an execution contract must not stay pending forever."""
from copy import deepcopy
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_nexus.contract.quality import digest
from mino_nexus.contract.testing_lifecycle import update
from mino_nexus.contract.testing_plan import normalize, sync_receipts


def build():
    target = dict(app_id='app', platform='web', environment='test', surface='web', build='build')
    state = dict(workflow_id='workflow', project_id='project', requirement_id='REQ', source_read_id='read',
                 expected_units=['A', 'B'], target_matrix=[target], task_contexts={},
                 testing_run_receipts={}, dependencies=[], source={'content_hash': 'h'})
    raw = dict(version=1, review_ref='user', ordering='strict',
               scopes=[dict(target=target, cases=[dict(case_id='A', status='applicable', reason='', reference=''),
                                                  dict(case_id='B', status='applicable', reason='', reference='')])],
               parts=[dict(part_id='suite', title='suite', kind='case_suite', priority=100, depends_on=[],
                           target=target, script_commit='a' * 40, dataset_ref='source',
                           rows=[dict(id='A', case_id='A', inputs={}), dict(id='B', case_id='B', inputs={})],
                           case_wall_budget_sec=0)])
    state['testing_plan'] = normalize(raw, state)
    part = state['testing_plan']['parts'][0]
    executions = []
    for row in part['rows']:
        contract = {'script_commit': part['script_commit'], 'inputs_hash': row['inputs_hash'], 'target': deepcopy(target)}
        executions.append({'unit': row['case_id'], 'target_id': 'web', 'sn': 'sn1', 'target': deepcopy(target),
                           'inputs_hash': row['inputs_hash'], 'script_commit': part['script_commit'],
                           'contract': contract, 'contract_hash': digest(contract)})
    state['task_contexts']['T1'] = dict(plan_part_id='suite', plan_hash=state['testing_plan']['plan_hash'],
                                        manifest_hash=part['manifest_hash'], full_manifest=True, sequence=1,
                                        admitted_at='now', executions=executions)
    task = {'task_id': 'T1', 'run_id': 'T1', 'project_id': 'project', 'owner_user_id': 'owner',
            'workflow_binding': {'workflow_id': 'workflow', 'source_read_id': 'read', 'source_content_hash': 'h'},
            'status': 'cancelled', 'revision': part['script_commit'], 'execution_kind': 'script_run',
            'cases': [
                {'case_id': 'A', 'sn': 'sn1', 'execution_target_id': 'web', 'status': 'cancelled',
                 'execution_contract': None, 'record_source': 'scout'},
                {'case_id': 'B', 'sn': 'sn1', 'execution_target_id': 'web', 'status': 'blocked',
                 'execution_contract': None, 'record_source': 'scout'},
            ]}
    return state, task


def main():
    state, task = build()
    sync_receipts(state, {'T1': task}, 'owner')
    rows = state['testing_run_receipts']['T1']
    assert [r['status'] for r in rows] == ['cancelled', 'blocked'], rows
    update(state, dict(action='revise_script', request_id='r1', expected_revision=0, part_id='suite',
                       script_commit='b' * 40, reference='ref', note='note'), 'now')
    assert state['testing_plan']['parts'][0]['script_commit'] == 'b' * 40

    live, live_task = build()
    live_task['status'] = 'running'
    sync_receipts(live, {'T1': live_task}, 'owner')
    assert [r['status'] for r in live['testing_run_receipts']['T1']] == ['pending', 'pending']
    try:
        update(live, dict(action='revise_script', request_id='r2', expected_revision=0, part_id='suite',
                          script_commit='b' * 40, reference='ref', note='note'), 'now')
    except ValueError as exc:
        assert str(exc) == 'testing_script_revision_requires_execution_settled', exc
    else:
        raise AssertionError('live run must still block script revision')
    print('ok')


if __name__ == '__main__':
    main()
