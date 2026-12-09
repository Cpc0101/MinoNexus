#!/usr/bin/env python3
"""Offline V2 lifecycle, diagnostic privacy/scale, and dispatcher short-circuits."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-diagnostics-v2-') as directory:
        os.environ.update(MINO_NEXUS_DATA_DIR=directory,MINO_NEXUS_DEV_DATA_DIR=directory,MINO_NEXUS_PUBLIC_URL='https://nexus.example.invalid')
        import mino_nexus.startup
        from fastapi import HTTPException,FastAPI
        from fastapi.testclient import TestClient
        from mino_nexus.core.database import DB_PATH,ensure_db,session_scope
        from mino_nexus.models.scout_update import ScoutUpdate
        from mino_nexus.models.node import Node
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.models.device_reservation import DeviceReservation
        from mino_nexus.models.node_tool_task import NodeToolTask
        from mino_nexus.resources import scout_updates as u,node_registry,scout_update_diagnostics as d
        from mino_nexus.resources.node_store import node_visible
        from mino_nexus.api import rRuntime,rMcp
        assert DB_PATH.resolve().parent==Path(directory).resolve();ensure_db()
        owner,node,op='Owner-01','diagnosticnode','diagnostic-operation'
        sess={'user_id':owner,'studio_id':'same'}
        app=FastAPI();app.include_router(rRuntime.router)
        app.dependency_overrides[rRuntime.current_session]=lambda:sess
        client=TestClient(app)
        live=SimpleNamespace(alive=True,owner_user_id=owner,draining=False,studio_id='same',scout_version='fixture',runtime_capabilities=[{'id':'node.update','contract_version':1}])
        registry=SimpleNamespace(get_node=lambda _:live)
        fixed=dict(build_id='fixed',release_tag='v1',action='update',rollback_of='',wait_seconds=1800,reason='fixture')
        with session_scope() as db:db.add(Node(node_id=node,owner_user_id=owner,studio_id='same',extra={}))
        assert node_visible({'owner_user_id':owner},sess)
        assert node_visible({'owner_user_id':'owner01'},sess)
        assert not node_visible({'owner_user_id':'other','studio_id':'same'},sess)
        def snapshot():
            with session_scope() as db:
                return json.dumps({m.__tablename__:sorted([dict((c.name,getattr(r,c.name)) for c in m.__table__.columns) for r in db.query(m)],key=lambda x:json.dumps(x,sort_keys=True)) for m in (ScoutUpdate,AppRegressionRun,DeviceReservation,NodeToolTask)},sort_keys=True)
        def read(opid=op):
            before=snapshot()
            with patch.object(u,'tick',new_callable=AsyncMock) as tick,patch.object(u,'_send',new_callable=AsyncMock) as send,patch.object(u,'hold',side_effect=AssertionError('diagnostic called hold')):
                result=d.diagnose(node,sess,opid);tick.assert_not_called();send.assert_not_called()
            assert snapshot()==before
            assert result['scheduler']['reason']=='tick_not_observed'
            return result
        def denied(call):
            try:call()
            except HTTPException as exc:assert exc.status_code==404
            else:raise AssertionError('Unauthorized disclosure')
        def run(rid,who=owner,status='failed',sns=None):
            sns=sns or ['web'+node]
            return AppRegressionRun(run_id=rid,owner_user_id=who,status=status,sn=sns[0],payload={'sns':sns,'device_targets':{sn:{'sn':sn,'platform':'web','node_id':node if sn=='web'+node else 'anothernode'} for sn in sns}})
        with patch.object(node_registry,'get_registry',return_value=registry),patch.object(rRuntime,'get_registry',return_value=registry):
            with patch.object(u.time,'time',return_value=1000):u.request(node,owner,op,fixed)
            with patch.object(u.time,'time',return_value=3000),patch.object(u,'_send',new_callable=AsyncMock) as send:
                response=client.get(f'/runtime/nodes/{node}/update-status',params={'operation_id':op})
                assert response.status_code==200 and 'expired' in response.text
                with session_scope() as db:
                    row=db.get(ScoutUpdate,op);assert row.state=='expired' and row.slot is None
                # API recovery uses the original owner representation from its session.
                app.dependency_overrides[rRuntime.current_session]=lambda:{'user_id':owner}
                for _ in range(2):
                    response=client.post(f'/runtime/nodes/{node}/update',json={**fixed,'operation_id':op,'resume_expired_deadline':2800})
                    assert response.status_code==200 and response.json()['data']['deadline']==4800
                app.dependency_overrides[rRuntime.current_session]=lambda:sess
                send.assert_not_called()
            with session_scope() as db:db.get(ScoutUpdate,op).deadline=1
            assert read()['state']=='expired_pending_convergence' and read('')['operation_id']==op
            assert 'checks' in json.dumps(rRuntime.scout_update_diagnostics(node,op,sess))
            before=snapshot()
            with patch.object(u,'tick',new_callable=AsyncMock) as tick,patch.object(u,'_send',new_callable=AsyncMock) as send:
                assert client.get(f'/runtime/nodes/{node}/update-diagnostics',params={'operation_id':op}).status_code==200
                tick.assert_not_called();send.assert_not_called()
            assert snapshot()==before
            denied(lambda:d.diagnose(node,{'user_id':'other','studio_id':'same'},op))
            live.owner_user_id='new-owner';denied(lambda:d.diagnose(node,sess,op));live.owner_user_id=owner
            with session_scope() as db:db.add(ScoutUpdate(operation_id='foreign-operation',node_id=node,owner_user_id='other',state='expired',params=fixed,result={},created_at=999999,deadline=1))
            denied(lambda:d.diagnose(node,sess,'foreign-operation'));assert read('')['operation_id']==op
            with session_scope() as db:db.add(ScoutUpdate(operation_id='collision-operation',node_id=node,owner_user_id='owner01',state='expired',params=fixed,result={},created_at=9999999,deadline=1))
            denied(lambda:d.diagnose(node,sess,'collision-operation'))
            denied(lambda:rRuntime.scout_update_status(node,'foreign-operation',sess))
            assert op in json.dumps(rRuntime.scout_update_status(node,'',sess))
            # The legacy status call above converged the elapsed deadline again.
            with session_scope() as db:db.get(ScoutUpdate,op).state='waiting_idle';db.get(ScoutUpdate,op).slot=node;db.get(ScoutUpdate,op).deadline=9999999999
            live.owner_user_id='owner01'
            assert read()['checks']['owner']['state']=='blocked'
            live.owner_user_id=owner
            for field,value,key in [('alive',False,'live_node'),('runtime_capabilities',[],'node_update_v1'),('draining',True,'not_draining')]:
                old=getattr(live,field);setattr(live,field,value);assert read()['checks'][key]['state']=='blocked';setattr(live,field,old)
            live.draining=True
            with patch.object(d,'_occupancy',side_effect=RuntimeError('private-poison')):
                result=read();assert result['checks']['not_draining']['state']=='blocked' and result['checks']['no_occupancy']['state']=='unknown'
                assert 'private-poison' not in json.dumps(result)
            live.draining=False
            with patch.object(registry,'get_node',side_effect=RuntimeError('registry-private')):
                try:read()
                except HTTPException as exc:assert exc.status_code==503 and 'registry-private' not in str(exc.detail)
                else:raise AssertionError('stale stored owner admitted')
            with patch.object(d,'session_scope',side_effect=RuntimeError('db-private')):
                try:d.diagnose(node,sess,op)
                except HTTPException as exc:assert exc.status_code==503 and 'db-private' not in str(exc.detail)
                else:raise AssertionError('Failed authorization did not close')
            class Poison:
                alive=False
                @property
                def runtime_capabilities(self):raise AssertionError('offline contract read')
            assert not u._supports(Poison())
            with session_scope() as db:db.get(ScoutUpdate,op).deadline=9999999999
            live.draining=True
            with patch.object(u,'busy',side_effect=AssertionError('draining read busy')),patch.object(u,'_send',new_callable=AsyncMock) as send:asyncio.run(u.tick(op));send.assert_not_called()
            live.draining=False
            with session_scope() as db:db.add(run('first-hit',status='running'))
            with session_scope() as db:
                original=db.query
                def query(model):
                    if model is NodeToolTask:raise AssertionError('first hit read later source')
                    return original(model)
                with patch.object(db,'query',side_effect=query):assert u.busy(db,node)
            with session_scope() as db:
                db.query(AppRegressionRun).delete();db.add(run('mixed-run',sns=['web'+node,'webanothernode']))
                for n in range(150):db.add(DeviceReservation(resource_key=f'web:web{node}:lane:{n:04}',run_id='mixed-run'))
                db.add(DeviceReservation(resource_key='web:webanothernode:lane:secret-other-node',run_id='mixed-run'));db.add(run('hidden-run','other',status='running'))
                db.add(DeviceReservation(resource_key=f'WEB:web{node}:lane:case-sensitive-secret',run_id='mixed-run'))
                db.add(DeviceReservation(resource_key=f'web:WEB{node.upper()}:lane:case-sensitive-secret',run_id='mixed-run'))
                for n in range(131):db.add(NodeToolTask(task_id=f'tool-{n:04}',owner_user_id=owner if n<130 else 'owner01',operation_id=f'op-{n}',node_id=node,tool_id='fixture',action='read',active_slot=f'slot-{n}',process_generation='fixture',state='unknown',snapshot={'secret':'private'},created_at=1,updated_at=1))
            result=read();occ=result['occupancy'];encoded=json.dumps(result)
            from mino_nexus.resources import node_tools
            with patch.object(node_tools,'get_registry',return_value=registry):
                denied(lambda:node_tools.read(node,owner,'tool-0130'))
                assert node_tools.read(node,owner,'tool-0000')['task_id']=='tool-0000'
                for persisted_owner in ('New-Owner',None):
                    with session_scope() as db:
                        if persisted_owner is None:db.delete(db.get(Node,node))
                        else:db.get(Node,node).owner_user_id=persisted_owner
                    denied(lambda:node_tools.read(node,owner,'tool-0000'))
                    before=snapshot()
                    try:read()
                    except HTTPException as exc:
                        assert exc.status_code==503 and exc.detail=={'reason_code':'current_persisted_owner_unconfirmed'}
                    else:raise AssertionError('Unconfirmed persisted owner exposed diagnostic')
                    assert snapshot()==before
                with session_scope() as db:db.add(Node(node_id=node,owner_user_id=owner,studio_id='same',extra={}))
                assert node_tools.read(node,owner,'tool-0000')['task_id']=='tool-0000'
            assert occ['blocked'] and occ['owned_blocker_count']==131 and len(occ['details'])==100 and occ['owned_details_truncated']
            first=occ['details'][0];assert first['reservation_count']==150 and len(first['reservation_ids'])==20 and first['reservations_truncated']
            assert first['reservation_ids']==sorted(first['reservation_ids'])
            assert occ['hidden_details_present'] and occ['hidden_blocker_count']=='not_disclosed'
            assert all(s not in encoded for s in ('secret-other-node','hidden-run','tool-0130','op-130','private','case-sensitive-secret'))
            assert read()['occupancy']==occ
            live.owner_user_id='owner01'
            collision=read()
            assert collision['checks']['owner']['state']=='blocked' and collision['occupancy']['details']==[]
            assert collision['occupancy']['owned_blocker_count']==0 and collision['occupancy']['hidden_details_present']
            live.owner_user_id=owner
            with session_scope() as db:db.get(ScoutUpdate,op).state='installing'
            with patch.object(d,'_occupancy',side_effect=AssertionError('nonwaiting occupancy')):assert read()['checks']['no_occupancy']['state']=='not_applicable'
            live.alive=False
            assert read()['state']=='not_applicable'
            live.alive=True
            with session_scope() as db:db.get(ScoutUpdate,op).state='waiting_idle';db.get(ScoutUpdate,op).slot=None
            assert read()['lifecycle']['state']=='not_current_maintenance_slot'
            with session_scope() as db:db.get(ScoutUpdate,op).slot=node;db.get(ScoutUpdate,op).dispatched_at=1
            assert read()['state']=='unknown'
            with session_scope() as db:db.get(ScoutUpdate,op).dispatched_at=None
            with session_scope() as db:
                db.query(NodeToolTask).delete();db.query(DeviceReservation).delete();db.query(AppRegressionRun).delete()
                db.get(ScoutUpdate,op).state='waiting_idle'
                db.add(run('a-good',status='running'))
                db.add(AppRegressionRun(run_id='z-poison',owner_user_id=owner,status='running',sn='fixture',payload={'sns':42}))
            partial=read()
            assert partial['checks']['no_occupancy']['state']=='blocked'
            assert partial['occupancy']['complete'] is False and partial['occupancy']['owned_count_complete'] is False
            assert partial['occupancy']['owned_blocker_count']==1
            with session_scope() as db:
                db.query(AppRegressionRun).delete()
                db.add(AppRegressionRun(run_id='same-run-poison',owner_user_id=owner,status='running',sn='fixture',payload={'sns':['web'+node,'broken'],'device_targets':{'web'+node:{'node_id':node,'platform':'web'},'broken':'invalid-target'}}))
            partial=read()
            assert partial['checks']['no_occupancy']['state']=='blocked'
            assert partial['occupancy']['complete'] is False and partial['occupancy']['owned_blocker_count']==1
            with session_scope() as db:
                db.query(AppRegressionRun).delete()
                sns=[f'web{node}{n}' for n in range(21)]
                db.add(AppRegressionRun(run_id='group-limit',owner_user_id=owner,status='running',sn=sns[0],
                    payload={'sns':sns,'device_targets':{sn:{'node_id':node,'platform':'web'} for sn in sns}}))
            groups=read()['occupancy']['details'][0]
            assert groups['reservation_details_unknown_reasons']==['target_group_limit'] and 'reservation_ids' not in groups
            from mino_nexus.resources import device_admission
            with patch.object(device_admission,'resource_group',side_effect=ValueError('private-group')):
                groups=read()['occupancy']['details'][0]
                assert groups['reservation_details_unknown_reasons']==['resource_group_resolution_failed'] and 'reservation_ids' not in groups
            # Legacy status hold remains node-level, not selected-operation-only.
            with session_scope() as db:
                db.get(ScoutUpdate,op).deadline=1
            live.owner_user_id='New-Owner'
            newer={'user_id':'New-Owner'}
            assert rRuntime.scout_update_status(node,'',newer)['data']['operation'] is None
            with session_scope() as db:
                assert db.get(ScoutUpdate,op).state=='expired' and db.get(ScoutUpdate,op).slot is None
                db.get(ScoutUpdate,op).state='waiting_idle';db.get(ScoutUpdate,op).slot=node
            with session_scope() as db:db.add(ScoutUpdate(operation_id='new-owner-history',node_id=node,owner_user_id='New-Owner',state='expired',params=fixed,result={},created_at=1,deadline=1))
            rRuntime.scout_update_status(node,'',newer)
            with session_scope() as db:assert db.get(ScoutUpdate,op).state=='expired' and db.get(ScoutUpdate,op).slot is None
            denied(lambda:d.diagnose(node,sess,op))
            with patch.object(registry,'get_node',side_effect=RuntimeError('registry-private')):
                try:d.diagnose(node,sess,op)
                except HTTPException as exc:assert exc.status_code==503
                else:raise AssertionError('Stale owner after change authorized')
            assert 'scout_update_diagnostics' in {x['name'] for x in rMcp._catalog_payload()}
        print('PASS V4: V3 regressions retained; persistent-owner changed/missing plus old live denies formal read and suppresses all diagnostic details/counts; lifecycle/dispatch unchanged')


if __name__=='__main__':main()
