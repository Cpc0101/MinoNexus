#!/usr/bin/env python3
"""Offline MCP fixed-release maintenance, ownership, busy gates and anti-replay checks."""
from pathlib import Path
import asyncio
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-scout-maintenance-') as directory:
        with patch.dict(os.environ, {'MINO_NEXUS_DATA_DIR':directory,'MINO_NEXUS_DEV_DATA_DIR':directory,
                                      'MINO_NEXUS_PUBLIC_URL':'https://nexus.example.invalid'}):
            import mino_nexus.startup
            from fastapi import HTTPException
            from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
            assert DB_PATH.resolve().parent == Path(directory).resolve()
            ensure_db()
            from mino_nexus.api import rMcp
            from mino_nexus.assistant import assistant_tools as tools
            from mino_nexus.resources import scout_updates as updates, node_registry
            catalog={x['name']:x for x in rMcp._catalog_payload()}
            for name in ('scout_update','scout_update_status','scout_update_cancel'):
                assert name in catalog, name
                assert 'agent_task_id' not in catalog[name]['inputSchema'].get('required',[])
            assert 'resume_expired_deadline' in catalog['scout_update']['inputSchema']['properties']
            assert 'nexus_update' not in catalog and 'workbench_update' not in catalog
            from mino_nexus.api import rRuntime
            from pydantic import ValidationError
            for value in (0, -1, float('inf'), float('nan')):
                try:rRuntime.ScoutUpdateBody(operation_id='maintenance-model-01',build_id='fixed',release_tag='v1',resume_expired_deadline=value)
                except ValidationError:pass
                else:raise AssertionError('Invalid recovery deadline admitted')
            body=rRuntime.ScoutUpdateBody(operation_id='maintenance-model-01',build_id='fixed',release_tag='v1',resume_expired_deadline=1000)
            with patch.object(rRuntime,'_node_row_for_session'),patch.object(updates,'request',return_value={}) as request:
                asyncio.run(rRuntime.update_scout('testnode',body,{'user_id':'test-owner'}))
                assert request.call_args.kwargs=={'resume_expired_deadline':1000}
                assert request.call_args.args[1]=='test-owner'
                assert 'resume_expired_deadline' not in request.call_args.args[3]
            spec=tools.get_tool('scout.update')
            assert spec['surfaces']==['mcp']
            params={'node_id':'testnode','operation_id':'maintenance-test-0001','release_tag':'v0.1.192','build_id':'0.1.192-fixed'}
            with patch.object(tools,'_run_tool_owned',return_value=tools.ToolOutcome(ok=True,status=202,tool_id='scout.update')) as owned:
                assert tools.run_tool(spec,params,user_id='test-owner',surface='mcp').ok
                owned.assert_called_once()
                assert tools.run_tool(spec,params,user_id='test-owner',surface='im').status==403
                assert owned.call_count==1
            live=SimpleNamespace(alive=True,owner_user_id='test-owner',draining=False,
                runtime_capabilities=[{'id':'node.update','contract_version':1}])
            registry=SimpleNamespace(get_node=lambda node_id:live if node_id=='testnode' else None)
            fixed={'build_id':'0.1.192-fixed','release_tag':'v0.1.192','action':'update','rollback_of':'',
                   'wait_seconds':1800,'reason':'explicit self-update request'}
            op='maintenance-test-0001'
            with patch.object(node_registry,'get_registry',return_value=registry):
                row=updates.request('testnode','test-owner',op,fixed)
                assert row['state']=='waiting_idle' and row['update_hold']
                assert updates.request('testnode','test-owner',op,fixed)['operation_id']==op
                for owner, arguments in [('other-owner',fixed),('test-owner',{**fixed,'build_id':'different-build'})]:
                    try:updates.request('testnode',owner,op,arguments)
                    except HTTPException as exc:assert exc.status_code==409
                    else:raise AssertionError('Operation identity/ownership was replaced')
                try:updates.request('unknown','test-owner','maintenance-other-01',fixed)
                except HTTPException as exc:assert exc.status_code==403
                else:raise AssertionError('Unknown/other node admitted')
                with patch.object(updates,'busy',return_value=True),patch.object(updates,'_send',new_callable=AsyncMock) as send:
                    asyncio.run(updates.tick(op));send.assert_not_called()
                    assert updates.get('testnode',op)['state']=='waiting_idle'
                with session_scope() as db:
                    try:updates.check_admission(db,['testnode'])
                    except HTTPException as exc:assert exc.status_code==409
                    else:raise AssertionError('New work bypassed pending maintenance hold')
                with patch.object(updates,'busy',return_value=False),patch.object(updates,'_send',new_callable=AsyncMock) as send:
                    send.return_value={'operation_id':op,'state':'installing'}
                    asyncio.run(updates.tick(op));asyncio.run(updates.tick(op))
                    assert [call.args[1] for call in send.await_args_list]==['submit','status']
                    assert updates.get('testnode',op)['state']=='installing'
                    try:updates.cancel('testnode',op)
                    except HTTPException as exc:assert exc.status_code==409
                    else:raise AssertionError('Installing operation forcibly cancelled')
                    send.return_value={'operation_id':op,'state':'succeeded','running_version_verified':False,'running_build_id':fixed['build_id']}
                    asyncio.run(updates.tick(op))
                    assert updates.get('testnode',op)['state']=='needs_operator'
                    assert updates.get('testnode',op)['update_hold']
                    send.return_value={'operation_id':op,'state':'succeeded','running_version_verified':True,'running_build_id':fixed['build_id']}
                    asyncio.run(updates.tick(op))
                    final=updates.get('testnode',op)
                    assert final['state']=='succeeded' and final['running_version_verified'] and not final['update_hold']
                expired_op='maintenance-expired-01'
                with patch.object(updates.time,'time',return_value=1000):
                    original=updates.request('testnode','test-owner',expired_op,fixed)
                with patch.object(updates.time,'time',return_value=3000):
                    expired=updates.get('testnode',expired_op)
                    assert expired['state']=='expired' and not expired['update_hold']
                    assert expired['dispatched_at'] is None
                    assert updates.request('testnode','test-owner',expired_op,fixed)==expired
                    with session_scope() as db:
                        updates.check_admission(db,['testnode'])
                    with patch.object(updates,'_send',new_callable=AsyncMock) as send:
                        asyncio.run(updates.tick(expired_op));send.assert_not_called()
                    for owner, arguments in [('other-owner',fixed),('test-owner',{**fixed,'release_tag':'vOTHER'})]:
                        try:updates.request('testnode',owner,expired_op,arguments,resume_expired_deadline=original['deadline'])
                        except HTTPException as exc:assert exc.status_code in {404,409}
                        else:raise AssertionError('Recovery changed original authorization or target')
                    try:updates.request('testnode','test-owner','maintenance-absent-01',fixed,resume_expired_deadline=original['deadline'])
                    except HTTPException as exc:assert exc.status_code==404
                    else:raise AssertionError('Recovery created a replacement operation')
                    for field,value in [('alive',False),('owner_user_id','other-owner'),('runtime_capabilities',[])]:
                        saved=getattr(live,field)
                        setattr(live,field,value)
                        try:
                            try:updates.request('testnode','test-owner',expired_op,fixed,resume_expired_deadline=original['deadline'])
                            except HTTPException as exc:assert exc.status_code in {403,409}
                            else:raise AssertionError('Recovery skipped live ownership/capability checks')
                        finally:setattr(live,field,saved)
                    active='maintenance-active-01'
                    updates.request('testnode','test-owner',active,fixed)
                    try:updates.request('testnode','test-owner',expired_op,fixed,resume_expired_deadline=original['deadline'])
                    except HTTPException as exc:assert exc.status_code==409
                    else:raise AssertionError('Recovery bypassed a different active maintenance hold')
                    updates.cancel('testnode',active)
                    resumed=updates.request('testnode','test-owner',expired_op,fixed,resume_expired_deadline=original['deadline'])
                    assert resumed['state']=='waiting_idle' and resumed['update_hold']
                    assert resumed['params']==fixed and resumed['operation_id']==expired_op
                    assert resumed['deadline']==4800 and resumed['created_at']==1000
                with patch.object(updates.time,'time',return_value=3100):
                    assert updates.request('testnode','test-owner',expired_op,fixed,resume_expired_deadline=original['deadline'])==resumed
                with patch.object(updates.time,'time',return_value=4900):
                    expired_again=updates.get('testnode',expired_op)
                    assert expired_again['state']=='expired' and not expired_again['update_hold']
                    assert updates.request('testnode','test-owner',expired_op,fixed,resume_expired_deadline=original['deadline'])==expired_again
                    resumed_again=updates.request('testnode','test-owner',expired_op,fixed,resume_expired_deadline=expired_again['deadline'])
                    assert resumed_again['deadline']==6700
                async def delayed_receipt():
                    started=asyncio.Event();release=asyncio.Event()
                    async def send(live,action,operation,params=None):
                        if action=='submit':
                            started.set();await release.wait()
                            return {'operation_id':operation,'state':'failed'}
                        return {'operation_id':operation,'state':'succeeded',
                                'running_build_id':fixed['build_id'],'running_version_verified':True}
                    with patch.object(updates,'busy',return_value=False),patch.object(updates,'_send',side_effect=send),patch.object(updates.time,'time',return_value=5000):
                        first=asyncio.create_task(updates.tick(expired_op))
                        await started.wait()
                        with patch.object(updates.time,'time',return_value=9999):
                            installing=updates.get('testnode',expired_op)
                            assert installing['state']=='installing' and installing['update_hold']
                            assert updates.request('testnode','test-owner',expired_op,fixed)==installing
                            try:updates.request('testnode','test-owner',expired_op,fixed,resume_expired_deadline=installing['deadline'])
                            except HTTPException as exc:assert exc.status_code==409
                            else:raise AssertionError('Dispatched operation resumed')
                            await updates.tick(expired_op)
                        release.set();await first
                        result=updates.get('testnode',expired_op)
                        assert result['state']=='succeeded' and not result['update_hold']
                        assert result['result']['running_version_verified'] is True
                asyncio.run(delayed_receipt())
            print('PASS: MCP maintenance exposed; no QA binding; MCP-only; ownership; busy wait; original-operation anti-replay; runtime build verification; expiration releases admission; explicit CAS recovery; duplicate recovery; active hold conflict; late receipt frozen')


if __name__=='__main__':main()
