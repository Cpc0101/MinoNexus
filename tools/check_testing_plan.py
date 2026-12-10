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
        from mino_nexus.api.rCaseRunner import router as case_router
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
        canonical['source_positions'] = {cid: {'row': index + 2, 'sheet_id': ''} for index, cid in enumerate(['A', 'B'])}
        decisions = [{'case_id':cid,'status':'applicable','reason':'','reference':''} for cid in ['A','B']]
        raw = {'version':1,'review_ref':'fixture-user-scope','ordering':'priority', 'scopes':[{'target':target,'cases':decisions}],
            'parts':[{'part_id':'suite','title':'用例全量','kind':'case_suite','priority':10,'depends_on':[], 'target':target,
                'script_commit':'a'*40,'dataset_ref':'fixture-source','rows':[{'id':cid,'case_id':cid,'inputs':{}} for cid in ['A','B']], 'case_wall_budget_sec':0, 'max_full_runs':3}]}
        reuse={'ok':True,'env':'test','requirement':'REQ','scope':'environment','case_count':2,'cases':{cid:'tests/REQ/'+cid+'.py' for cid in ['A','B']},'selected':['A','B'],
            'source':{'content_sha256':'b'*64,'read_id':'fixture-read','expected_units':['A','B'],'requirement_id':'REQ'},'identity':[],'fixtures':[],'blockers':[],'questions':[],'next_action':'run'}
        args = {'scope':'offline plan','source_read_id':'fixture-read','target_matrix':[{**target,'case_ids':['A','B']}],'testing_plan':raw,'reuse_plan':reuse}
        state = transition(None,'init','fixture-workflow',{**args,**{'source':canonical['source'],'expected_units':['A','B'],'project_id':'fixture-project','requirement_id':'REQ','case_sources':canonical['case_sources']}},'2026-12-01T00:00:00Z')[0]
        grown_plan = deepcopy(state)
        grown_plan['testing_plan_history'] = [deepcopy(state['testing_plan']) for _ in range(100)]
        revision_action = {'action': 'revise_script', 'request_id': 'fresh-after-100',
            'expected_revision': 0, 'part_id': 'suite', 'script_commit': 'c' * 40,
            'reference': 'fixture-source-preserving-repair', 'note': 'New proven script repair'}
        update(grown_plan, revision_action, '2026-12-01T00:00:01Z')
        check('100 prior repairs do not block a new audited repair', len(grown_plan['testing_plan_history']) == 101)
        check('repair history preserves original manifest', grown_plan['testing_plan_history'][0] == state['testing_plan'])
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
                revision = db.get(AgentWorkflow, ('fixture-owner', 'fixture-workflow')).revision
                run_count = db.query(AppRegressionRun).count()
            # An unrelated SQLite writer must not delay a pure control query.
            with session_scope(immediate=True) as writer:
                for request in ('control-query-one', 'control-query-two'):
                    observed = client.post(base + '/execution', json={'execution': {
                        'action': 'query', 'request_id': request, 'expected_revision': 0, 'note': 'observe'}})
                    check('read control during reserved writer ' + request, observed.status_code == 200)
                row = writer.get(AgentWorkflow, ('fixture-owner', 'fixture-workflow'))
                check('control query does not advance revisions or history', row.state == snapshot and row.revision == revision)
            rerun_query = [('section', 'execution'), ('rerun_case_ids', 'A'), ('rerun_case_ids', 'B'),
                           ('rerun_request_id', 'operator-retest-1')]
            check('default closed view still filters historical failure',
                  client.get(base, params={'section': 'execution'}).json()['data']['next_action']['action'] == 'report')
            response = client.get(base, params=rerun_query)
            check('explicit ordered rerun query accepted', response.status_code == 200)
            retest = response.json()['data']['next_action']
            check('settled failed part exposes full fixed manifest', retest['action'] == 'run_full_manifest'
                  and retest['run']['script_targets'][0]['case_ids'] == ['A', 'B']
                  and retest['run']['case_matrix'] == {'A': [{'id': 'A', 'inputs': {}}], 'B': [{'id': 'B', 'inputs': {}}]}
                  and retest['run']['revision'] == full['revision'] and response.json()['data']['pending'] == 2)
            check('rerun query idempotent without task history salt',
                  client.get(base, params=rerun_query).json()['data']['next_action'] == retest)
            alternate = client.get(base, params=[(k, 'operator-retest-2' if k == 'rerun_request_id' else v)
                                                 for k, v in rerun_query]).json()['data']['next_action']
            check('new explicit request yields new client ID', alternate['client_request_id'] != retest['client_request_id'])
            for values in (
                {'section': 'execution', 'rerun_case_ids': ['A']},
                {'section': 'execution', 'rerun_request_id': 'without-cases'},
                {'section': 'execution', 'rerun_case_ids': ['B', 'A'], 'rerun_request_id': 'unordered'},
                {'section': 'execution', 'rerun_case_ids': ['outside'], 'rerun_request_id': 'wrong-scope'},
                {'section': 'execution', 'rerun_case_ids': ['A', 'A'], 'rerun_request_id': 'duplicate'},
                {'section': 'receipts', 'rerun_case_ids': ['A'], 'rerun_request_id': 'wrong-section'},
                {'section': 'execution', 'rerun_case_ids': ['A'], 'rerun_request_id': 'report-query', 'report_id': report['report_id']},
                {'section': 'execution', 'rerun_case_ids': ['A'], 'rerun_request_id': 'cursor-query', 'cursor': 'old'},
            ):
                check('invalid rerun query rejected ' + values.get('rerun_request_id', 'missing-ID'),
                      client.get(base, params=values).status_code == 422)
            subset = client.get(base, params={'section': 'execution', 'rerun_case_ids': ['A'],
                                             'rerun_request_id': 'subset'}).json()['data']['next_action']
            check('rerun never silently widens authorized batch',
                  subset['action'] == 'run_formal' and subset['run']['script_targets'][0]['case_ids'] == ['A']
                  and subset['run']['rerun_base_run_id'] == 'full-failed')
            ordered = client.get(base, params={'section': 'execution', 'rerun_case_ids': ['B', 'A'],
                'rerun_request_id': 'physical-order', 'case_order': 'source_desc'}).json()['data']['next_action']
            check('physical order exposes one frozen case without widening',
                  ordered['action'] == 'run_formal' and ordered['run']['script_targets'][0]['case_ids'] == ['B'])
            with session_scope() as db:
                check('rerun GET dispatches and persists nothing', db.query(AppRegressionRun).count() == run_count
                      and db.get(AgentWorkflow, ('fixture-owner', 'fixture-workflow')).revision == revision
                      and db.get(AgentWorkflow, ('fixture-owner', 'fixture-workflow')).state == snapshot)
                from mino_nexus.assistant.workflow_execution_view import project
                view_args = {'section': 'execution', 'rerun_case_ids': ['A', 'B'], 'rerun_request_id': 'operator-retest-1'}
                for flag in ('resource_isolated', 'business_baseline_pending', 'execution_started', 'status'):
                    unsafe_rerun = deepcopy(snapshot)
                    receipt = unsafe_rerun['testing_run_receipts']['partial-a'][0]
                    receipt[flag] = 'unknown' if flag == 'execution_started' else 'running' if flag == 'status' else True
                    projected = project(unsafe_rerun, {'revision': revision, 'coverage': coverage(snapshot)},
                                        owner='fixture-owner', db=db, args=view_args)
                    expected = 'wait_formal' if flag == 'status' else 'blocked'
                    check('rerun reconciles every original part attempt ' + flag, projected['next_action']['action'] == expected)
                active_rerun = deepcopy(snapshot)
                active_rerun['attempts'] = [{'unit': 'B', 'attempt_id': 'active', 'stage': 'verification', 'outcome': ''}]
                active_view = project(active_rerun, {'revision': revision, 'coverage': coverage(snapshot)},
                                      owner='fixture-owner', db=db, args=view_args)
                check('rerun does not bypass active peer in full manifest',
                      active_view['next_action']['reason_code'] == 'workflow_attempt_in_progress')
                dependency_rerun = deepcopy(snapshot)
                dependency_rerun['dependencies'] = [{'unit': 'B', 'status': 'unknown'}]
                dependency_view = project(dependency_rerun, {'revision': revision, 'coverage': coverage(snapshot)},
                                          owner='fixture-owner', db=db, args=view_args)
                check('rerun retains admission dependency guard',
                      dependency_view['next_action']['reason_code'] == 'testing_plan_part_not_ready')
                ambiguous_rerun = deepcopy(snapshot)
                ambiguous_rerun['testing_plan']['parts'].append({**deepcopy(ambiguous_rerun['testing_plan']['parts'][0]),
                                                                'part_id': 'other-part'})
                ambiguous_view = project(ambiguous_rerun, {'revision': revision, 'coverage': coverage(snapshot)},
                                         owner='fixture-owner', db=db, args=view_args)
                check('rerun never guesses between multiple sealed manifests',
                      ambiguous_view['next_action']['reason_code'] == 'workflow_rerun_part_ambiguous')
                wrong_revision = deepcopy(snapshot)
                wrong_revision['reuse_plan']['envs']['test']['script_revision'] = 'd' * 40
                wrong_revision_view = project(wrong_revision, {'revision': revision, 'coverage': coverage(snapshot)},
                                              owner='fixture-owner', db=db, args=view_args)
                check('rerun checks actual pinned reuse revision against sealed part',
                      wrong_revision_view['next_action']['reason_code'] == 'workflow_reuse_plan_script_revision_mismatch')
            new_run = make_run('authorized-rerun', ['A', 'B'])
            new_run['client_request_id'] = retest['client_request_id']
            check('existing production admission supports settled full-part rerun', admission(snapshot, new_run)['full_manifest'])
            register_task('fixture-owner', new_run)
            from mino_nexus.models.run_admission import RunAdmission
            with session_scope() as db:
                db.add(AppRegressionRun(run_id='authorized-rerun', owner_user_id='fixture-owner', app_id='fixture-app', payload=new_run))
                db.add(RunAdmission(id='fixture-rerun-admission', owner_user_id='fixture-owner',
                    request_id=retest['client_request_id'], request_digest='fixture', run_id='authorized-rerun'))
            already = client.get(base, params=rerun_query).json()['data']['next_action']
            check('same rerun request resolves original admission after settlement',
                  already['action'] == 'report' and already['rerun_completed'] and already['task_id'] == 'authorized-rerun'
                  and already['client_request_id'] == retest['client_request_id'])
            with session_scope() as db:
                admitted_state = deepcopy(db.get(AgentWorkflow, ('fixture-owner', 'fixture-workflow')).state)
                from mino_nexus.contract.workflow_receipts import reduce_receipts
                admitted_runs = {**runs, 'full': full, 'full-failed': failed_run, 'authorized-rerun': new_run}
                admitted_state['observed_dispositions'], admitted_state['execution_receipts'] = reduce_receipts(
                    admitted_state, admitted_runs, owner='fixture-owner')
                sync_receipts(admitted_state, admitted_runs, 'fixture-owner')
                check('reviewed rerun repeated query reaches deterministic report',
                      client.get(base, params=rerun_query).json()['data']['next_action'] == already)
                for flag, value in (('judged', False), ('evidence_bound', False), ('executed', False),
                                    ('receipt_id', ''), ('script_repair_stale', True), ('script_commit', 'd' * 40),
                                    ('target', {**target, 'environment': 'other'})):
                    unreviewed = deepcopy(admitted_state)
                    unreviewed['testing_run_receipts']['authorized-rerun'][0][flag] = value
                    guarded = project(unreviewed, {'revision': revision, 'coverage': coverage(unreviewed)},
                                      owner='fixture-owner', db=db, args=view_args)
                    check('settled rerun still requires receipt evidence ' + flag + ': ' + str(guarded['next_action']),
                          guarded['next_action']['action'] == 'review_formal' and guarded['pending'] == 2
                          and not guarded['writeback_candidates'])
                supplied_summary = {**summary(admitted_state), 'revision': revision}
                with patch('mino_nexus.assistant.workflow_work_package.build', return_value={'fixture': 'canonical'}) as builder:
                    project(admitted_state, supplied_summary, owner='fixture-owner', db=db,
                            args={**view_args, 'section': 'work_package'})
                    check('work package reuses caller canonical summary without recalculation',
                          builder.call_args.kwargs['workflow_summary'] is supplied_summary)
                superseded = deepcopy(admitted_state)
                superseded['task_contexts']['newer-full'] = {**superseded['task_contexts']['authorized-rerun'], 'sequence': 999}
                superseded['testing_run_receipts']['newer-full'] = deepcopy(superseded['testing_run_receipts']['authorized-rerun'])
                for r in superseded['testing_run_receipts']['newer-full']:
                    r.update(task_id='newer-full', receipt_id='newer-' + r['unit'])
                switched = project(superseded, {'revision': revision, 'coverage': coverage(superseded)},
                                   owner='fixture-owner', db=db, args=view_args)['next_action']
                check('superseded rerun explicitly transitions to current review without redispatch',
                      switched['reason_code'] == 'rerun_review_requires_current_workflow_review'
                      and 'rerun_request_id' not in switched['required_action']['arguments']
                      and 'rerun_case_ids' not in switched['required_action']['arguments'])
                from mino_nexus.models.workflow_sheet_writeback import WorkflowSheetWriteback
                from mino_nexus.assistant.workflow_sheet_writeback import receipt_identity
                sheet_source = deepcopy(canonical)
                sheet_source['source'].update(kind='sheets', spreadsheet_token='workbook', sheet_id='tab')
                for pos in sheet_source['source_positions'].values():
                    pos['sheet_id'] = 'tab'
                sheet_state = deepcopy(admitted_state)
                sheet_state['source'] = deepcopy(sheet_source['source'])
                sheet_summary = {'revision': revision, 'coverage': coverage(sheet_state)}
                def sheet_view():
                    with patch('mino_nexus.casework.case_sources.resolve_successful_read', return_value=sheet_source):
                        return project(sheet_state, sheet_summary, owner='fixture-owner', db=db,
                                       args={**view_args, 'limit': 1})
                initial_sheet = sheet_view()
                check('reviewed rerun exposes fresh writeback not infinite formal review',
                      initial_sheet['next_action']['action'] == 'writeback' and initial_sheet['pending'] == 2
                      and not initial_sheet['next_action'].get('rerun_completed')
                      and initial_sheet['writeback_candidates'][0]['task_ids'] == ['authorized-rerun'])
                records = []
                for cid in ['A', 'B']:
                    candidate = sheet_view()['writeback_candidates'][0]
                    check('pending rerun counts unconfirmed units before preview truncation ' + cid,
                          sheet_view()['pending'] == (2 if cid == 'A' else 1))
                    check('bounded writeback preview advances to next unconfirmed row ' + cid, candidate['case_id'] == cid)
                    ident = receipt_identity('fixture-owner', 'fixture-workflow', cid, 'fixture-read', candidate['receipt_set_hash'])
                    stored = WorkflowSheetWriteback(id=ident, slot='fixture-slot-' + cid, owner_user_id='fixture-owner',
                        workflow_id='fixture-workflow', case_id=cid, status='unknown', binding=deepcopy(candidate),
                        reason_code='fixture-timeout', updated_at='2026-12-01T00:00:01Z')
                    db.add(stored); db.flush(); records.append(stored)
                    uncertain = sheet_view()['next_action']
                    check('unknown rerun writeback uses original read-only receipt ' + cid,
                          uncertain['action'] == 'reconcile_writeback'
                          and uncertain['required_action']['tool'] == 'integration_entries'
                          and uncertain['required_action']['receipt_context']['reconciles_request_id'] == ident)
                    stored.status = 'confirmed'; db.flush()
                final_sheet = sheet_view()
                check('confirmed rerun writebacks terminate with stable report',
                      final_sheet['next_action']['action'] == 'report' and final_sheet['pending'] == 0 and sheet_view() == final_sheet)
                prior_write = WorkflowSheetWriteback(id='older-unknown', slot='fixture-slot-A', owner_user_id='fixture-owner',
                    workflow_id='fixture-workflow', case_id='A', status='unknown', binding=deepcopy(records[0].binding),
                    reason_code='prior-timeout', updated_at='2026-12-01T00:00:00Z')
                db.add(prior_write); db.flush()
                check('confirmed current receipt cannot bypass earlier unknown slot write',
                      sheet_view()['next_action']['required_action']['receipt_context']['reconciles_request_id'] == 'older-unknown')
                db.delete(prior_write)
                for row in records:
                    db.delete(row)
                db.flush()
                for missing in ('receipts', 'context'):
                    incomplete = deepcopy(admitted_state)
                    incomplete['testing_run_receipts'].pop('authorized-rerun', None)
                    if missing == 'context':
                        incomplete['task_contexts'].pop('authorized-rerun')
                    original_view = project(incomplete, {'revision': revision, 'coverage': coverage(admitted_state)},
                                            owner='fixture-owner', db=db, args=view_args)
                    original = original_view['next_action']
                    check('unresolved admitted rerun pending survives historical closure ' + missing, original_view['pending'] == 2)
                    check('admitted rerun with missing ' + missing + ' retains original request',
                          original['action'] == ('wait_formal' if missing == 'receipts' else 'blocked')
                          and original['task_id'] == 'authorized-rerun'
                          and original['client_request_id'] == retest['client_request_id'])
            over_budget = client.get(base, params=[(k, 'operator-retest-3' if k == 'rerun_request_id' else v)
                                                  for k, v in rerun_query]).json()['data']['next_action']
            check('rerun projection obeys max_full_runs', over_budget['reason_code'] == 'testing_plan_retry_budget_exhausted')
            check('rerun budget returns explicit recovery action', over_budget['required_action']['action'] == 'adjust_budget')
            current = client.get(base).json()['data']
            adjust = {'action': 'adjust_budget', 'request_id': 'approved-rerun-budget',
                      'expected_revision': current.get('budget_control', {}).get('revision', 0),
                      'part_id': 'suite', 'max_full_runs': None, 'reference': 'fixture-owner-review',
                      'note': 'Resume without resetting the admitted history'}
            changed = client.post(base+'/execution', json={'execution': adjust})
            check('same-workflow budget adjustment succeeds', changed.status_code == 200)
            check('budget adjustment is idempotent',
                  client.post(base+'/execution', json={'execution': adjust}).status_code == 200)
            check('stale budget adjustment rejected',
                  client.post(base+'/execution', json={'execution': {**adjust, 'request_id': 'stale-adjustment'}}).status_code == 422)
            check('budget override preserves the locked plan',
                  changed.json()['data']['testing_plan']['plan_hash'] == current['testing_plan']['plan_hash'])
            resumed = client.get(base, params=[(k, 'operator-retest-3' if k == 'rerun_request_id' else v)
                                               for k, v in rerun_query]).json()['data']['next_action']
            check('budget adjustment unblocks the exact retest', resumed['action'] == 'run_full_manifest')
            from mino_nexus.api.deps import current_session as case_session
            from mino_nexus.platform.identity import execution_user
            lookup_app = FastAPI()
            lookup_app.include_router(case_router)
            lookup_app.dependency_overrides[case_session] = lambda: {'user_id': 'fixture-owner'}

            @lookup_app.middleware('http')
            async def fixture_principal(request, call_next):
                with execution_user(request.headers['x-fixture-owner']):
                    return await call_next(request)

            with TestClient(lookup_app) as lookup:
                route = '/case-runner/requests/' + retest['client_request_id']
                found = lookup.get(route, headers={'x-fixture-owner': 'fixture-owner'})
                check('original task admission recovered read-only', found.status_code == 200
                      and found.json()['data']['run_id'] == 'authorized-rerun')
                check('admission lookup is owner scoped',
                      lookup.get(route, headers={'x-fixture-owner': 'unrelated-owner'}).status_code == 404)
            history = client.get(base, params={'section': 'reports', 'report_id': report['report_id']})
            check('rerun preserves sealed historical report', history.status_code == 200)
            get_schema = next(t['inputSchema'] for t in _catalog_payload() if t['name'] == 'agent_workflow_get')
            from mino_nexus.assistant.assistant_tools import all_tools
            raw_schema = next(t['params_schema'] for t in all_tools() if t['id'] == 'agent.workflow.get')
            from jsonschema import ValidationError, validate
            validate({'workflow_id': 'fixture-workflow', 'section': 'execution',
                      'rerun_case_ids': ['A', 'B'], 'rerun_request_id': 'operator-retest-1'}, raw_schema)
            for invalid in (
                {'rerun_case_ids': ['A']}, {'rerun_request_id': 'missing-list'},
                {'rerun_case_ids': ['A'], 'rerun_request_id': ''},
                {'rerun_case_ids': ['A', 'A'], 'rerun_request_id': 'duplicate'},
                {'rerun_case_ids': 'A', 'rerun_request_id': 'wrong-type'},
            ):
                try:
                    validate({'workflow_id': 'fixture-workflow', 'section': 'execution', **invalid}, raw_schema)
                except ValidationError:
                    check('raw rerun schema rejects ' + str(invalid), True)
                else:
                    raise AssertionError('invalid rerun schema accepted: ' + str(invalid))
            check('MCP schema advertises ordered explicit live rerun structure',
                  raw_schema['properties']['rerun_case_ids']['uniqueItems']
                  and get_schema['properties']['rerun_case_ids']['type'] == 'array'
                  and get_schema['allOf'][0]['then']['required'] == ['rerun_case_ids', 'rerun_request_id', 'section'])
            # Source-sized authorization is independent of the bounded output preview.
            many_ids = ['C' + str(i).zfill(3) for i in range(233)]
            many_source = deepcopy(canonical)
            many_source['expected_units'] = many_ids
            many_source['case_sources'] = {cid: {'text': {**source_text, 'case_id': cid},
                'text_hash': digest({**source_text, 'case_id': cid})} for cid in many_ids}
            many_source['source_positions'] = {cid: {'sheet_id': '', 'row': i + 2} for i, cid in enumerate(many_ids)}
            many_raw = deepcopy(raw)
            many_raw['scopes'][0]['cases'] = [{'case_id': cid, 'status': 'applicable', 'reason': '', 'reference': ''} for cid in many_ids]
            many_raw['parts'][0]['rows'] = [{'id': cid, 'case_id': cid, 'inputs': {}} for cid in many_ids]
            many_reuse = deepcopy(reuse)
            many_reuse.update(case_count=len(many_ids), cases={cid: 'tests/REQ/' + cid + '.py' for cid in many_ids}, selected=many_ids)
            many_reuse['source']['expected_units'] = many_ids
            many_state = transition(None, 'init', 'large-workflow', {**args, 'testing_plan': many_raw,
                'reuse_plan': many_reuse, 'source': many_source['source'], 'expected_units': many_ids,
                'case_sources': many_source['case_sources'], 'project_id': 'fixture-project', 'requirement_id': 'REQ',
                'target_matrix': [{**target, 'case_ids': many_ids}]}, '2026-12-01T00:00:00Z')[0]
            many_state['verification_plans'] = {cid: deepcopy(plan) for cid in many_ids}
            with session_scope() as db:
                db.add(AgentWorkflow(owner_user_id='fixture-owner', workflow_id='large-workflow', state=many_state,
                                    revision=1, updated_at='2026-12-01T00:00:00Z'))
            many_run = make_run('large-original', many_ids)
            many_run['workflow_binding'].update(workflow_id='large-workflow', plan_hash=many_state['testing_plan']['plan_hash'])
            for case in many_run['cases']:
                case['execution_contract']['workflow_id'] = 'large-workflow'
                attach_plan({'cases': [case]}, plan)
            register_task('fixture-owner', many_run)
            with session_scope() as db:
                db.add(AppRegressionRun(run_id='large-original', owner_user_id='fixture-owner', app_id='fixture-app', payload=many_run))
            many_query = {'workflow_id': 'large-workflow', 'section': 'execution', 'rerun_case_ids': many_ids,
                          'rerun_request_id': 'large-retest', 'limit': 1}
            validate(many_query, raw_schema)
            from mino_nexus.assistant.workflow_execution_view import validate_rerun_query
            check('233-case rerun authorization accepted by projection validator', validate_rerun_query(many_query) == many_ids)
            with patch('mino_nexus.casework.case_sources.resolve_successful_read', return_value=many_source):
                many_response = client.get('/assistant/workflows/large-workflow', params={k: v for k, v in many_query.items() if k != 'workflow_id'})
                check('HTTP accepts whole 233-case sealed part with bounded output', many_response.status_code == 200)
                many_view = many_response.json()['data']
                check('large rerun manifest remains complete and stable, not shrunk to preview limit',
                      len(many_view['items']) == 1 and many_view['selected'] == many_view['pending'] == 233
                      and many_view['next_action']['run']['script_targets'][0]['case_ids'] == many_ids
                      and len(many_view['next_action']['run']['case_matrix']) == 233
                      and client.get('/assistant/workflows/large-workflow', params={k: v for k, v in many_query.items() if k != 'workflow_id'}).json()['data'] == many_view)
            boundary = {**many_query, 'rerun_case_ids': ['ID' + str(i) for i in range(1000)]}
            validate(boundary, raw_schema)
            check('1000 source-ID maximum accepted', len(validate_rerun_query(boundary)) == 1000)
            oversized = {**boundary, 'rerun_case_ids': boundary['rerun_case_ids'] + ['overflow']}
            reject('1001 IDs rejected by projection', lambda: validate_rerun_query(oversized), 'workflow_rerun_case_ids_invalid')
            check('1001 IDs rejected by HTTP', client.get(base, params={k: v for k, v in oversized.items() if k != 'workflow_id'}).status_code == 422)
            try:
                validate(oversized, raw_schema)
            except ValidationError:
                check('1001 IDs rejected by MCP schema', True)
            else:
                raise AssertionError('MCP schema accepted oversized authorization')
            unsafe=deepcopy(snapshot);unsafe['testing_run_receipts']['partial-a'][0]['resource_isolated']=True
            check('unknown historical write prevents closure',not progress(unsafe)['testing_closed'])
            retry=deepcopy(snapshot)
            retry['task_contexts']['budget-third']={**retry['task_contexts']['full-failed'],'sequence':99}
            reject('full-run retry budget enforced',lambda:admission(retry,make_run('over-budget',['A','B'])),'retry_budget_exhausted')
            unlimited = deepcopy(retry)
            unlimited['testing_plan']['parts'][0].pop('max_full_runs')
            check('omitted limit admits another full run',
                  admission(unlimited, make_run('no-inferred-budget', ['A','B']))['full_manifest'])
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
            changed=client.post(base+'/execution',json={'execution':{'action':'revise_script','request_id':'repair','expected_revision':adjust['expected_revision']+1,'part_id':'suite','script_commit':'c'*40,'reference':'fixture repair','note':'locator only'}})
            check('script revision creates fresh generation',changed.status_code==200)
            view=client.get(base).json()['data']
            check('old pass cannot close repaired generation',not view['coverage']['testing_closed'])
            with session_scope() as db:
                report_row=db.get(WorkflowReport,('fixture-owner','fixture-workflow',report['report_id']))
                check('sealed report unchanged by repair',report_row.metadata_json['content_hash']==sealed_hash)
            check('unfinished revised plan cannot seal',client.post(base+'/report',json={'final':True}).status_code==422)
            check('unknown action returns validation failure',client.post(base+'/execution',json={'execution':{'action':'typo','request_id':'typo','expected_revision':adjust['expected_revision']+2}}).status_code==422)
            app.dependency_overrides[current_session]=lambda:{'user_id':'another-owner'}
            check('other owner cannot read workflow',client.get(base).status_code==404)
        tools={t['name']:t for t in _catalog_payload()}
        check('new operation registered with task binding','agent_task_id' in tools['agent_workflow_execution']['inputSchema']['required'])
        check('admission lookup exposed in MCP catalog', tools['task_admission']['inputSchema']['required'] == ['request_id'])
        check('part id wired into case_run','plan_part_id' in tools['case_run']['inputSchema']['properties'])
        print('PASS:',len(checks),'offline checks (HTTP/SQL/admission/evidence/generation/compatibility); not product verification')

if __name__=='__main__':
    main()
