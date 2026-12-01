"""Local-only end-to-end evidence and dependency gates in disposable state."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hardening_fixture import task, receipt_state, AT


def rejects(fn, code):
    try:
        fn()
    except ValueError as exc:
        assert code in str(exc), (code, exc)
    else:
        raise AssertionError('accepted invalid state: ' + code)


def main():
    with tempfile.TemporaryDirectory(prefix='mino-obligation-gates-') as tmp:
        os.environ['MINO_NEXUS_DATA_DIR'] = tmp
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = tmp
        os.environ['MINO_NEXUS_MODE'] = 'development'
        from mino_nexus.contract.agent_workflow import transition, coverage
        from mino_nexus.contract.workflow_dependencies import update
        from mino_nexus.contract.execution_evidence import bound, passed, judged
        from mino_nexus.contract.workflow_delivery import seal_report
        from mino_nexus.contract.workflow_receipts import reduce_receipts
        from mino_nexus.core.protocol import load_script_run, execution_digest
        f = json.loads(Path('/tmp/feedback-obligation-fixture.json').read_text())
        payload = load_script_run(f['payload'])
        case = {**f['summary'], 'case_id':payload.case_id, 'sn':payload.sn, 'platform':payload.platform,
                'execution_contract':payload.execution_contract, 'inputs':payload.inputs or {}, 'record_source':'scout'}
        doc = {'task_id':payload.task_id,'run_id':payload.task_id, 'app_id':'fixture-app','env_profile':'test','revision':payload.revision}
        assert bound(case, doc) and judged(case, doc) and passed(case, doc), (bound(case,doc),judged(case,doc),passed(case,doc))
        for mutation in ('missing', 'duplicate', 'status', 'observation', 'source', 'count', 'malformed'):
            bad = deepcopy(case)
            atoms = bad['execution_evidence']['obligation_results']
            if mutation == 'missing': atoms.pop()
            elif mutation == 'duplicate': atoms[-1] = deepcopy(atoms[0])
            elif mutation == 'status': atoms[-1]['status'] = 'fail'
            elif mutation == 'observation': atoms[-1]['observation_id'] = ''
            elif mutation == 'source': atoms[-1]['text'] = 'different source'
            elif mutation == 'count': bad['execution_evidence']['atom_counts']['pass'] -= 1
            else: atoms[-1]['id'] = []
            assert not bound(bad, doc), mutation
        legacy = deepcopy(case)
        del legacy['execution_evidence']['obligation_results']
        assert not judged(legacy, doc) and not passed(legacy, doc)
        initial, _ = transition(None, 'init', 'fixture-workflow', {'target_matrix': [{'case_ids': ['A','B'], 'app_id':'fixture-app', 'platform':'android', 'environment':'test', 'surface':'', 'build':''}], 'scope':'offline','source_read_id':'fixture-read',
            'source':{'kind':'fixture','reference':'offline'},'expected_units':['A','B']}, AT)
        full = receipt_state(initial, {'A':'pass','B':'pass'})
        source = task()['cases'][0]['execution_contract']['source_text']
        index = {unit:{'text':{**source,'case_id':unit}} for unit in ['A','B']}
        full, view = transition(full, 'init', 'fixture-workflow', {'target_matrix': [{'case_ids': ['A','B'], 'app_id':'fixture-app', 'platform':'android', 'environment':'test', 'surface':'', 'build':''}], 'scope':'offline','source_read_id':'fixture-read',
            'source':full['source'],'expected_units':['A','B'],'case_sources':index}, AT)
        # Legacy clause evidence is projected against the new canonical source index on reduction.
        full = receipt_state(full, {'A':'pass','B':'pass'})
        assert coverage(full)['testing_closed'] and coverage(full)['obligations']['counts']['pass'] == 2
        note = '通过：随便写全部通过'
        phase, result = transition(initial, 'report', 'fixture-workflow', {'final':False,'closeout':note}, AT)
        assert phase['review_note'] == note and phase['closeout'] != note
        assert phase['reports'][-1]['snapshot']['structured_conclusion']['counts']['not_executed'] == 2
        rejects(lambda: seal_report(initial, AT, final=True), 'all_targets_judged')
        raw = {'dependency_id':'job','request_id':'first','expected_revision':0,'unit':'A','kind':'async',
               'original_job_id':'job-99','status':'waiting'}
        d = update(full, {'dependency':raw}, AT)
        assert update(full, {'dependency':raw}, AT)['revision'] == 1
        assert not coverage(full)['testing_closed'] and not coverage(full)['all_verified']
        rejects(lambda:update(full, {'dependency':{**raw,'request_id':'second','original_job_id':'other','expected_revision':1}}, AT), 'identity_locked')
        rejects(lambda:update(full, {'dependency':{**raw,'request_id':'stale','status':'ready','evidence':['readback']}}, AT), 'revision_conflict')
        for i,status in enumerate(['ready','resuming'], 1):
            d=update(full, {'dependency':{**raw,'request_id':status,'expected_revision':i,'status':status,'evidence':['readback']}}, AT)
        rejects(lambda:update(full, {'dependency':{**raw,'request_id':'fake','expected_revision':3,'status':'resolved','resume_task_id':'foreign','evidence':['fake']}}, AT), 'resumed_scout_receipt')
        receipt = full['execution_receipts']['A'][0]
        d=update(full, {'dependency':{**raw,'request_id':'resolved','expected_revision':3,'status':'resolved',
                     'resume_task_id':receipt['task_id'],'evidence':[receipt['receipt_id']]}}, AT)
        assert d['revision'] == 4 and coverage(full)['testing_closed']
        seal_report(full, AT, final=True)
        report = deepcopy(full['reports'][-1])
        actual = full['execution_receipts']['A'][0]['target']
        full['target_matrix']=[{'case_ids':['A','B'], **{k:actual[k] for k in ('app_id','platform','environment','surface','build')}, 'inputs_hash':'c'*64}]
        assert not coverage(full)['testing_closed']
        assert len(coverage(full)['obligations']['pending']) == 2
        assert full['reports'][-1] == report
        # Two matrix instances on one device must not reduce to the first receipt.
        matrix = deepcopy(initial)
        doc = task('matrix-task', case_id='A')
        doc['workflow_binding']['workflow_id'] = matrix['workflow_id']
        matrix['project_id'] = doc['project_id']
        matrix['source']['content_hash'] = 'b'*64
        first = doc['cases'][0]
        second = deepcopy(task('matrix-task', case_id='A', status='fail')['cases'][0])
        first['execution_target_id'], second['execution_target_id'] = 'en-target', 'ja-target'
        second['session_id'], second['attempt_id'] = 'ja-session', 'ja-attempt'
        second['inputs'] = {'language':'ja'}
        second['execution_contract']['inputs_hash'] = execution_digest(second['inputs'])
        second['contract_hash'] = second['execution_evidence']['contract_hash'] = execution_digest(second['execution_contract'])
        second['test_report']['context'].update(session_id=second['session_id'],attempt_id=second['attempt_id'],contract_hash=second['contract_hash'])
        doc['cases'] = [first, second]
        matrix['task_contexts'] = {'matrix-task': {'sequence':1,'executions':[
            {'unit':'A','sn':c['sn'],'target_id':c['execution_target_id'],'target':c['execution_contract']['target'],
             'contract_hash':execution_digest(c['execution_contract']),'script_commit':c['revision'],'inputs_hash':c['execution_contract']['inputs_hash']}
            for c in doc['cases']]}}
        kinds, receipts = reduce_receipts(matrix, {'matrix-task':doc}, owner=doc['owner_user_id'])
        assert kinds['A'] == 'product_mismatch' and {r['status'] for r in receipts['A']} == {'passed','failed'}
        assert len({r['receipt_id'] for r in receipts['A']}) == 2
        waiting = deepcopy(initial)
        update(waiting, {'dependency':raw}, AT)
        assert coverage(waiting)['next_units'] == ['B']
        assert coverage(waiting)['next_actions'][-1]['action'] == 'wait_dependency'
        print('PASS: Scout→Nexus 60-atom fixture, seven corruptions, truncated legacy rejection, canonical atoms, derived reports, dependency CAS/job binding, authentic recovery, multilingual target isolation, immutable history')

if __name__ == '__main__':
    main()
