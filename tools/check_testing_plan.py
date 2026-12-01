#!/usr/bin/env python3
"""Disposable HTTP/SQL/admission fixtures; no Scout or product verification."""
from copy import deepcopy
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hardening_fixture import task, attach_plan


def main():
    checks = []
    def check(name, value):
        assert value, name
        checks.append(name)
    def reject(name, operation, message):
        try:
            operation()
        except ValueError as exc:
            check(name, message in str(exc))
        else:
            raise AssertionError(name)
    with tempfile.TemporaryDirectory(prefix='mino-testing-plan-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.contract.quality import digest
        from mino_nexus.contract.agent_workflow import transition, coverage, summary
        from mino_nexus.contract.testing_plan import normalize, progress, admission, sync_receipts
        from mino_nexus.contract.testing_lifecycle import update, recovery
        from mino_nexus.casework.workflow_gate import register_task, require_run_scope
        from mino_nexus.models.agent_workflow import AgentWorkflow, WorkflowReport
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.api.rAssistant import router, current_session
        from mino_nexus.api.rMcp import _catalog_payload
        from mino_nexus.contract.workflow_delivery import seal_report
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        ensure_db()
        check('disposable DB', DB_PATH.parent.resolve() == Path(root).resolve())
        doc = task()
        target = {k: doc['cases'][0]['execution_contract']['target'][k] for k in ('app_id','platform','environment','surface','build')}
        source_text = doc['cases'][0]['execution_contract']['source_text']
        canonical = {'read_id':'fixture-read','content_hash':'b'*64,'requirement_id':'REQ','project_id':'fixture-project','expected_units':['A','B'],
            'source':{'kind':'fixture','reference':'offline','requirement_id':'REQ','content_hash':'b'*64},
            'case_sources':{cid:{'text':{**source_text,'case_id':cid},'text_hash':digest({**source_text,'case_id':cid})} for cid in ['A','B']}}
        decisions = [{'case_id':cid,'status':'applicable','reason':'','reference':''} for cid in ['A','B']]
        raw = {'version':1,'review_ref':'fixture-user-scope','ordering':'priority', 'scopes':[{'target':target,'cases':decisions}],
            'parts':[{'part_id':'suite','title':'用例全量','kind':'case_suite','priority':10,'depends_on':[], 'target':target,
                'script_commit':'a'*40,'dataset_ref':'fixture-source','rows':[{'id':cid,'case_id':cid,'inputs':{}} for cid in ['A','B']], 'case_wall_budget_sec':0}]}
        reuse={'ok':True,'env':'test','requirement':'REQ','scope':'environment','case_count':2,'cases':{cid:'tests/REQ/'+cid+'.py' for cid in ['A','B']},'selected':['A','B'],
            'source':{'content_sha256':'b'*64,'read_id':'fixture-read','expected_units':['A','B'],'requirement_id':'REQ'},'identity':[],'fixtures':[],'blockers':[],'questions':[],'next_action':'run'}
        args = {'scope':'offline plan','source_read_id':'fixture-read','target_matrix':[{**target,'case_ids':['A','B']}],'testing_plan':raw,'reuse_plan':reuse}
        state = transition(None,'init','fixture-workflow',{**args,**{'source':canonical['source'],'expected_units':['A','B'],'project_id':'fixture-project','requirement_id':'REQ','case_sources':canonical['case_sources']}},'2026-12-01T00:00:00Z')[0]
        check('new manifest has no inferred pass', not progress(state)['all_verified'])
        check('full recipe covers all units', progress(state)['next_actions'][0]['run']['script_targets'][0]['case_ids'] == ['A','B'])
        incomplete = deepcopy(raw); incomplete['parts'][0]['rows'].pop()
        reject('missing applicable case rejected',lambda:normalize(incomplete,state),'applicable_scope_incomplete')
        partitioned = deepcopy(raw)
        other = deepcopy(partitioned['parts'][0]); other.update(part_id='sweep', kind='data_sweep', rows=[other['rows'][1]])
        partitioned['parts'][0]['rows'].pop(); partitioned['parts'].append(other)
        reject('full suite cannot omit cases covered by sweeps',lambda:normalize(partitioned,state),'case_suite_incomplete')
        multiple = deepcopy(raw); another = deepcopy(multiple['parts'][0]); another['part_id']='another-suite'; multiple['parts'].append(another)
        reject('full suite cannot be partitioned into separate runs',lambda:normalize(multiple,state),'single_case_suite_required')
        duplicate = deepcopy(raw); duplicate['parts'][0]['rows'].append({'id':'duplicate','case_id':'A','inputs':{}})
        reject('duplicate input rejected',lambda:normalize(duplicate,state),'duplicate_combination')
        cycle = deepcopy(raw); cycle['parts'][0]['depends_on']=['suite']
        reject('dependency cycle rejected',lambda:normalize(cycle,state),'dependency_cycle')
        bad = deepcopy(raw); bad['scopes'][0]['cases'][0]['status']={}
        reject('malformed status rejected',lambda:normalize(bad,state),'decision_invalid')
        sweep = deepcopy(raw); sweep['parts'][0].update(kind='data_sweep', rows=[{'id':cid+'-'+str(i),'case_id':cid,'inputs':{'image_sha':str(i),'product':cid}} for cid in ['A','B'] for i in range(3)])
        sweeps = {**state,'testing_plan':normalize(sweep,state)}
        check('cartesian combinations frozen',progress(sweeps)['execution_expected']==6)
        env = deepcopy(raw); env['scopes'][0]['cases'][1].update(status='not_applicable',reason='fixture capability absent',reference='fixture-policy-v1'); env['parts'][0]['rows'].pop()
        env_state = transition(None,'init','env-fixture',{**args,'reuse_plan':{**reuse,'case_count':1,'cases':{'A':'tests/REQ/A.py'},'selected':['A']},'testing_plan':env,'target_matrix':[{**target,'case_ids':['A']}],'source':canonical['source'],'expected_units':['A','B'],'project_id':'fixture-project'},'2026-12-01T00:00:00Z')[0]
        check('source total remains full',env_state['expected_units']==['A','B'])
        check('environment manifest is smaller',progress(env_state)['execution_expected']==1)
        reject('legacy cannot silently narrow targets',lambda:transition(None,'init','legacy',{'scope':'offline','source_read_id':'fixture-read','source':canonical['source'],'expected_units':['A','B'],'target_matrix':[{**target,'case_ids':['A']}]},'2026-12-01T00:00:00Z'),'target_matrix_incomplete')
        priorities=deepcopy(raw)
        first=deepcopy(priorities['parts'][0]);first.update(kind='data_sweep',part_id='first',priority=100,rows=[first['rows'][1]])
        second=deepcopy(priorities['parts'][0]);second.update(kind='data_sweep',part_id='second',priority=10,rows=[second['rows'][0]])
        priorities['parts']=[first,second];priorities['ordering']='strict'
        priority_state={**state,'testing_plan':normalize(priorities,state)}
        check('strict ordering chooses highest priority',progress(priority_state)['next_actions'][0]['part_id']=='first')
        priorities['parts'][0]['depends_on']=['second']
        priority_state={**state,'testing_plan':normalize(priorities,state)}
        check('dependencies override strict priority without deadlock',progress(priority_state)['next_actions'][0]['part_id']=='second')
        hash_before=priority_state['testing_plan']['plan_hash']
        update(priority_state,{'action':'reprioritize','request_id':'priority','expected_revision':0,'priorities':{'second':100},'reference':'fixture-user','note':'priority only'},'2026-12-01T00:00:00Z')
        check('priority update does not change frozen plan',priority_state['testing_plan']['plan_hash']==hash_before)
        control={'action':'supplement','request_id':'supplement','expected_revision':0,'note':'extra info','reference':'user-message'}
        update(state,control,'2026-12-01T00:00:00Z'); update(state,control,'2026-12-01T00:00:00Z')
        check('supplement is idempotent and continues',state['testing_control']['revision']==1 and len(progress(state)['next_actions'])==1)
        reject('stale control revision',lambda:update(state,{**control,'request_id':'other'},'2026-12-01T00:00:00Z'),'revision_conflict')
        update(state,{'action':'pause','request_id':'pause','expected_revision':1,'note':'pause'},'2026-12-01T00:00:00Z')
        check('pause stops only new scheduling',not progress(state)['next_actions'])
        update(state,{'action':'resume','request_id':'resume','expected_revision':2,'note':'resume'},'2026-12-01T00:00:00Z')
        check('external client is not falsely auto-resumed',recovery(state)['automatic_agent_resume'] is False)
        plan = {'review_ref':'fixture-assertion','items':[{'id':'E1','source_ref':'E1','text':'READY is displayed',
            'object':{'app_key':'fixture','control':'ready','field':'text','text':'READY'},'triggers':[],'knowledge_refs':[]}]}
        state['verification_plans']={cid:deepcopy(plan) for cid in ['A','B']}
        def make_run(tid, units, inputs=None):
            result = task(tid, case_id=units[0]); result['cases']=[]
            result['workflow_binding']={**result['workflow_binding'],'plan_part_id':'suite','plan_hash':state['testing_plan']['plan_hash']}
            for index,cid in enumerate(units):
                one=task(tid+'-'+str(index),case_id=cid)
                one['cases'][0]['test_report']['context']['task_id']=tid
                case=one['cases'][0]
                case['inputs']=deepcopy((inputs or {}).get(cid,{}))
                case['execution_contract']['inputs_hash']=digest(case['inputs'])
                case['execution_target_id']=digest({'target':target,'inputs':case['inputs']})
                attach_plan(one,plan)
                result['cases'].append(case)
            return result
        full=make_run('full',['A','B'])
        prep_contract=full['cases'][0]['execution_contract']
        recipe_identity={'recipe_id':'fixture-prepare','version':'1','account_ref':'fixture-account',
            'target':{k:v for k,v in prep_contract['target'].items() if k!='sn'},'inputs_hash':prep_contract['inputs_hash'],'script_commit':prep_contract['script_commit']}
        full['cases'][0]['execution_evidence']['recipes']=[{'recipe_id':'fixture-prepare','account_ref':'fixture-account','identity_hash':digest(recipe_identity),
            'status':'ready','cleanup_status':'not_started','original_task_id':'','job_id':'fixture-job'}]

        mutated=deepcopy(full); mutated['cases'][0]['execution_contract']['inputs_hash']=digest({'wrong':True})
        reject('unexpected inputs rejected',lambda:admission(state,mutated),'manifest_mismatch')
        check('full admission recognized',admission(state,full)['full_manifest'])
        bound_raw = deepcopy(raw)
        bound_raw['parts'][0].update(quality_baseline_id='baseline', quality_context_id='context')
        bound_state = {**state, 'testing_plan': normalize(bound_raw, state)}
        check('quality identity changes plan hash', bound_state['testing_plan']['plan_hash'] != state['testing_plan']['plan_hash'])
        recipe = progress(bound_state)['next_actions'][0]['run']
        check('recipe retains quality identities', (recipe['quality_baseline_id'], recipe['quality_context_id']) == ('baseline', 'context'))
        reject('bound part rejects missing quality binding', lambda: admission(bound_state, full), 'quality_binding_mismatch')
        bound_run = {**full, 'quality_binding': {'baseline_id':'baseline','context_id':'context',
                                                'baseline_hash':'fixture','context_hash':'fixture'}}
        check('matching quality binding admits', admission(bound_state, bound_run)['full_manifest'])

        check('partial diagnostic admission recognized',not admission(state,make_run('partial',['A']))['full_manifest'])
        # Persist real production admissions and reduce explicitly synthetic sealed evidence.
        with session_scope() as db:
            db.add(AgentWorkflow(owner_user_id='fixture-owner',workflow_id='fixture-workflow',state=state,revision=1,updated_at='2026-12-01T00:00:00Z'))
        for tid, units in [('partial-a',['A']),('partial-b',['B'])]:
            run=make_run(tid,units)
            register_task('fixture-owner',run)
            with session_scope() as db:
                db.add(AppRegressionRun(run_id=tid,owner_user_id='fixture-owner',app_id='fixture-app',payload=run))
        with session_scope() as db:
            row=db.get(AgentWorkflow,('fixture-owner','fixture-workflow')); state=deepcopy(row.state)
            runs={tid:db.get(AppRegressionRun,tid).payload for tid in ['partial-a','partial-b']}
        sync_receipts(state,runs,'fixture-owner')
        check('two partial passes cannot close one full run',not progress(state)['testing_closed'])
        register_task('fixture-owner',full)
        with session_scope() as db:
            db.add(AppRegressionRun(run_id='full',owner_user_id='fixture-owner',app_id='fixture-app',payload=full))
        app=FastAPI(); app.include_router(router)
        app.dependency_overrides[current_session]=lambda:{'user_id':'fixture-owner'}
        with patch('mino_nexus.casework.case_sources.resolve_successful_read',return_value=canonical),TestClient(app) as client:
            base='/assistant/workflows/fixture-workflow'
            binding=require_run_scope('fixture-owner','fixture-workflow',project_id='fixture-project',targets=[{'requirement_id':'REQ','case_ids':['A','B']}],environment='test',plan_part_id='suite')
            check('environment reuse gate binds the right part',binding['plan_part_id']=='suite' and binding['selected_units']==['A','B'])
            reject('missing part cannot bypass planning',lambda:require_run_scope('fixture-owner','fixture-workflow',project_id='fixture-project',targets=[{'case_ids':['A']}],environment='test'),'part_required')
            view=client.get(base).json()['data']
            check('one full synthetic run closes scope',view['coverage']['testing_closed'])
            check('one full synthetic run passes scope',view['coverage']['all_verified'])
            check('same run identified in report',view['coverage']['testing_plan']['parts'][0]['run_id']=='full')
            resp=client.post(base+'/report',json={'final':True}); check('v4 final report can seal',resp.status_code==200)
            report=resp.json()['data']['reports'][-1]
            check('v4 marker only on new plan',report['template_version']==4)
            failed_run=make_run('full-failed',['A','B'])
            failed_case=failed_run['cases'][0]
            failed_case.update(status='fail',reason_code='assertion_failed')
            failed_case['test_report'].update(attribution='suspected_product',reason_code='assertion_failed')
            failed_case['test_report']['counts']['pass']=0;failed_case['test_report']['counts']['fail']=1
            failed_case['test_report']['items'][0]['status']='fail';failed_case['test_report']['items'][0]['obligations'][0]['status']='fail'
            failed_case['execution_evidence']['atom_counts'].update({'pass':0,'fail':1})
            attach_plan({'cases':[failed_case]},plan)
            register_task('fixture-owner',failed_run)
            with session_scope() as db:
                db.add(AppRegressionRun(run_id='full-failed',owner_user_id='fixture-owner',app_id='fixture-app',payload=failed_run))
            failed_view=client.get(base).json()['data']
            check('latest failed full run supersedes earlier pass',failed_view['coverage']['testing_plan']['parts'][0]['run_id']=='full-failed')
            check('fully judged product failure can close task',failed_view['coverage']['testing_closed'])
            check('product failure cannot be all green',not failed_view['coverage']['all_verified'])
            with session_scope() as db:
                snapshot=deepcopy(db.get(AgentWorkflow,('fixture-owner','fixture-workflow')).state)
            unsafe=deepcopy(snapshot);unsafe['testing_run_receipts']['partial-a'][0]['resource_isolated']=True
            check('unknown historical write prevents closure',not progress(unsafe)['testing_closed'])
            retry=deepcopy(snapshot)
            retry['task_contexts']['budget-third']={**retry['task_contexts']['full-failed'],'sequence':99}
            reject('full-run retry budget enforced',lambda:admission(retry,make_run('over-budget',['A','B'])),'retry_budget_exhausted')
            response=client.post(base+'/execution',json={'execution':{'action':'diagnosis','request_id':'bad-diag','expected_revision':3,'diagnosis_id':'d1','part_id':'suite','task_id':'full','evidence':['forged'],'category':'script','observation':'fixture','hypothesis':'fixture','repair_commit':'','changes_expectations':False,'review_ref':'','retest_run_id':''}})
            check('forged diagnosis rejected',response.status_code==422)

            # An existing owned Scout preparation receipt may ready a different
            # task, but it cannot supply that task's product verdict.
            from datetime import datetime, timedelta, timezone
            prepraw=deepcopy(raw)
            prepraw['parts'][0]['preparation_requirements']=[{'recipe_id':'fixture-prepare','recipe_revision':'1'}]
            prepraw['scopes'][0]['cases'][0].update(status='blocked',reason='fixture data missing',reference='fixture preparation requirement')
            prebase='/assistant/workflows/preparation-fixture'
            response=client.post(prebase+'/init',json={**args,'testing_plan':prepraw})
            check('preparation task initialized',response.status_code==200)
            check('missing preparation blocks scheduling',not client.get(prebase).json()['data']['recovery']['next_actions'])
            ev=view['coverage']['testing_plan']['parts'][0]['receipts'][0]['receipt_id']
            preparation={'action':'preparation','request_id':'prep-ready','expected_revision':0,'recipe_id':'fixture-prepare','recipe_revision':'1','part_id':'suite',
                'status':'ready','task_id':'full','evidence':[ev],'expires_at':(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat(),'resources':['fixture-data']}
            response=client.post(prebase+'/execution',json={'execution':preparation})
            check('owned recipe evidence readies preparation',response.status_code==200)
            pv=client.get(prebase).json()['data']
            check('ready preparation permits formal scheduling',len(pv['recovery']['next_actions'])==1)
            check('preparation is never a product pass',not pv['coverage']['testing_closed'] and not pv['coverage']['all_verified'])
            check('expired preparation rejected',client.post(prebase+'/execution',json={'execution':{**preparation,'request_id':'expired','expected_revision':1,'expires_at':'2020-01-01T00:00:00Z'}}).status_code==422)
            check('undeclared preparation revision rejected',client.post(prebase+'/execution',json={'execution':{**preparation,'request_id':'wrong-version','expected_revision':1,'recipe_revision':'2'}}).status_code==422)
            check('cleanup cannot use ready evidence',client.post(prebase+'/execution',json={'execution':{**preparation,'request_id':'wrong-cleanup','expected_revision':1,'status':'cleaned'}}).status_code==422)
            sealed_hash=report['content_hash']
            changed=client.post(base+'/execution',json={'execution':{'action':'revise_script','request_id':'repair','expected_revision':3,'part_id':'suite','script_commit':'c'*40,'reference':'fixture repair','note':'locator only'}})
            check('script revision creates fresh generation',changed.status_code==200)
            view=client.get(base).json()['data']
            check('old pass cannot close repaired generation',not view['coverage']['testing_closed'])
            with session_scope() as db:
                report_row=db.get(WorkflowReport,('fixture-owner','fixture-workflow',report['report_id']))
                check('sealed report unchanged by repair',report_row.metadata_json['content_hash']==sealed_hash)
            check('unfinished revised plan cannot seal',client.post(base+'/report',json={'final':True}).status_code==422)
            check('unknown action returns validation failure',client.post(base+'/execution',json={'execution':{'action':'typo','request_id':'typo','expected_revision':4}}).status_code==422)
            app.dependency_overrides[current_session]=lambda:{'user_id':'another-owner'}
            check('other owner cannot read workflow',client.get(base).status_code==404)
        tools={t['name']:t for t in _catalog_payload()}
        check('new operation registered with task binding','agent_task_id' in tools['agent_workflow_execution']['inputSchema']['required'])
        check('part id wired into case_run','plan_part_id' in tools['case_run']['inputSchema']['properties'])
        print('PASS:',len(checks),'offline checks (HTTP/SQL/admission/evidence/generation/compatibility); not product verification')

if __name__=='__main__':
    main()
