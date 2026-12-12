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


async def crash_before_send(updates, node_registry, fixed):
    from fastapi import HTTPException
    from mino_nexus.core import protocol as P
    from mino_nexus.resources.node_registry import NodeRegistry

    registry = NodeRegistry()
    node, owner, op = "crashfixture", "fixture-owner", "original-operation"
    sent = []
    async def respond(_type, req, **kwargs):
        sent.append(req.params["action"])
        if sent[-1] == "status":
            reply = {"state": "not_found"}
        else:
            assert sent[-1] == "fence_unstarted" and req.params["baseline_process_generation"] == "pg1"
            assert req.params["original_params"] == {k: fixed[k] for k in ("build_id", "release_tag", "action", "rollback_of")}
            reply = {"state": "failed", "phase": "unstarted_fenced", "execution_started": "no",
                     "previous_build_id": "baseline", "build_id": fixed["build_id"]}
        return SimpleNamespace(extra={"update": {"operation_id": op, **reply},
            "execution_identity": {"node_id": node, "scout_process_generation": "pg1",
                "node_connection_generation": "new-connection", "build": {"build_id": "baseline", "dirty": False}}})
    feature = {"id": "node.update", "contract_version": 1, "features": [P.SCOUT_UPDATE_FENCE_FEATURE]}
    live = SimpleNamespace(alive=True, owner_user_id=owner, node_id=node, draining=False, send=respond,
        scout_process_generation="pg1", node_connection_generation="new-connection", runtime_capabilities=[feature])
    registry._nodes[node] = live
    with patch.object(node_registry, "get_registry", return_value=registry):
        updates.request(node, owner, op, fixed)
        assert updates._prepare_tick(op)[1] == "submit"
        # Process dies after committing the handoff but before sending submit.
        await updates.tick(op)
        status = updates.get(node, op, owner=owner)
        assert status["can_reconcile_unstarted"] and status["update_hold"] and sent == ["status"]
        for field, value in (("scout_process_generation", "replacement"), ("runtime_capabilities", [])):
            with patch.object(live, field, value):
                assert not updates.get(node, op, owner=owner)["can_reconcile_unstarted"]
                try:
                    await updates.reconcile_unstarted(node, op, owner)
                except HTTPException as exc:
                    assert exc.status_code == 409
                else:
                    raise AssertionError("fenced without process generation/feature")
        final = await updates.reconcile_unstarted(node, op, owner)
        assert final["state"] == "failed" and not final["update_hold"] and final["result"]["phase"] == "unstarted_fenced"
        assert (await updates.reconcile_unstarted(node, op, owner))["state"] == "failed"
        assert sent == ["status", "fence_unstarted"]


