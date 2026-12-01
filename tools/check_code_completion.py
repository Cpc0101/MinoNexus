"""Real HTTP/SQL smoke in a temporary database; no product writes or target execution."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def rejects(fn, code):
    try:fn()
    except ValueError as exc:assert code in str(exc),(code,str(exc))
    else:raise AssertionError('accepted '+code)


def main():
    with tempfile.TemporaryDirectory(prefix='mino-code-completion-') as tmp:
        os.environ['MINO_NEXUS_DATA_DIR']=tmp;os.environ['MINO_NEXUS_DEV_DATA_DIR']=tmp
        import mino_nexus.startup
        from mino_nexus.core.database import ensure_db, session_scope, engine, Base, DB_PATH
        from mino_nexus.core.schema_migrations import apply_additive_migrations
        from mino_nexus.core.protocol import execution_digest as digest, validate_verification_plan
        from mino_nexus.models.agent_workflow import AgentWorkflow, WorkflowReport, WorkflowWake
        from mino_nexus.models.project import Project, App
        from mino_nexus.models.project_member import ProjectMember
        from mino_nexus.models.quality_context import QualityContext, QualityContextRead
        from mino_nexus.models.knowledge_revision import KnowledgeRevision
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.models.run_admission import RunAdmission
        from mino_nexus.casework.workflow_gate import require_run_scope, register_task
        from mino_nexus.casework.execution_contracts import freeze_contracts
        from mino_nexus.casework.quality_context import detail as _detail
        from mino_nexus.knowledge.quality_memory import public
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.api.rAssistant import router, current_session
        from mino_nexus.api.rMcp import _catalog_payload
        from mino_nexus.loop.workflow_wakes import tick
        from mino_nexus.contract.quality import now
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        def detail(*args, **kwargs):
            with execution_user(kwargs.pop('_owner', 'owner')):
                return _detail(*args, **kwargs)
        ensure_db();assert DB_PATH.parent.resolve()==Path(tmp).resolve()
        # Same-generation additive upgrade really re-creates the new tables.
        with engine.begin() as conn:
            for name in ('quality_context_reads','workflow_reports','workflow_wakes'):Base.metadata.tables[name].drop(conn)
        apply_additive_migrations(engine,Base.metadata)
        with session_scope() as db:
            db.add(Project(id='p',name='offline',created_by='owner'))
            db.add(ProjectMember(project_id='p',user_id='other',added_by='owner',added_at_ms=0))
            db.add(App(id='app',name='offline',project_id='p',created_by='owner'))
        units=[f'C{i}' for i in range(60)]
        source={'case_id':'C0','preconditions':'P1: Ready','steps':'S1: Open',
                'expectations':'\n'.join(f'E{i}: field {i} '+('x'*500) for i in range(1,11))}
        sources={unit:{'text':{**source,'case_id':unit},'text_hash':digest({**source,'case_id':unit})} for unit in units}
        canonical={'read_id':'read','project_id':'p','expected_units':units,
            'source':{'kind':'fixture','reference':'loopback','content_hash':'b'*64},'content_hash':'b'*64,'case_sources':sources}
        target={'app_id':'app','platform':'android','environment':'test','surface':'','build':''}
        init={'scope':'synthetic large source','source_read_id':'read','target_matrix':[{'case_ids':units,**target}],
              'reuse_plan':{'ok':True,'env':'test','requirement':'REQ','scope':'full','case_count':len(units),
                  'cases':{unit:f'tests/REQ/{unit}.py' for unit in units},
                  'source':{'content_sha256':'b'*64,'requirement_id':'REQ','sheet_id':'','range':'A1:T60','range_rows':len(units)},
                  'fixtures':[],'blockers':[]}}
        app=FastAPI();app.include_router(router);app.dependency_overrides[current_session]=lambda:{'user_id':'owner'}
        base='/assistant/workflows/w'
        with patch('mino_nexus.casework.case_sources.resolve_successful_read',return_value=canonical),TestClient(app) as client:
            assert client.post(base+'/init',json={k:v for k,v in init.items() if k!='target_matrix'}).status_code==422
            assert client.post(base+'/init',json={**init,'target_matrix':init['target_matrix']+[{'case_ids':units,**target,'inputs_hash':'c'*64}]}).status_code==422
            assert client.post(base+'/init',json=init).status_code==200
            rejects(lambda:require_run_scope('owner','w',project_id='p',targets=[{'case_ids':['C0']}]),'verification_plan_required')
            from mino_nexus.contract.workflow_results import source_index
            plan={'review_ref':'offline-review','items':[{**atom,'object':{'app_key':'sample','control':'page.field','field':'value','text':''},'triggers':[],'knowledge_refs':[]} for atom in source_index(sources)['C0']]}
            assert client.post(base+'/plan',json={'unit':'C0','verification_plan':plan}).status_code==200
            binding=require_run_scope('owner','w',project_id='p',targets=[{'case_ids':['C0']}]);assert binding['verification_plans']['C0']==plan
            assert client.get(base).json()['data']['response_complete'] is False
            page=client.get(base,params={'section':'atoms','limit':100}).json()['data']
            assert page['total']==600 and len(json.dumps(page).encode())<150000
            cursor=page['next_cursor'];assert cursor
            next_page=client.get(base,params={'section':'atoms','limit':100,'cursor':cursor});assert next_page.status_code==200,next_page.text
            assert next_page.json()['data']['offset']==len(page['items'])
            client.post(base+'/context',json={'context_id':'note','category':'decision','content':'new info','reference':'fixture','affected_units':['C0']})
            assert client.get(base,params={'section':'atoms','cursor':cursor}).status_code==422
            report=client.post(base+'/report',json={'final':False});assert report.status_code==200,report.text
            report_id=report.json()['data']['report_id']
            header=client.get(base,params={'report_id':report_id}).json()['data'];assert header['snapshot']['coverage']['expected']==60
            cursor='';chunks=[];hashes=set()
            while True:
                response=client.get(base,params={'report_id':report_id,'section':'export','cursor':cursor})
                assert response.status_code==200,response.text
                chunk=response.json()['data'];assert len(response.content)<150000
                chunks+=chunk['items'];hashes.add(chunk['content_hash']);cursor=chunk['next_cursor']
                if not cursor:break
            exported=json.loads(''.join(chunks));assert len(exported['coverage']['obligations']['items'])==600 and len(hashes)==1
            with session_scope() as db:
                flow=db.get(AgentWorkflow,('owner','w'));assert all('snapshot' not in r for r in flow.state['reports'])
                sealed=db.get(WorkflowReport,('owner','w',report_id));snapshot=deepcopy(sealed.snapshot)
            client.post(base+'/report',json={'final':False,'closeout':'different note'})
            with session_scope() as db:assert db.get(WorkflowReport,('owner','w',report_id)).snapshot==snapshot and db.query(WorkflowReport).count()==2
            app.dependency_overrides[current_session]=lambda:{'user_id':'other'}
            assert client.get(base,params={'report_id':report_id,'section':'export'}).status_code==404
            app.dependency_overrides[current_session]=lambda:{'user_id':'owner'}
            # Context transport may return fewer rows; receipts and next_offset cover only delivered items.
            large_items=[{**{'revision_id':f'large{i}','content_hash':'f'*64,'kind':'correction','status':'approved'},'content':'x'*120000} for i in range(3)]
            with session_scope() as db:
                db.add(QualityContext(id='ctx-large',project_id='p',requirement_uid='',request_id='large',request_hash='large',content_hash='a'*64,
                    manifest={'target':target},sections={'memories':large_items},created_by='owner',created_at=now()))
            first=detail('p','ctx-large',section='memories',limit=20)
            assert len(first['items'])==1 and first['next_offset']==1 and not first['complete']
            with session_scope() as db:assert db.query(QualityContextRead).filter_by(owner_user_id='owner',context_id='ctx-large').count()==1
            second=detail('p','ctx-large',section='memories',offset=first['next_offset'])
            assert second['items'][0]['revision_id']=='large1'
            # Freeze real contracts and memory packs; merely building/viewing metadata is insufficient.
            case={'case_id':'C0','sn':'phone','platform':'android','script_path':'tests/REQ/C0.py','inputs':{}}
            doc={'owner_user_id':'owner','project_id':'p','app_id':'app','env_profile':'test','device_targets':{'phone':{'target_package':'pkg','target_surface':''}},
                 'cases':[case],'revision':'a'*40,'environment_baseline_digest':'d'*64,'workflow_binding':binding}
            freeze_contracts(doc,case_sources=sources);assert case['execution_contract']['verification_plan']==plan
            memory_snapshot={'kind':'correction','status':'approved','content':'Use exact field','title':'field','binding':{'case_ids':['C0']}}
            with session_scope() as db:
                memory=KnowledgeRevision(id='kr',project_id='p',knowledge_id='k',revision=1,kind='correction',status='approved',snapshot=memory_snapshot,
                    content_hash=digest(memory_snapshot),created_by='owner',created_at='2026-11-01T00:00:00+00:00')
                db.add(memory);packed=public(memory)
                db.add(QualityContext(id='ctx',project_id='p',requirement_uid='',request_id='ctxreq',request_hash='h',content_hash='e'*64,
                    manifest={'target':target},sections={'rules':[],'memories':[packed]},created_by='owner',created_at=now()))
            doc['quality_binding']={'context_id':'ctx'}
            rejects(lambda:freeze_contracts(doc,case_sources=sources),'memory_not_read')
            detail('p','ctx')
            rejects(lambda:freeze_contracts(doc,case_sources=sources),'memory_not_read')
            detail('p','ctx',section='memories',_owner='other')
            rejects(lambda:freeze_contracts(doc,case_sources=sources),'memory_not_read')
            detail('p','ctx',section='memories')
            rejects(lambda:freeze_contracts(doc,case_sources=sources),'verification_plan_knowledge_missing')
            for item in plan['items']:item['knowledge_refs']=['kr']
            binding['verification_plans']['C0']=plan
            freeze_contracts(doc,case_sources=sources)
            # Direct legacy admission cannot synthesize missing matrix or plan.
            with session_scope() as db:
                flow=db.get(AgentWorkflow,('owner','w'));state=deepcopy(flow.state);state['verification_plans']['C0']=plan;flow.state=state
            doc.update(run_id='original',task_id='original',started_at=now(),revision='a'*40)
            case['execution_target_id']='target1'
            case['attempt_id']='original-attempt'
            case['record_node_id']='offline-node'
            register_task('owner',doc)
            with session_scope() as db:
                state=deepcopy(db.get(AgentWorkflow,('owner','w')).state);state['target_matrix']=[];db.get(AgentWorkflow,('owner','w')).state=state
            rejects(lambda:register_task('owner',doc),'target_matrix_required')
            with session_scope() as db:
                state['target_matrix']=init['target_matrix'];db.get(AgentWorkflow,('owner','w')).state=state
                db.add(AppRegressionRun(run_id='original',owner_user_id='owner',app_id='app',status='done',payload=doc))
            dep={'dependency_id':'async1','request_id':'r1','expected_revision':0,'unit':'C0','kind':'async','status':'waiting','original_job_id':'job99',
                 'original_task_id':'original','target_id':'target1','account_ref':'account1','inputs_hash':digest({})}
            assert client.post(base+'/dependency',json={'dependency':dep}).status_code==200
            wake={'wake_id':'wake1','dependency_id':'async1','due_at':'2026-11-01T00:00:00+00:00',
                  'run':{'app_id':'app','sn':'phone','revision':'a'*40,'script_targets':[{'requirement_id':'REQ','case_ids':['C0']}],
                         'case_inputs':{'C0':{}},'env_profile':'test','quality_binding':{'context_id':'ctx'}}}
            scheduled=client.post(base+'/schedule',json={'wake':wake});assert scheduled.status_code==200,scheduled.text
            assert client.post(base+'/schedule',json={'wake':wake}).status_code==200
            resumed_doc = deepcopy(doc); resumed_doc['derived_from'] = 'original'; resumed_doc['client_request_id'] = 'wake-check'
            freeze_contracts(resumed_doc,case_sources=sources)
            assert resumed_doc['cases'][0]['execution_contract']['resume_origin'] == {'task_id':'original','attempt_id':'original-attempt','node_id':'offline-node','job_id':'job99','account_ref':'account1'}
            calls=[]
            def dispatch(app,**args):
                calls.append(args)
                with session_scope() as db:db.add(RunAdmission(id='admission',owner_user_id='owner',request_id=args['client_request_id'],request_digest='hash',run_id='resumed'))
                raise RuntimeError('synthetic lost dispatch ACK')
            tick(dispatch=dispatch);tick(dispatch=dispatch)
            assert len(calls)==1 and calls[0]['derived_from']=='original'
            with session_scope() as db:assert db.get(WorkflowWake,('owner','w','wake1')).task_id=='resumed'
            # Unknown dispatch with no admission is never blindly retried.
            wake['wake_id']='wake2';assert client.post(base+'/schedule',json={'wake':wake}).status_code==200
            tick(dispatch=lambda app,**args:calls.append(args));tick(dispatch=lambda app,**args:calls.append(args))
            assert len(calls)==2
            tools={t['name'] for t in _catalog_payload()};assert {'agent_workflow_plan','agent_workflow_schedule','agent_workflow_get'}<=tools
        from hardening_fixture import task
        from mino_nexus.contract.execution_evidence import judged
        fixture=task(); case=fixture['cases'][0]
        case['execution_evidence']['recipes']=[{'recipe_id':'r','account_ref':'a','identity_hash':'a'*64,'status':'waiting','cleanup_status':'not_started','original_task_id':'t','job_id':'j'}]
        assert not judged(case,fixture)
        case['execution_evidence']['recipes']=[None]
        assert not judged(case,fixture)
        print('PASS: HTTP/legacy matrix and plan gates; account-specific memory read/use gates; SQL report history; 600-atom bounded paging/export and stale cursors; owner isolation; same-generation migrations; durable scheduled single-dispatch/lost-ACK recovery; MCP wiring')
if __name__=='__main__':main()
