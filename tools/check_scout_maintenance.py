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
            assert 'nexus_update' not in catalog and 'workbench_update' not in catalog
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
            print('PASS: MCP maintenance exposed; no QA binding; MCP-only; ownership; busy wait; original-operation anti-replay; runtime build verification')


if __name__=='__main__':main()
