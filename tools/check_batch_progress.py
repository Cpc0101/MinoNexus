#!/usr/bin/env python3
"""Disposable scheduling/read contracts with production functions and isolated SQLite."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-batch-check-') as temp:
        os.environ['MINO_NEXUS_DATA_DIR']=temp
        os.environ['MINO_NEXUS_DEV_DATA_DIR']=temp
        os.environ['MINO_NEXUS_MODE'] = 'development'
        import mino_nexus.startup
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session
        from mino_nexus.core.database import Base, ensure_db, session_scope
        from mino_nexus.core import protocol as P
        from mino_nexus.models.device_reservation import DeviceReservation
        from mino_nexus.resources import device_admission, node_registry, scout_record_store
        from mino_nexus.contract.batch_policy import batch_budget_seconds, finalize_admitted_budget
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.casework.task_snapshot import snapshot, wait
        from mino_nexus.casework import resource_transition
        from mino_nexus.loop import case_exec
        engine=create_engine('sqlite:///'+str(Path(temp)/'fixture.sqlite'))
        Base.metadata.create_all(engine,tables=[DeviceReservation.__table__])
        capacity=P.DeviceWorkload(sn='web', capability_id='web.lane.capacity',lanes_total=8,lanes_free=4,lanes_quarantined=0)
        claims=[P.DeviceWorkload(sn='web',run_id='outside',capability_id='web.lane.active') for _ in range(4)]
        registry=SimpleNamespace(resolve=lambda sn:(SimpleNamespace(device_workload=[capacity,*claims]),None))
        with Session(engine) as db, patch.object(node_registry,'get_registry',return_value=registry):
            for i in range(4): db.add(DeviceReservation(resource_key='web:web:lane:'+str(i),run_id='reserved'))
            db.commit()
            _, committed=device_admission._web_pool_context(db,'web',{'reserved'})
            assert committed==8
            for claim in claims: claim.run_id='reserved'
            assert device_admission._web_pool_context(db,'web',{'reserved'})[1]==4
        costs=[{'sn':'web','wall_budget_sec':150} for _ in range(23)]
        assert batch_budget_seconds(costs,{'web':'web'},4,lambda c:c['wall_budget_sec'])==1690
        assert batch_budget_seconds(costs,{'web':'android'},4,lambda c:c['wall_budget_sec'])==6450
        budget_doc=dict(cases=costs,platforms_by_sn={'web':'web'},execution_policy={'batch_deadline_at':7450,'batch_budget_seconds':6450,'run_wall_budget_sec':0})
        finalize_admitted_budget(budget_doc,{'web':4},lambda c:c['wall_budget_sec'])
        assert budget_doc['execution_policy']['batch_budget_seconds']==1690
        assert budget_doc['execution_policy']['batch_deadline_at']==2690
        budget_doc['execution_policy']['run_wall_budget_sec']=100
        old=budget_doc['execution_policy']['batch_deadline_at']
        finalize_admitted_budget(budget_doc,{'web':1},lambda c:c['wall_budget_sec'])
        assert budget_doc['execution_policy']['batch_deadline_at']==old
        doc=dict(run_id='run',status='running',sn='web',cases=[{'execution_unit_id':'u','case_id':'c','status':None,'phases':[{'name':'generate','state':'blocked'}]}])
        before=copy.deepcopy(doc)
        a=snapshot(doc); b=snapshot(doc,phase='generate',phase_status='blocked',status='pending',limit=1)
        assert a['version']==b['version'] and b['items'][0]['status']=='pending' and doc==before
        assert a['read_only'] and a['execution_pending']
        terminal=copy.deepcopy(doc); terminal.update(status='done'); terminal['cases'][0]['status']='blocked'
        assert not snapshot(terminal)['execution_pending']
        assert snapshot(terminal)['version']!=a['version']
        # Production shared queue: slow head does not strand fast items in one static bucket.
        cases=[{'case_id':str(i),'sn':'web','status':'pending','wall_budget_sec':10-i} for i in range(8)]
        native=[{'case_id':'native'+str(i),'sn':'phone','status':'pending'} for i in range(3)]
        task=dict(run_id='run',owner_user_id='owner',status='running',sn='web',platforms_by_sn={'web':'web','phone':'android'},cases=cases+native)
        seen, native_batches, lock=[],[],threading.Lock()
        fast_drained = threading.Event()
        helpers_saturated = False
        def execute(*,cases,**kwargs):
            if cases[0]['sn']=='phone': native_batches.append([c['case_id'] for c in cases])
            for case in cases:
                if case['case_id']=='0' and not helpers_saturated:
                    assert fast_drained.wait(5), 'the other lane did not drain the shared queue'
                with lock:
                    seen.append(case['case_id']); case['status']='pass'
                    if len(set(seen) & set(map(str,range(1,8)))) == 7:
                        fast_drained.set()
        def finish(run_id,**kwargs): task.update(status=kwargs['status']); return task
        with patch.object(case_exec.run_store,'get',return_value=task), \
             patch.object(case_exec.run_store,'_fetch_payloads',return_value=[task]), patch.object(scout_record_store,'for_task',return_value=[]), \
             patch.object(resource_transition,'mark_web_run_devices'), patch.object(case_exec,'_web_workers_for',return_value=2), \
             patch.object(case_exec,'user_thread',side_effect=lambda **kw:threading.Thread(**kw)), \
             patch.object(case_exec,'_run_case_list',side_effect=execute), patch.object(case_exec.run_store,'finish',side_effect=finish), \
             patch.object(case_exec.run_store,'cancel_requested',return_value=False), patch.object(case_exec,'persist_run_finish'), \
             patch.object(case_exec,'emit_testing_task'), patch.object(case_exec,'_release_completed_run'):
            case_exec._run_in_background.__wrapped__(run_id='run',package='',playbook={},provider_id='')
            assert len(seen)==len(set(seen))==11 and native_batches==[['native0','native1','native2']]
            assert seen.index('7') < seen.index('0') and task['status']=='done'
            helpers_saturated = True
            seen.clear(); native_batches.clear(); task['status']='running'
            for c in task['cases']: c['status']='pending'
            from threading import BoundedSemaphore
            fixtures = [BoundedSemaphore(1), BoundedSemaphore(1)]
            for permits in fixtures: permits.acquire()
            with patch.object(case_exec, '_GROUP_HELPERS', fixtures[0]), patch.object(case_exec, '_WEB_HELPERS', fixtures[1]):
                case_exec._run_in_background.__wrapped__(run_id='run',package='',playbook={},provider_id='')
            assert len(seen)==len(set(seen))==11 and task['status']=='done'
        task['status']='running'
        for c in task['cases']: c['status']='pending'
        def crash(**kwargs): raise RuntimeError('fixture worker crash')
        with patch.object(case_exec.run_store,'get',return_value=task), \
             patch.object(case_exec.run_store,'_fetch_payloads',return_value=[task]), patch.object(scout_record_store,'for_task',return_value=[]), \
             patch.object(resource_transition,'mark_web_run_devices'), patch.object(case_exec,'_web_workers_for',return_value=2), \
             patch.object(case_exec,'user_thread',side_effect=lambda **kw:threading.Thread(**kw)), \
             patch.object(case_exec,'_run_case_list',side_effect=crash), patch.object(case_exec.run_store,'finish',side_effect=finish), \
             patch.object(case_exec,'persist_run_finish'), patch.object(case_exec,'emit_testing_task'), patch.object(case_exec,'_release_completed_run'):
            case_exec._run_in_background.__wrapped__(run_id='run',package='',playbook={},provider_id='')
        assert task['status']=='failed'
        import asyncio
        from mino_nexus.platform.identity import execution_user
        ensure_db()
        with session_scope() as db:
            db.add(AppRegressionRun(run_id='run', owner_user_id='owner', status=doc['status'], payload=doc))
        result=asyncio.run(wait('run', 'owner', a['version'], .02))
        assert result['wait_timed_out'] and not result['changed']
        with session_scope() as db:
            row=db.get(AppRegressionRun, 'run')
            row.status, row.payload = terminal['status'], terminal
        result=asyncio.run(wait('run', 'owner', snapshot(terminal)['version'], 1))
        assert not result['wait_timed_out']
        raw=P.ScriptRun(run_id='r',session_id='s',case_id='c',sn='web',platform='web',repo_url='https://example.invalid/repo.git',task_id='r',attempt_id='s',owner_user_id='owner',script_path='case.py',phase_budgets={'generate':240})
        decoded=P.load_script_run(P.dump_script_run(raw))
        assert decoded.phase_budgets=={'generate':240}
        caps=[{'id':'case.flow','contract_version':1,'features':['phase_budgets','debug.wait','record.network']}]
        assert P.supports_flow_feature(caps,'phase_budgets')
        for old in (None, [], [{'id':'case.flow','contract_version':True,'features':['phase_budgets']}], [{'id':'case.flow','contract_version':1,'features':'phase_budgets'}]):
            assert not P.supports_flow_feature(old,'phase_budgets')
        from mino_nexus.loop.debug_cases import _call, DebugCallError
        old_node=SimpleNamespace(runtime_capabilities=[],send=lambda *a,**k: (_ for _ in ()).throw(AssertionError('unsupported request sent')))
        try: _call(old_node,'debug.wait',{})
        except DebugCallError as exc: assert exc.reason_code=='flow_wait_runtime_required'
        else: raise AssertionError('old node wait accepted')
        from mino_nexus.loop.scout_record_proxy import _request, RecordReadError
        old_node.owner_user_id='owner'; old_node.alive=True
        record=dict(task_id='r',session_id='s',attempt_id='s',node_id='node',owner_user_id='owner',sn='web')
        with patch('mino_nexus.loop.scout_record_proxy.get_registry',return_value=SimpleNamespace(get_node=lambda _:old_node)), execution_user('owner'):
            try: _request(record,'record.network')
            except RecordReadError as exc: assert exc.reason_code=='flow_record_runtime_required'
            else: raise AssertionError('old node network accepted')
        print('PASS: lane union external4+reserved4; same-run de-dup; finite batch budgets; read-only snapshot; shared queue unique units/native continuity, including saturated helpers; phase protocol')

if __name__=='__main__': main()
