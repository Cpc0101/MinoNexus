#!/usr/bin/env python3
"""Execution hardening smoke: disposable Nexus database, no device dispatch."""
from copy import deepcopy
import ast
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def main():
    checks=[]
    with tempfile.TemporaryDirectory(prefix='mino-nexus-hardening-') as root:
        os.environ['MINO_NEXUS_DATA_DIR']=root
        os.environ['MINO_NEXUS_DEV_DATA_DIR']=root
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH,ensure_db,session_scope
        assert DB_PATH.resolve().parent==Path(root).resolve()
        ensure_db()
        from hardening_fixture import task, SOURCE, AT
        from mino_nexus.contract.agent_workflow import transition,coverage
        from mino_nexus.contract.execution_report import has_formal_evidence
        from mino_nexus.contract.workflow_receipts import reduce_receipts,require_task_scope
        from mino_nexus.casework.workflow_gate import register_task,require_run_scope
        from mino_nexus.assistant import agent_workflow
        from mino_nexus.models.agent_workflow import AgentWorkflow
        from mino_nexus.casework import run_store,case_sources
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.core import protocol as P
        def check(label,action):
            action();checks.append({'scenario':label,'status':'passed'})
        def reject(action,reason=''):
            try: action()
            except ValueError as exc:
                assert not reason or reason in str(exc),(reason,str(exc))
            else: raise AssertionError('missing rejection: '+reason)
        initial=transition(None,'init','fixture-workflow',{'target_matrix': [{'case_ids': ['C1'], 'app_id':'fixture-app', 'platform':'android', 'environment':'test', 'surface':'', 'build':''}], 'scope':'Synthetic scope','project_id':'fixture-project',
            'source_read_id':'fixture-read','source':{'kind':'file','reference':'offline','content_hash':'b'*64},'expected_units':['C1'],
            'reuse_plan':{'ok':True,'env':'test','requirement':'REQ','scope':'full','case_count':1,'cases':{'C1':'tests/REQ/C1.py'},
                'source':{'content_sha256':'b'*64,'requirement_id':'REQ','sheet_id':'','range':'A1:T1','range_rows':1},'fixtures':[],'blockers':[]}},AT)[0]
        from hardening_fixture import attach_plan
        plan = {'review_ref':'offline', 'items':[{'id':'E1','source_ref':'E1','text':'READY is displayed','object':{'app_key':'sample','control':'','field':'text_present','text':'READY'},'triggers':[],'knowledge_refs':[]}]}
        initial['verification_plans'] = {'C1':plan}
        pass_task=attach_plan(task('pass-task'), plan);fail_task=attach_plan(task('fail-task',sn='offline-phone-2',status='fail'), plan)
        check('positive frozen receipt',lambda: assert_true(has_formal_evidence(pass_task['cases'][0],pass_task)))
        from mino_nexus.contract.business_report import normalize_test_report,validate_report_summary
        report=normalize_test_report(pass_task['cases'][0]['test_report'])
        assert report['context']['contract_hash']==pass_task['cases'][0]['contract_hash'] and report['items'][0]['obligations']
        for field in ('execution_contract','execution_evidence','contract_hash','source_text_hash'):
            case=deepcopy(pass_task['cases'][0]);case.pop(field)
            check('missing '+field+' cannot pass',lambda case=case: assert_true(not has_formal_evidence(case,pass_task)))
        case=deepcopy(pass_task['cases'][0]);case['inputs']={'changed':True}
        check('changed inputs reject evidence',lambda: assert_true(not has_formal_evidence(case,pass_task)))
        with session_scope() as db: db.add(AgentWorkflow(owner_user_id='fixture-owner',workflow_id='fixture-workflow',state=deepcopy(initial),revision=0,updated_at=AT))
        register_task('fixture-owner',pass_task);register_task('fixture-owner',fail_task)
        with session_scope() as db: state=deepcopy(db.get(AgentWorkflow,('fixture-owner','fixture-workflow')).state)
        dispositions,rows=reduce_receipts(state,{pass_task['run_id']:pass_task,fail_task['run_id']:fail_task},owner='fixture-owner')
        state.update(observed_dispositions=dispositions,execution_receipts=rows)
        check('mixed target PASS/FAIL never all green',lambda: assert_true(not coverage(state)['all_verified'] and dispositions['C1']=='product_mismatch'))
        foreign=deepcopy(pass_task);foreign['workflow_binding']['source_read_id']='another-read'
        check('foreign source cannot contribute',lambda: reject(lambda:require_task_scope(state,foreign,owner='fixture-owner'),'context_mismatch'))
        wrong=deepcopy(pass_task);wrong['app_id']='another-app'
        check('changed target cannot contribute',lambda: assert_true(reduce_receipts(state,{pass_task['run_id']:wrong},owner='fixture-owner')[0]['C1']!='verified'))
        combined = deepcopy(pass_task)
        combined['cases'].append(deepcopy(fail_task['cases'][0]))
        combined['cases'][1]['test_report']['context']['task_id'] = combined['run_id']
        mixed_state = deepcopy(initial)
        mixed_state['task_contexts'] = {'pass-task': {'sequence':1, 'admitted_at':AT, 'executions':[
            {'unit':'C1','sn':c['sn'],'target_id':c['execution_target_id'],'target':c['execution_contract']['target'],
             'contract_hash':P.execution_digest(c['execution_contract']),'script_commit':c['revision']} for c in combined['cases']]}}
        mixed, _ = reduce_receipts(mixed_state, {'pass-task':combined}, owner='fixture-owner')
        check('same task multi-target FAIL is not overwritten by PASS', lambda:assert_true(mixed['C1']=='product_mismatch'))
        for changes in ({'case_body_started':False}, {'resource_isolated':True}, {'execution_started':'unknown'}):
            altered=deepcopy(pass_task['cases'][0]); altered.update(changes)
            check('no body/isolated/unknown write never formal PASS '+str(changes), lambda altered=altered:assert_true(not has_formal_evidence(altered,pass_task)))
        partial=deepcopy(fail_task['cases'][0]);partial['execution_evidence']['atom_counts'].update(fail=0,not_run=1)
        from mino_nexus.contract.execution_evidence import judged
        check('partial failure cannot count as complete judgment',lambda:assert_true(not judged(partial,fail_task)))
        cross_owner=deepcopy(pass_task);cross_owner['owner_user_id']='another-owner'
        check('foreign owner cannot contribute', lambda:reject(lambda:require_task_scope(state,cross_owner,owner='fixture-owner'),'context_mismatch'))
        unsafe=deepcopy(initial)
        unsafe['observed_dispositions']={'C1':'product_mismatch'}
        unsafe['execution_receipts']={'C1':[{'task_id':'unsafe','target_id':'target','judged':True,'executed':True,
            'resource_isolated':False,'execution_started':'unknown','status':'failed','disposition':'product_mismatch'}]}
        check('stopped worker does not close unknown business write',lambda:assert_true(not coverage(unsafe)['testing_closed']
            and coverage(unsafe)['next_actions'][0]['action']=='reconcile_original_attempt'))
        from mino_nexus.contract.execution_report import task_report
        partial_doc=deepcopy(combined)
        partial_doc['cases'][1]['execution_evidence']['atom_counts'].update(fail=0,not_run=1)
        statistics=task_report(partial_doc)['formal']
        check('partial failures never inflate pass rate to 100 percent',lambda:assert_true(statistics['pass_rate']==50
            and statistics['fully_judged']==1 and statistics['judged']==2))
        # Approved corrections are never top-k filtered; pending revisions are not authority.
        from mino_nexus.models.knowledge_revision import KnowledgeRevision
        from mino_nexus.casework.execution_contracts import freeze_contracts
        with session_scope() as db:
            for ident, status in [('approved-correction','approved'),('pending-correction','pending')]:
                snapshot={'status':status,'kind':'correction','content':'Read hover state','binding':{'case_ids':['C1']}}
                db.add(KnowledgeRevision(id=ident,project_id='fixture-project',knowledge_id=ident,revision=1,
                    kind='correction',status=status,feature_id='',requirement_uid='',content_hash=P.execution_digest(snapshot),
                    snapshot=snapshot,created_by='fixture-owner',created_at=AT))
        frozen=task('freeze');frozen['quality_binding']={};frozen['expected_build']='';frozen['environment_baseline_digest']='e'*64
        from mino_nexus.models.quality_context import QualityContext, QualityContextRead
        from mino_nexus.knowledge.quality_memory import public
        with session_scope() as db:
            item = public(db.get(KnowledgeRevision, 'approved-correction'))
            db.add(QualityContext(id='fixture-pack',project_id='fixture-project',requirement_uid='',request_id='fixture',request_hash='f'*64,content_hash='f'*64,
                manifest={'target':{'app_id':'fixture-app','platform':'android','environment':'test','surface':'','build':''}},sections={'rules':[],'memories':[item]},created_by='fixture-owner',created_at=AT))
            db.add(QualityContextRead(owner_user_id='fixture-owner',context_id='fixture-pack',revision_id=item['revision_id'],content_hash=item['content_hash'],context_hash='f'*64,read_at=AT))
        frozen['quality_binding'] = {'context_id':'fixture-pack'}
        memory_plan = deepcopy(plan);memory_plan['items'][0]['knowledge_refs'] = [item['revision_id']]
        frozen['workflow_binding']['verification_plans'] = {'C1':memory_plan}
        freeze_contracts(frozen,case_sources={'C1':{'text':SOURCE,'text_hash':P.execution_digest(SOURCE)}})
        refs=frozen['cases'][0]['execution_contract']['knowledge']['required_refs']
        check('latest approved correction frozen; pending memory excluded',lambda:assert_true(refs==['approved-correction']))
        forged=deepcopy(frozen['cases'][0]['execution_contract']);forged['knowledge']['items'][0]['content']='fabricated'
        check('knowledge content hash rejects mutation',lambda:reject(lambda:P.validate_case_execution_contract(forged),'knowledge_hash_mismatch'))
        # A future admission reopens a previous passing target before an outcome exists.
        retry=attach_plan(task('retry',sn='offline-phone'), plan);retry['cases'][0]['status']='pending'
        register_task('fixture-owner',retry)
        with session_scope() as db: pending=deepcopy(db.get(AgentWorkflow,('fixture-owner','fixture-workflow')).state)
        check('new admission immediately reopens completion',lambda: assert_true(not coverage(pending)['testing_closed']))
        # Deferral cannot close 80 unexecuted cases and retains the entire batch queue.
        large=transition(None,'init','large',{'target_matrix': [{'case_ids': [f'C{i:02}' for i in range(80)], 'app_id':'fixture-app', 'platform':'android', 'environment':'test', 'surface':'', 'build':''}], 'scope':'80 synthetic cases','source_read_id':'fixture-read','source':{'kind':'file','reference':'offline'},'expected_units':[f'C{i:02}' for i in range(80)]},AT)[0]
        large,_=transition(large,'start','large',{'attempt_id':'defer','unit':'C00','stage':'analysis','action':'Investigate'},AT)
        reject(lambda:transition(large,'finish','large',{'attempt_id':'defer','outcome':'deferred'},AT))
        large,_=transition(large,'finish','large',{'attempt_id':'defer','outcome':'deferred','blocker':'sample absent','evidence':['fixture']},AT)
        check('deferral keeps all 80 queued',lambda: assert_true(not coverage(large)['testing_closed'] and len(coverage(large)['next_actions'])==80))
        for kind,action in [('script_repair','repair_script'),('precondition_creatable','prepare_data'),('accepted_difference','review_difference')]:
            sample=deepcopy(initial);sample['observed_dispositions']={'C1':kind}
            check(kind+' remains actionable',lambda sample=sample,action=action: assert_true(coverage(sample)['next_actions'][0]['action']==action))
        matrix=[{'case_ids':['C1'],'app_id':'fixture-app','platform':'android','environment':'test','surface':'','build':''}]
        check('invalid matrix shape',lambda:reject(lambda:transition(None,'init','invalid',{'scope':'invalid','source_read_id':'x','source':{'kind':'file','reference':'x'},'expected_units':['C1'],'target_matrix':[{'case_ids':[{}]}]},AT)))
        # Source reads must bind an immutable original, not the mutable ProjectCase.
        from mino_nexus.models.case_source import CaseSource,CaseSourceRead,CaseSourceRow
        from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
        with session_scope() as db:
            db.add(CaseSource(source_id='source',project_id='fixture-project',owner_user_id='fixture-owner',generation=1,kind='file',configuration={'path':'fixture.csv'},content_digest='b'*64))
            db.add(CaseSourceRead(read_id='fixture-read',source_id='source',generation=1,status='succeeded',created_at=AT,
                receipt={'source_id':'source','read_id':'fixture-read','generation':1,'complete':True,'content_hash':'b'*64,'units':['C1']}))
            db.add(CaseSourceRow(source_id='source',external_case_no='C1',case_id='internal-c1',content_digest='b'*64))
            db.add(CaseSourceSnapshot(read_id='fixture-read',project_id='fixture-project',source_id='source',generation=1,content_hash='b'*64,configuration={},created_at=AT,
                rows=[{'number':'C1','fields':{'precondition':SOURCE['preconditions'],'steps_raw':SOURCE['steps'],'expected_raw':SOURCE['expectations']}}]))
        with patch.object(case_sources,'owned',return_value='fixture-owner'):
            read=case_sources.resolve_successful_read('fixture-read','fixture-owner')
            check('frozen original read hash',lambda: assert_true(read['case_sources']['C1']['text_hash']==P.execution_digest(SOURCE)))
            with session_scope() as db:
                row = db.get(AgentWorkflow, ('fixture-owner','fixture-workflow'))
                state = deepcopy(row.state)
                from mino_nexus.contract.workflow_results import source_index
                state['obligation_index'] = source_index(read['case_sources'])
                state['verification_plans'] = {'C1': {'review_ref':'offline', 'items':[{'id':'E1','source_ref':'E1','text':'READY is displayed','object':{'app_key':'sample','control':'','field':'text_present','text':'READY'},'triggers':[],'knowledge_refs':[]}]}}
                row.state = state
            require_run_scope('fixture-owner','fixture-workflow',project_id='fixture-project',targets=[{'case_ids':['C1']}],environment='test')
            from mino_nexus.casework.workflow_gate import RunScopeRejected
            def out_of_selection():
                try: require_run_scope('fixture-owner','fixture-workflow',project_id='fixture-project',targets=[{'case_ids':['C1','B']}],environment='test')
                except RunScopeRejected as exc:
                    assert exc.reason_code=='case_not_in_selection_scope',exc.reason_code
                else: raise AssertionError('missing rejection: case_not_in_selection_scope')
            check('expanded scope rejects out-of-range B',out_of_selection)
        # Atomic persistence: a rejected target may not leave a live run awaiting recovery.
        invalid=task('invalid-admission');invalid['cases'][0]['execution_contract']['target']['environment']='other'
        invalid['cases'][0]['execution_contract']['verification_plan'] = state['verification_plans']['C1']
        with patch('mino_nexus.resources.device_admission.admit_in_transaction',return_value=None):
            reject(lambda:run_store._upsert_run(invalid),'workflow_target_scope_mismatch')
            with execution_user('fixture-owner'): assert run_store.get('invalid-admission') is None
        checks.append({'scenario':'atomic run/workflow admission rollback','status':'passed'})
        # Real service projection uses identical reduction for get and finish.
        with patch('mino_nexus.casework.run_store.get',side_effect=lambda tid:{'pass-task':pass_task,'fail-task':fail_task,'retry':retry}.get(tid)):
            view=agent_workflow.operate('fixture-owner','fixture-workflow','get',{})
            check('workflow service cannot project mixed outcomes as complete',lambda: assert_true(not view['coverage']['all_verified']))
        # Dispatch fields and scope second pass are wired through production AST, not just helper APIs.
        from mino_nexus.api.rCaseRunner import RunRequest
        assert RunRequest(app_id='fixture-app',expected_build='2.0').expected_build=='2.0'
        for file in ('loop/scout_record_tasks.py','loop/script_dispatch.py'):
            tree=ast.parse((Path('mino_nexus')/file).read_text())
            calls=[n for n in ast.walk(tree) if isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute) and n.func.attr=='ScriptRun']
            assert any({'expected_build','execution_contract'} <= {k.arg for k in n.keywords} for n in calls),file
        checks.append({'scenario':'HTTP and both dispatches preserve build/contract fields (AST wiring)','status':'passed'})
        tree=ast.parse(Path('mino_nexus/loop/case_runner.py').read_text())
        scopes=[n.lineno for n in ast.walk(tree) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=='require_run_scope']
        expansion=[n.lineno for n in ast.walk(tree) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=='expand_script_targets']
        assert scopes and max(scopes)>max(expansion)
        checks.append({'scenario':'runner rechecks scope after script expansion (AST wiring)','status':'passed'})
        # malformed containers must fail deterministically, never incidental TypeError.
        malformed=deepcopy(pass_task['cases'][0]['execution_contract']);malformed['knowledge']['required_refs']=[{}]
        check('protocol rejects malformed knowledge',lambda:reject(lambda:P.validate_case_execution_contract(malformed),'knowledge_invalid'))
        if '--scout-fixtures' in sys.argv:
            exported=json.loads(Path(sys.argv[sys.argv.index('--scout-fixtures')+1]).read_text())
            for item in exported:
                payload,summary=item['payload'],item['summary']
                summary['test_report']=normalize_test_report(summary['test_report'])
                validate_report_summary(summary,payload)
                case={**summary,'inputs':payload.get('inputs') or {},'execution_contract':payload['execution_contract'],'record_source':'scout'}
                doc={'task_id':payload['task_id'],'app_id':payload['execution_contract']['target']['app_id'],'env_profile':payload['execution_contract']['target']['environment']}
                assert has_formal_evidence(case,doc)==(summary['status']=='pass'),summary
            checks.append({'scenario':'actual Scout summary serialization accepted by Nexus; genuine failure retained','status':'passed'})
    print(json.dumps({'scope':'offline state contracts and isolated temporary Nexus database','checks':checks},ensure_ascii=False,indent=2))


def assert_true(value):
    assert value


if __name__=='__main__': main()
