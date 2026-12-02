#!/usr/bin/env python3
"""Disposable HTTP/SQL calibration wiring with synthetic Scout evidence."""
from pathlib import Path
import os
import sys
import tempfile
from copy import deepcopy
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parent))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-calibration-http-') as root:
        os.environ['MINO_NEXUS_DATA_DIR']=root
        os.environ['MINO_NEXUS_DEV_DATA_DIR']=root
        import mino_nexus.startup
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from mino_nexus.api.rAssistant import router
        from mino_nexus.api.deps import current_session
        from mino_nexus.core.database import ensure_db,session_scope,DB_PATH
        from mino_nexus.models.agent_workflow import AgentWorkflow
        from mino_nexus.models.project import Project
        from mino_nexus.casework.run_store import _run_row
        from mino_nexus.contract.agent_workflow import transition
        from mino_nexus.contract.workflow_receipts import reduce_receipts
        from mino_nexus.core.protocol import execution_digest as digest, validate_verification_plan
        from check_agent_quality_contracts import frozen_task, AT
        assert DB_PATH.resolve().parent==Path(root).resolve()
        ensure_db()
        doc=frozen_task()
        case=doc['cases'][0]
        context=dict(path_id='entry',uncertainty='alias',app_id='fixture-app',platform='android',
                     environment='test',surface='none',build='b1',role='member',tenant='A',
                     locale='zh-CN',feature_flags_hash='f'*64,inputs_hash=digest({}))
        contract=case['execution_contract']
        contract['target'].update(surface='none',build='b1')
        object_ref=dict(app_key='sample',control='result',field='text',text='READY')
        plan=validate_verification_plan({'review_ref':'fixture-reviewed', 'items':[dict(id='E1',source_ref='E1',text='READY is displayed',object=object_ref,
            triggers=[dict(source_ref='S1',app_key='sample',capability='tap',control='project.new')],
            knowledge_refs=[])]},contract['source_text'])
        contract['verification_plan']=plan
        evidence=case['execution_evidence']
        case['contract_hash']=evidence['contract_hash']=digest(contract)
        evidence.update(tested_build='b1',obligation_results=[dict(id='E1',source_ref='E1',text='READY is displayed',expected='READY',actual='READY',status='pass',
            observation_id='obs-fixture',knowledge_refs=[],verification_binding=dict(
                plan_hash=digest(plan),object=object_ref,observation_serial=2,
                triggers=[dict(source_ref='S1',app_key='sample',capability='tap',control='project.new',serial=1)],
                calibration_scope=context))])
        case.update(tested_build='b1',execution_target_id=digest(contract['target']))
        case['test_report']['context']['contract_hash']=digest(contract)
        state,_=transition(None,'init','fixture-workflow',dict(scope='fixture',source_read_id='fixture-read',
            source={'kind':'fixture','reference':'offline','content_hash':'b'*64},
            expected_units=['C1'],project_id='fixture-project',target_matrix=[dict(case_ids=['C1'],
                app_id='fixture-app',platform='android',environment='test',surface='none',build='b1')]),AT)
        state['obligation_index']={'C1':[dict(id='E1',source_ref='E1',text='READY is displayed')]}
        state['task_contexts']={doc['task_id']:dict(sequence=1,admitted_at=AT,executions=[dict(
            unit='C1',sn=case['sn'],target_id=case['execution_target_id'],target=contract['target'],
            contract_hash=digest(contract),script_commit='a'*40)])}
        disposition, receipts=reduce_receipts(state,{doc['task_id']:doc},owner='fixture-owner')
        from mino_nexus.contract.execution_evidence import bound, judged, passed
        assert disposition['C1']=='verified', (disposition, bound(case,doc), judged(case,doc), passed(case,doc), receipts)
        receipt=receipts['C1'][0]['receipt_id']
        with session_scope() as db:
            db.add(Project(id='fixture-project',name='Disposable calibration',created_by='fixture-owner'))
            db.add(AgentWorkflow(owner_user_id='fixture-owner',workflow_id='fixture-workflow',
                state=deepcopy(state),revision=1,updated_at=AT))
            db.add(_run_row(doc))
        app=FastAPI();app.include_router(router)
        app.dependency_overrides[current_session]=lambda:{'user_id':'fixture-owner'}
        path='/assistant/workflows/fixture-workflow'
        raw=dict(calibration_id='c1',request_id='r1',expected_revision=0,unit='C1',source_ref='E1',
            kind='path_mapping',status='candidate',scope=context,expected='READY is displayed',
            actual='READY observed after project.new',evidence=['obs-fixture'],
            dependencies=[dict(kind='locator',reference='pages/sample/project.yaml',content_hash='e'*64)],
            mapping=dict(control='project.new',flow='project.open',script_commit='a'*40,
                         constraints='member role, existing READY assertion unchanged'))
        with TestClient(app) as client:
            response=client.post(path+'/calibration',json={'calibration':raw})
            assert response.status_code==200,response.text
            response=client.post(path+'/calibration',json={'calibration':raw})
            assert response.status_code==200 and response.json()['data']['calibration']['revision']==1
            verification=dict(raw,request_id='r2',expected_revision=1,status='verified',
                receipt_id=receipt,evidence=[receipt])
            response=client.post(path+'/calibration',json={'calibration':verification})
            assert response.status_code==200,response.text
            response=client.get(path,params={'section':'calibrations'})
            assert response.status_code==200,response.text
            row=response.json()['data']['items'][0]
            assert row['status']=='verified' and row['applicable'] and not row['auto_skip']
            conflict=dict(verification,request_id='r3',mapping=dict(verification['mapping'],control='wrong'))
            assert client.post(path+'/calibration',json={'calibration':conflict}).status_code==422
            with session_scope() as db:
                original = deepcopy(db.get(AgentWorkflow, ('fixture-owner', 'fixture-workflow')).state)
                destination = deepcopy(original)
                destination.update(workflow_id='destination', calibrations=[], task_contexts={},
                    execution_receipts={}, observed_dispositions={}, calibration_dependencies={})
                destination, _ = transition(destination, 'start', 'destination', dict(
                    unit='C1', attempt_id='active-fixture', stage='authoring', action='inspect', evidence=['obs-fixture']), AT)
                # Several rows plus a running attempt exercise stable section cursors:
                # elapsed metrics change between reads but calibration rows do not.
                from mino_nexus.contract.workflow_calibration import update
                for index in range(3):
                    update(destination, dict(raw, calibration_id='local-' + str(index), request_id='local-' + str(index)), AT)
                db.add(AgentWorkflow(owner_user_id='fixture-owner', workflow_id='destination',
                    state=destination, revision=1, updated_at=AT))
            destination_path = '/assistant/workflows/destination'
            first = client.get(destination_path, params={'section':'calibrations','limit':1}).json()['data']
            import time
            time.sleep(.02)
            second = client.get(destination_path, params={'section':'calibrations','limit':1,'cursor':first['next_cursor']})
            assert second.status_code == 200, second.text
            candidate_query = {'unit':'C1','investigation_scope':context, 'limit':10}
            search = client.post(destination_path + '/calibration-candidates', json=candidate_query)
            assert search.status_code == 200, search.text
            assert search.json()['data']['items'][0]['classification'] == 'historical_mapping_requires_current_verification'
            assert not search.json()['data']['items'][0]['applicable']
            wrong_context = {**candidate_query, 'investigation_scope':dict(context, build='different')}
            assert client.post(destination_path + '/calibration-candidates', json=wrong_context).status_code == 422
            reuse = dict(source_workflow_id='fixture-workflow',source_calibration_id='c1',source_revision=2,
                calibration_id='imported',request_id='reuse-1',unit='C1',source_ref='E1',scope=context)
            adopted = client.post(destination_path + '/calibration-reuse',json={'reuse':reuse})
            assert adopted.status_code == 200, adopted.text
            adopted = adopted.json()['data']['calibration']
            assert adopted['status'] == 'candidate' and not adopted['receipt_id']
            assert adopted['reuse_origin']['workflow_id'] == 'fixture-workflow'
            assert client.post(destination_path + '/calibration-reuse',json={'reuse':reuse}).status_code == 200
            assert client.post(destination_path + '/calibration-reuse',json={'reuse':dict(reuse,source_ref='wrong')}).status_code == 422
            # A source receipt cannot verify the imported record in another workflow.
            assert client.post(destination_path + '/calibration',json={'calibration':dict(raw,
                calibration_id='imported',request_id='verify-imported',expected_revision=1,status='verified',
                receipt_id=receipt,evidence=[receipt])}).status_code == 422
            review = dict(calibration_id='c1',request_id='review-1',expected_revision=2,decision='assess_sample',
                reason='Reviewed comparison fixture',reference='comparison:block-1',evidence=['fixture:review'],classification='false_block')
            reviewed = client.post(path+'/calibration-review',json={'review':review})
            assert reviewed.status_code == 200, reviewed.text
            assert reviewed.json()['data']['calibration']['reviews'][0]['actor'] == 'fixture-owner'
            assert client.post(path+'/calibration-review',json={'review':review}).status_code == 200
            assert client.post(path+'/calibration-review',json={'review':dict(review,actor='forged')}).status_code == 422
            assert client.post(path+'/calibration-review',json={'review':dict(review,request_id='agent-review')},
                               headers={'Authorization':'Bearer mino_ast_synthetic'}).status_code == 403
            stats = client.get(path).json()['data']['calibration_metrics']
            assert stats['false_block_rate'] == 1 and stats['missed_defect_rate'] is None
            assert stats['reviewed_block_samples'] == 1
            reject = dict(review, request_id='review-revoke',expected_revision=3,decision='revoke',classification='')
            assert client.post(path+'/calibration-review',json={'review':reject}).status_code == 200
            imported = client.get(destination_path,params={'section':'calibrations','limit':100}).json()['data']['items'][-1]
            assert imported['revalidation_reason'] == 'origin_revoked'
            assert client.post(destination_path+'/calibration-candidates',json=candidate_query).json()['data']['items'] == []
            dependency_change = dict(request_id='change-1',dependency=dict(raw['dependencies'][0],content_hash='f'*64),
                expected_hash='e'*64,evidence=['fixture:changed-locator'])
            changed = client.post(path+'/calibration-change',json={'change':dependency_change})
            assert changed.status_code == 200, changed.text
            assert changed.json()['data']['change']['affected_units'] == ['C1']
            assert client.post(path+'/calibration-change',json={'change':dependency_change}).status_code == 200
            locals = client.get(destination_path,params={'section':'calibrations','limit':100}).json()['data']['items']
            assert all(c['revalidation_reason'] == 'dependency_changed' for c in locals)
            assert client.post(path+'/calibration-change',json={'change':dict(dependency_change,request_id='stale')}).status_code == 422
            # Approved exceptions have an authenticated human review and expiry,
            # but do not modify the current source or formal test verdict.
            exception = dict(raw,calibration_id='exception',request_id='exception-1',kind='approved_exception',mapping={},dependencies=[])
            assert client.post(path+'/calibration',json={'calibration':exception}).status_code == 200
            approval = dict(calibration_id='exception',request_id='approval-1',expected_revision=1,decision='approve_exception',
                reason='Synthetic new baseline decision',reference='approval:fixture',evidence=['fixture:approval'],expires_at='2099-01-01T00:00:00Z')
            assert client.post(path+'/calibration-review',json={'review':approval}).status_code == 200
            rows = client.get(path,params={'section':'calibrations'}).json()['data']['items']
            assert rows[-1]['approval_verified'] and not rows[-1]['business_verified']
            assert not rows[-1]['applicable'] and rows[-1]['baseline_change_required']
            with session_scope() as db:
                saved = db.get(AgentWorkflow, ('fixture-owner','fixture-workflow')).state
                assert saved['source'] == original['source'] and saved['expected_units'] == original['expected_units']
            from mino_nexus.models.document_revision import DocumentRevision
            with session_scope() as db:
                db.add(DocumentRevision(id='design-r1',project_id='fixture-project',document_id='design-doc',revision=1,
                    source_id='design-src1',title='Synthetic design',content_hash='1'*64,completeness='complete',
                    created_by='fixture-owner',created_at=AT))
            design = dict(raw,calibration_id='design-mapping',request_id='design-1',dependencies=[
                dict(kind='design',reference='document:design-doc',content_hash='1'*64)])
            assert client.post(path+'/calibration',json={'calibration':design}).status_code == 200
            verified_design = dict(design,request_id='design-2',expected_revision=1,status='verified',receipt_id=receipt,evidence=[receipt])
            response = client.post(path+'/calibration',json={'calibration':verified_design})
            assert response.status_code == 200, response.text
            with session_scope() as db:
                for version, hashed in [(2,'2'*64),(3,'1'*64)]:
                    db.add(DocumentRevision(id='design-r'+str(version),project_id='fixture-project',document_id='design-doc',revision=version,
                        source_id='design-src'+str(version),title='Synthetic design',content_hash=hashed,completeness='complete',
                        created_by='fixture-owner',created_at=AT))
            rows=client.get(path,params={'section':'calibrations','limit':100}).json()['data']['items']
            assert rows[-1]['revalidation_reason']=='dependency_changed' and not rows[-1]['applicable']
            assert client.post(path+'/calibration',json={'calibration':dict(verified_design,request_id='design-3',expected_revision=2)}).status_code==422
            # An expired approval is never reusable, and retained sample history
            # cannot mutate the formal source or verdict.
            from mino_nexus.contract.workflow_calibration import project
            with session_scope() as db:
                saved = deepcopy(db.get(AgentWorkflow,('fixture-owner','fixture-workflow')).state)
            expired = next(c for c in project(saved,'2100-01-01T00:00:00Z') if c['calibration_id']=='exception')
            assert not expired['approval_verified'] and not expired['applicable']
            invalidated = deepcopy(saved)
            next(c for c in invalidated['calibrations'] if c['calibration_id']=='exception')['status']='invalidated'
            assert not next(c for c in project(invalidated,'2027-01-01T00:00:00Z') if c['calibration_id']=='exception')['approval_verified']
            assert client.post(path+'/calibration',json={'calibration':dict(exception,request_id='change-approved',expected_revision=2,
                actual='Unreviewed replacement')}).status_code==422
            app.dependency_overrides[current_session]=lambda:{'user_id':'other-owner'}
            assert client.get(path).status_code==404
        print('PASS: disposable SQL/HTTP, owner isolation, candidate idempotence, real reducer admission, trigger/context proof, stable paging with active timer, historical candidate-only reuse, authenticated review, sample metrics, cross-workflow dependency invalidation, automatic registered-design change and revert invalidation, approval expiry')
if __name__=='__main__':main()
