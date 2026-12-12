#!/usr/bin/env python3
"""Disposable registration/resume and bounded search contracts; no live service."""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def check_registration(tasks):
    # Delay only the independent registry snapshot, not the real SQLite writer.
    from threading import Event
    from concurrent.futures import ThreadPoolExecutor
    from mino_nexus.assistant import agent_guide
    entered, release = Event(), Event()
    snapshot = agent_guide._readiness_snapshot

    def wait_for_registry():
        entered.set()
        assert release.wait(5)
        return snapshot()

    with ThreadPoolExecutor(2) as pool, patch.object(agent_guide, '_readiness_snapshot', side_effect=wait_for_registry):
        register = pool.submit(tasks.create, 'owner', 'slow', 'Slow inventory', include_readiness=True)
        assert entered.wait(5)
        peer = pool.submit(tasks.create, 'owner', 'peer', 'Parallel start')
        try:
            peer.result(timeout=1)
        except TimeoutError as exc:
            raise AssertionError('slow optional readiness prevents independent registration from committing') from exc
        finally:
            release.set()
        ready = register.result(timeout=5)['readiness']
        assert any(r['task_id'] == 'slow' for r in ready['open_agent_tasks']), ready


def main():
    from mino_nexus.assistant.tool_discovery import search, invocation, SEARCH_BYTES
    rows = [{'name':name,'title':name,'description':'','inputSchema':{'type':'object'}}
            for name in ['session_events','session_record','session_artifact','agent_task_events','debug_case_status']]
    result = search(rows, {'query':'session events log read'})
    assert result['total']==1 and result['items'][0]['name']=='session_events'
    assert 'inputSchema' not in result['items'][0]
    unmatched = search(rows, {'query':'session events missing-term'})
    assert unmatched['total']==0 and not unmatched['items'] and unmatched['search_complete']
    assert unmatched['suggestions'][0]['name']=='session_events'
    assert 'missing-term' in unmatched['suggestions'][0]['unmatched_terms']
    assert len(json.dumps(unmatched).encode()) < SEARCH_BYTES
    exact = search(rows, {'name':'session_events'})
    assert 'inputSchema' in exact['items'][0]
    assert invocation(rows,{'name':'session_events','arguments':{},'schema_hash':exact['items'][0]['schema_hash']})[0]=='session_events'
    assert search(rows,{'name':'session_nonexistent'})['total']==0
    assert search(rows,{'query':'session missing-term','group':'debug'})['suggestions']==[]
    with tempfile.TemporaryDirectory(prefix='mino-resume-contract-') as folder:
        os.environ.update(MINO_NEXUS_DATA_DIR=folder,MINO_NEXUS_DEV_DATA_DIR=folder,MINO_NEXUS_MODE='development')
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        assert DB_PATH.resolve().parent==Path(folder).resolve()
        ensure_db()
        from mino_nexus.assistant import agent_tasks as tasks
        from mino_nexus.models.agent_task import AgentTask, AgentTaskEvent
        with patch('mino_nexus.assistant.assistant_reports.configuration',return_value={'effective_url':'https://example.test','source':'fixture'}):
            check_registration(tasks)
            original = tasks.create('owner','original','Existing request',scope='233 frozen cases',
                environment='test',intent='full',activity_plan=['authoring','preparation','verification','report'])
            assert original['registration']['mode'] == 'created'
            assert original['registration']['new_task_created'] is True
            assert original['registration']['project_bound'] is False
            assert original['registration']['execution_or_verdict_proven'] is False
            def stored():
                with session_scope() as db:
                    r=db.get(AgentTask,('owner','original'))
                    return deepcopy(r.state),r.revision,r.next_seq,db.query(AgentTaskEvent).count(),db.query(AgentTask).count()
            before=stored()
            existing=tasks.create('owner','original','Existing request')
            assert existing['registration']['mode']=='existing'
            assert existing['registration']['new_task_created'] is False
            assert existing['registration']['created_at']==original['started_at']
            assert stored()==before
            for changed in ({'scope':'other frozen suite'}, {'environment':'other'}):
                try:
                    tasks.create('owner','original','Existing request',**changed)
                except ValueError as exc:
                    assert str(exc) == 'agent_task_registration_scope_mismatch', exc
                else:
                    raise AssertionError(f'same ID with different {next(iter(changed))} returned the unrelated original task')
                assert stored() == before
            resumed=tasks.create('owner','original','Existing request',resume_task_id='original')
            assert resumed['registration']['new_task_created'] is False
            assert resumed['registration']['created_at']==original['started_at']
            assert stored()==before
            for task_id,args,code in [
                ('new-copy',{},'agent_task_resume_identity_mismatch'),
                ('original',{'scope':'60 cases'},'agent_task_resume_scope_mismatch'),
                ('original',{'activity_plan':['preparation','verification']},'agent_task_resume_scope_mismatch'),
                ('original',{'intent':'execute_only'},'agent_task_resume_scope_mismatch')]:
                try:tasks.create('owner',task_id,'Existing request',resume_task_id='original',**args)
                except ValueError as error:assert str(error).startswith(code)
                else:raise AssertionError('changed resume accepted')
                assert stored()==before
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
            from mino_nexus.api.rAgentTasks import router,current_session
            app=FastAPI();app.include_router(router)
            app.dependency_overrides[current_session]=lambda:{'user_id':'owner'}
            with TestClient(app) as client:
                result=client.post('/agent-tasks/new-copy/start',json={'title':'Existing request','resume_task_id':'original'})
                assert result.status_code==409 and stored()==before
                result=client.post('/agent-tasks/original/start',json={'title':'Existing request','resume_task_id':'original'})
                assert result.status_code==200 and result.json()['data']['registration']['new_task_created'] is False
                assert stored()==before
                assert client.post('/agent-tasks/original/start',json={'title':'Existing request','resume_task_id':123}).status_code==422
            ended = tasks.mutate('owner','original','event', {'event_id':'end','summary':'Stop','status':'cancelled'})
            before = stored()
            try:
                tasks.create('owner','original','Existing request',intent='execute_only')
            except ValueError as exc:
                assert str(exc) == 'agent_task_registration_ended', exc
            else:
                raise AssertionError('repeat start changed terminal task intent')
            assert stored() == before
            assert tasks.create('owner','original','Existing request')['revision'] == ended['revision']
            try:tasks.create('other-owner','original','Existing request',resume_task_id='original')
            except ValueError as error:assert 'not found' in str(error)
            else:raise AssertionError('cross-owner task reused')
    print('PASS: slow optional readiness does not retain the SQLite writer and can see committed registration; conflicting repeated starts cannot reuse another scope or mutate a terminal board')
    print('PASS: exact/multiterm discovery, bounded no-match suggestions, unchanged guarded invocation; resume rejects new ID/scope/plan/intent, preserves original creation/event/revision/state, strict HTTP/owner boundary')


if __name__=='__main__':main()
