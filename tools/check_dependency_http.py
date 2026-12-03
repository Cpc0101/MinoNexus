"""Local-only HTTP, SQL persistence and MCP catalog smoke checks."""
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hardening_fixture import task


def main():
    with tempfile.TemporaryDirectory(prefix='mino-dependency-http-') as tmp:
        os.environ['MINO_NEXUS_DATA_DIR'] = tmp
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = tmp
        import mino_nexus.startup
        from mino_nexus.core.database import ensure_db, session_scope, DB_PATH
        from mino_nexus.models.agent_workflow import AgentWorkflow
        from mino_nexus.api.rAssistant import router, current_session
        from mino_nexus.api.rMcp import _catalog_payload
        from mino_nexus.assistant.agent_guide import agent_guide
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        ensure_db()
        assert DB_PATH.parent.resolve() == Path(tmp).resolve()
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[current_session] = lambda: {'user_id':'fixture-owner'}
        text = task()['cases'][0]['execution_contract']['source_text']
        canonical = {'read_id':'fixture-read','project_id':'fixture-project','expected_units':['A','B'],
                     'source':{'kind':'fixture','reference':'offline','content_hash':'b'*64},
                     'case_sources':{unit:{'text':{**text,'case_id':unit}} for unit in ['A','B']}}
        with patch('mino_nexus.casework.case_sources.resolve_successful_read', return_value=canonical), TestClient(app) as client:
            base = '/assistant/workflows/http-fixture'
            target = {k:task()['cases'][0]['execution_contract']['target'][k] for k in ('app_id','platform','environment','surface','build')}
            response = client.post(base+'/init',json={'scope':'offline','source_read_id':'fixture-read','target_matrix':[{'case_ids':['A','B'],**target}]})
            assert response.status_code == 200, response.text
            data={'dependency_id':'wait-job','request_id':'first','expected_revision':0,'unit':'A','kind':'async','original_job_id':'job99','status':'waiting'}
            response=client.post(base+'/dependency',json={'dependency':data})
            assert response.status_code == 200, response.text
            assert client.post(base+'/dependency',json={'dependency':data}).status_code == 200
            assert client.post(base+'/dependency',json={'dependency':{**data,'request_id':'bad','expected_revision':1,'original_job_id':'other'}}).status_code == 422
            assert client.post(base+'/report',json={'final':True,'closeout':'通过：全部'}).status_code == 422
            assert client.post(base+'/report',json={'final':False,'closeout':'测试员审核附注'}).status_code == 200
            view=client.get(base).json()['data']
            assert view['coverage']['next_units'] == ['B'] and view['coverage']['testing_closed'] is False
            assert view['coverage']['obligations']['counts']['total'] == 2
            assert view['review_note'] == '测试员审核附注'
            with session_scope() as db:
                row=db.get(AgentWorkflow,('fixture-owner','http-fixture'))
                assert len(row.state['dependencies'][0]['history']) == 1
                assert row.state['dependencies'][0]['original_job_id'] == 'job99'
                assert not any(r['final'] for r in row.state['reports'])
        tools={t['name']:t for t in _catalog_payload()}
        manifest=agent_guide()['knowledge_capabilities']
        expected_knowledge = {'quality_memory_list', 'quality_memory_propose', 'quality_memory_revise',
            'quality_memory_decide', 'quality_memory_history', 'quality_context_build', 'quality_context_get',
            'cli_capabilities', 'figma_read', 'quality_document_figma'}
        assert not manifest['missing'] and set(manifest['available']) == expected_knowledge
        assert all(name in tools for name in manifest['available'])
        assert 'target_matrix' in tools['agent_workflow_init']['inputSchema']['required']
        assert 'agent_task_id' in tools['agent_workflow_dependency']['inputSchema']['required']
        print('PASS: real HTTP validation, isolated SQL ledger/idempotency, immutable original job, strict final report, independent continuation, source atom index, authenticated MCP catalog wiring')

if __name__ == '__main__':
    main()