async def stale_update_replies(updates, node_registry, fixed):
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.scout_update import ScoutUpdate
    owner, target = "fixture-owner", fixed["build_id"]
    registry = node_registry.NodeRegistry()
    persist = updates._persist_reply
    for state in ("busy", "succeeded"):
        nid, op = "node" + state, "retired-reply-" + state
        async def send(_kind, payload, **_kwargs):
            status = payload.params["action"] == "status"
            receipt = ({"state": "not_found"} if status else
                       {"state": state, "build_id": target, "running_build_id": target, "running_version_verified": True})
            return SimpleNamespace(extra={"update": {**receipt, "operation_id": op}, "execution_identity": {
                "node_id": nid, "scout_process_generation": "pg", "node_connection_generation": "conn",
                "build": {"build_id": "old" if status else target, "dirty": False}}})
        live = SimpleNamespace(node_id=nid, owner_user_id=owner, alive=True, draining=False, send=send,
            node_connection_generation="conn", scout_process_generation="pg",
            runtime_capabilities=[{"id": "node.update", "contract_version": 1}])
        registry._nodes[nid] = live
        def disconnect_before_commit(*args):
            # _send already verified live; replace it while the DB phase was queued.
            registry._nodes[nid] = SimpleNamespace(**{**vars(live), "node_connection_generation": "replacement"})
            persist(*args)
        with patch.object(node_registry, "get_registry", return_value=registry), \
                patch.object(updates, "_persist_reply", side_effect=disconnect_before_commit):
            updates.request(nid, owner, op, fixed)
            await updates.tick(op)
            with session_scope() as db:
                row = db.get(ScoutUpdate, op)
                assert row.state == "installing" and row.slot == nid and row.dispatched_at
                assert row.result["last_submit_observation"]["outcome"] == "unknown"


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
            def get_lifecycle(node_id, operation_id):
                result=updates.get(node_id,operation_id)
                result.pop('current_idle_observation',None)
                return result
            catalog={x['name']:x for x in rMcp._catalog_payload()}
            for name in ('scout_update','scout_update_status','scout_update_cancel','scout_update_reconcile_unstarted'):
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
                rRuntime.update_scout('testnode',body,{'user_id':'test-owner'})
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
            live.node_id, live.send = 'testnode', AsyncMock()
            live.node_connection_generation, live.scout_process_generation = 'conn', 'pg'
            registry = node_registry.NodeRegistry()
            registry._nodes[live.node_id] = live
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
                with patch.object(updates,'occupancy',return_value={'blocked':True}),patch.object(updates,'_send',new_callable=AsyncMock) as send:
                    asyncio.run(updates.tick(op));send.assert_not_called()
                    assert get_lifecycle('testnode',op)['state']=='waiting_idle'
                with session_scope() as db:
                    try:updates.check_admission(db,['testnode'])
                    except HTTPException as exc:assert exc.status_code==409
                    else:raise AssertionError('New work bypassed pending maintenance hold')
                with patch.object(updates,'occupancy',return_value={'blocked':False}),patch.object(updates,'_send',new_callable=AsyncMock) as send:
                    send.return_value={'operation_id':op,'state':'installing'}
                    asyncio.run(updates.tick(op));asyncio.run(updates.tick(op))
                    assert [call.args[1] for call in send.await_args_list]==['submit','status']
                    assert get_lifecycle('testnode',op)['state']=='installing'
                    try:updates.cancel('testnode',op)
                    except HTTPException as exc:assert exc.status_code==409
                    else:raise AssertionError('Installing operation forcibly cancelled')
                    send.return_value={'operation_id':op,'state':'succeeded','build_id':fixed['build_id'],'_loaded_build_id':fixed['build_id'],'_authenticated_node':'testnode','_authenticated_owner':'test-owner','running_version_verified':False,'running_build_id':fixed['build_id']}
                    asyncio.run(updates.tick(op))
                    assert get_lifecycle('testnode',op)['state']=='needs_operator'
                    assert get_lifecycle('testnode',op)['update_hold']
                    send.return_value={'operation_id':op,'state':'succeeded','build_id':fixed['build_id'],'_loaded_build_id':fixed['build_id'],'_authenticated_node':'testnode','_authenticated_owner':'test-owner','running_version_verified':True,'running_build_id':fixed['build_id']}
                    asyncio.run(updates.tick(op))
                    final=get_lifecycle('testnode',op)
                    assert final['state']=='succeeded' and final['running_version_verified'] and not final['update_hold']
                expired_op='maintenance-expired-01'
                with patch.object(updates.time,'time',return_value=1000):
                    original=updates.request('testnode','test-owner',expired_op,fixed)
                with patch.object(updates.time,'time',return_value=3000):
                    expired=get_lifecycle('testnode',expired_op)
                    assert expired['state']=='expired' and not expired['update_hold']
                    assert expired['dispatched_at'] is None
                    assert expired['result']['reason_code']=='idle_expired_before_submit'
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
                    expired_again=get_lifecycle('testnode',expired_op)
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
                        return {'operation_id':operation,'state':'succeeded','build_id':fixed['build_id'],'_loaded_build_id':fixed['build_id'],'_authenticated_node':'testnode','_authenticated_owner':'test-owner',
                                'running_build_id':fixed['build_id'],'running_version_verified':True}
                    with patch.object(updates,'occupancy',return_value={'blocked':False}),patch.object(updates,'_send',side_effect=send),patch.object(updates.time,'time',return_value=5000):
                        first=asyncio.create_task(updates.tick(expired_op))
                        await started.wait()
                        with patch.object(updates.time,'time',return_value=9999):
                            installing=get_lifecycle('testnode',expired_op)
                            assert installing['state']=='installing' and installing['update_hold']
                            assert updates.request('testnode','test-owner',expired_op,fixed)==installing
                            try:updates.request('testnode','test-owner',expired_op,fixed,resume_expired_deadline=installing['deadline'])
                            except HTTPException as exc:assert exc.status_code==409
                            else:raise AssertionError('Dispatched operation resumed')
                            await updates.tick(expired_op)
                        release.set();await first
                        result=get_lifecycle('testnode',expired_op)
                        assert result['state']=='succeeded' and not result['update_hold']
                        assert result['result']['running_version_verified'] is True
                asyncio.run(delayed_receipt())
                from mino_nexus.models.run import AppRegressionRun
                from mino_nexus.models.device_reservation import DeviceReservation
                from mino_nexus.models.node_tool_task import NodeToolTask
                payload={'sns':['fixture-web'],'device_targets':{'fixture-web':{'node_id':'testnode','platform':'web'}}}
                with session_scope() as db:
                    db.add(AppRegressionRun(run_id='queued-fixture',owner_user_id='test-owner',status='queued',payload=payload))
                    db.add(AppRegressionRun(run_id='isolated-fixture',owner_user_id='test-owner',status='done',payload=payload))
                    db.add(DeviceReservation(resource_key='web:fixture-web:lane:0',run_id='isolated-fixture'))
                    db.add(AppRegressionRun(run_id='private-fixture',owner_user_id='private-owner',status='running',payload=payload))
                    db.add(NodeToolTask(task_id='tool-fixture',owner_user_id='test-owner',operation_id='tool-fixture-op',node_id='testnode',
                        tool_id='chromium',action='install',active_slot='fixture-slot',process_generation='fixture',state='unknown',created_at=0,updated_at=0))
                with session_scope() as db:
                    details=updates.occupancy(db,'testnode','test-owner')
                    assert details['blocked'] and details['other_owner_occupancy']
                    assert {item['task_id'] for item in details['owner_visible_items']}=={'isolated-fixture','tool-fixture'}
                    assert 'private-fixture' not in str(details) and 'queued-fixture' not in str(details)
                    assert any(item.get('terminal_retained') for item in details['owner_visible_items'])
                diagnostic_op='maintenance-diagnostic-01'
                with patch.object(updates.time,'time',return_value=13000):
                    updates.request('testnode','test-owner',diagnostic_op,fixed)
                    with patch.object(updates,'_send',new_callable=AsyncMock) as send:
                        asyncio.run(updates.tick(diagnostic_op));send.assert_not_called()
                    row=updates.get('testnode',diagnostic_op,owner='test-owner')
                    last=row['result']['last_idle_observation']
                    assert last['reason_codes']==['persisted_occupancy'] and last['source']=='maintenance_worker'
                    assert row['current_idle_observation']['source']=='status_request'
                    assert row['result']==updates.get('testnode',diagnostic_op)['result']
                    try:updates.get('testnode',diagnostic_op,owner='another-owner')
                    except HTTPException as exc:assert exc.status_code==404
                    else:raise AssertionError('Owner-scoped diagnostic identifiers leaked')
                    try:updates.cancel('testnode',diagnostic_op,owner='another-owner')
                    except HTTPException as exc:assert exc.status_code==404
                    else:raise AssertionError('Cross-owner cancellation exposed diagnostics or changed the gate')
                with patch.object(updates.time,'time',return_value=15000):
                    row=updates.get('testnode',diagnostic_op)
                    assert row['state']=='expired' and not row['update_hold']
                    assert row['result']['last_idle_observation']==last
                    assert row['current_idle_observation']['reason_codes']==['persisted_occupancy']
                    assert row['current_idle_observation']['waiting_idle'] is False
                with session_scope() as db:
                    db.query(DeviceReservation).filter_by(run_id='isolated-fixture').delete()
                    db.query(AppRegressionRun).filter(AppRegressionRun.run_id.in_(['isolated-fixture','private-fixture'])).delete(synchronize_session=False)
                    db.query(NodeToolTask).filter_by(task_id='tool-fixture').delete()
                with session_scope() as db:
                    assert not updates.busy(db,'testnode')
                gate_op='maintenance-gate-reasons'
                with patch.object(updates.time,'time',return_value=20000):
                    updates.request('testnode','test-owner',gate_op,fixed)
                    for field,value,reason in [('alive',False,'node_offline'),('owner_user_id','different-owner','node_owner_mismatch'),
                            ('runtime_capabilities',[],'node_update_v1_missing'),('draining',True,'node_draining')]:
                        original=getattr(live,field);setattr(live,field,value)
                        try:
                            with patch.object(updates,'_send',new_callable=AsyncMock) as send:
                                asyncio.run(updates.tick(gate_op));send.assert_not_called()
                            assert reason in updates.get('testnode',gate_op)['result']['last_idle_observation']['reason_codes']
                        finally:setattr(live,field,original)
                    with patch.object(updates,'occupancy',side_effect=ValueError('private fixture must not leak')),patch.object(updates,'_send',new_callable=AsyncMock) as send:
                        asyncio.run(updates.tick(gate_op));send.assert_not_called()
                        observation=updates.get('testnode',gate_op)['current_idle_observation']
                        assert observation['reason_codes']==['occupancy_observation_unavailable']
                        assert observation['occupancy']=={'state':'unknown','error_type':'ValueError'}
                    updates.cancel('testnode',gate_op)
                busy_op='maintenance-scout-busy-01'
                with patch.object(updates.time,'time',return_value=30000):
                    updates.request('testnode','test-owner',busy_op,fixed)
                    with patch.object(updates,'_send',new_callable=AsyncMock,return_value={'operation_id':busy_op,'state':'busy','reason_code':'active_script','reason':'fixture script still running'}) as send:
                        asyncio.run(updates.tick(busy_op));send.assert_awaited_once()
                    row=updates.get('testnode',busy_op)
                    assert row['dispatched_at'] is None and row['state']=='waiting_idle'
                    assert row['result']['last_submit_observation']=={'submitted_at':30000,'outcome':'rejected_busy','baseline_process_generation':'pg',
                        'busy_reason':{'reason_code':'active_script','reason':'fixture script still running'}}
                with patch.object(updates.time,'time',return_value=32000):
                    row=updates.get('testnode',busy_op)
                    assert row['state']=='expired' and row['dispatched_at'] is None
                    assert row['result']['reason_code']=='idle_expired_after_busy'
                    assert row['result']['last_submit_observation']['outcome']=='rejected_busy'
                    assert row['result']['last_submit_observation']['busy_reason']=={'reason_code':'active_script','reason':'fixture script still running'}
                    assert row['result']['last_idle_observation']['reason_codes']==[]
                legacy_op='maintenance-scout-legacy-busy'
                with patch.object(updates.time,'time',return_value=33000):
                    updates.request('testnode','test-owner',legacy_op,fixed)
                    with patch.object(updates,'_send',new_callable=AsyncMock,return_value={'operation_id':legacy_op,'state':'busy'}):
                        asyncio.run(updates.tick(legacy_op))
                    assert updates.get('testnode',legacy_op)['result']['last_submit_observation']['busy_reason']=={
                        'reason_code':'scout_busy_reason_unavailable'}
                with patch.object(updates.time,'time',return_value=35000):
                    row=updates.get('testnode',legacy_op)
                    assert row['state']=='expired' and not row['update_hold']
                    assert row['result']['last_submit_observation']['busy_reason']['reason_code']=='scout_busy_reason_unavailable'
                    with patch.object(updates,'_send',new_callable=AsyncMock) as send:
                        asyncio.run(updates.tick(legacy_op));send.assert_not_called()
            asyncio.run(stale_update_replies(updates, node_registry, fixed))
            asyncio.run(crash_before_send(updates, node_registry, fixed))
            print("PASS: lost pre-send handoff, unknown hold, same-process fenced recovery, no install replay")
            print('PASS: MCP maintenance exposed; no QA binding; MCP-only; ownership; busy wait; original-operation anti-replay; runtime build verification; expiration releases admission; explicit CAS recovery; duplicate recovery; active hold conflict; late receipt frozen; owner-scoped occupancy diagnostics; retained expiry evidence; Scout busy-submit distinguished')


if __name__=='__main__':main()
