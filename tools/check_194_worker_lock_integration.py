#!/usr/bin/env python3
""".194 durable-pulse integration: temporary SQLite, no service/device/API calls."""
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json, os, sqlite3, subprocess, sys, tempfile, time
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
OWNER='fixture-owner'


def setup(root):
    os.environ.update(MINO_NEXUS_DATA_DIR=str(root),MINO_NEXUS_DEV_DATA_DIR=str(root))
    import mino_nexus.startup
    from mino_nexus.core import database
    from sqlalchemy import event
    event.listen(database.engine,'connect',lambda c,_:c.execute('PRAGMA busy_timeout=120'))
    database.ensure_db()
    assert database.DB_PATH.parent.resolve()==root.resolve()
    return database


def seed(rid):
    from mino_nexus.casework import run_store
    case=run_store.seed_case(rid,dict(case_id='case',script_path='synthetic.py'),0,sn=rid)
    return run_store.put(dict(run_id=rid,owner_user_id=OWNER,status='running',durable_reconciliation=True,
        client_request_id=rid,request_digest='original-'+rid,sn=rid,sns=[rid],platform='android',cases=[case],
        device_targets={rid:dict(sn=rid,node_id='synthetic',platform='android')}))


def payload(doc):
    c=doc['cases'][0];sid=c['report_run_id']
    return dict(run_id=doc['run_id'],task_id=doc['run_id'],session_id=sid,attempt_id=sid,owner_user_id=OWNER,
        node_id='synthetic',case_id='case',sn=c['sn'],platform='android',script_path='synthetic.py',
        execution_unit_id=c['execution_unit_id'])


def adapters(root):
    from mino_nexus.casework import run_store,worker_checkpoint as C
    from mino_nexus.loop import case_exec,scout_record_tasks as tasks
    from mino_nexus.resources import scout_record_store as records
    from mino_nexus.core import protocol as P
    stack=ExitStack()
    def execute(*,run_id,cases,worker_checkpoint=None,**kwargs):
        for case in cases:
            assert C.allow_dispatch(run_id,worker_checkpoint,units=[case['execution_unit_id']])
            data=payload(dict(run_id=run_id,cases=[case]))
            records.register(node_id='synthetic',payload=data,context={})
            assert records.begin_legacy_submission(data['session_id'])==1
            with (root/'executions').open('a') as out:out.write(run_id+'\n')
            records.receive('synthetic',{**data,'status':'skipped','sealed':True,'summary_version':1,
                'execution_started':'no','execution_stopped':True})
            run_store.patch_case(run_id,'case',execution_unit_id=case['execution_unit_id'],status='skipped')
    def wire(row,node,cap,params):
        with (root/'lookups').open('a') as out:out.write(row['attempt_id']+'\t'+cap+'\n')
        assert row['task_id']=='unknown' and cap=='record.status', (row['task_id'],cap)
        return P.Result(run_id='unknown',status=P.EventStatus.FAIL,error='record_not_found')
    node=SimpleNamespace(node_id='synthetic',owner_user_id=OWNER,alive=True,send=True,runtime_capabilities=[])
    for mock in (patch.object(case_exec,'_run_case_list',side_effect=execute),
        patch.object(case_exec,'_release_completed_run'),patch.object(case_exec,'persist_run_finish'),
        patch.object(case_exec,'emit_testing_task'),patch('mino_nexus.casework.run_resource_release.release_run_resource_holdings'),
        patch('mino_nexus.loop.observe.persist_run_finish.persist_run_finish'),
        patch('mino_nexus.loop.observe.agent_stream.emit_testing_task'),
        patch('mino_nexus.resources.node_registry.get_registry',return_value=SimpleNamespace(get_node=lambda _:node)),
        patch.object(tasks,'_request',side_effect=wire)):
        stack.enter_context(mock)
    return stack


def prepare(root):
    db=setup(root)
    from mino_nexus.casework import run_store,worker_checkpoint as C
    from mino_nexus.loop.case_exec import _run_in_background
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import run_reconciliation as Q,scout_record_store as records
    from mino_nexus.models.run import AppRegressionRun
    from sqlalchemy.exc import OperationalError
    with execution_user(OWNER),adapters(root):
        original=seed('certified')
        unknown=seed('unknown');claim=C.transition('unknown',C.current(unknown));assert C.allow_dispatch('unknown',claim)
        data=payload(unknown);records.register(node_id='synthetic',payload=data,context={})
        assert records.begin_legacy_submission(data['session_id'])==1
        # The independent simulated end already executed once; its ACK was lost.
        (root/'executions').write_text('unknown\n')
        missing=seed('missing')
        with db.session_scope() as session:
            row=session.get(AppRegressionRun,'missing');value=dict(row.payload);value.pop(C.KEY);row.payload=value
        run_store._LIVE.clear()
        holder=sqlite3.connect(str(db.DB_PATH),timeout=0);holder.execute('BEGIN IMMEDIATE')
        started=time.monotonic()
        try:Q.claim(task_id='certified')
        except OperationalError as exc:assert exc.orig.sqlite_errorcode==5
        else:raise AssertionError('held writer must prevent durable claim')
        _run_in_background(run_id='certified',package='',playbook={},provider_id='',recovery_probe=True)
        assert time.monotonic()-started<2
        assert run_store.get('certified')[C.KEY]==original[C.KEY] and run_store.task_is_live(run_store.get('certified'))
        assert (root/'executions').read_text().splitlines()==['unknown']
        assert Q.get('certified')['claim_token']==''
        holder.rollback();holder.close()
        (root/'receipt.json').write_text(json.dumps(dict(request_id=original['client_request_id'],
            run_id=original['run_id'],unit=original['cases'][0]['execution_unit_id'],checkpoint=original[C.KEY],
            unknown_attempt=data['attempt_id'])))
    print('PASS held WAL writer: no dispatch, no false checkpoint/claim commit; original receipt retained')


def recover(root):
    db=setup(root)
    from mino_nexus.casework import run_store,worker_checkpoint as C
    from mino_nexus.loop import run_recovery,run_reconciler
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import run_reconciliation as Q,scout_record_store as records
    from mino_nexus.models.run_admission import RunAdmission
    from mino_nexus.models.run_reconciliation import RunReconciliation
    receipt=json.loads((root/'receipt.json').read_text())
    with execution_user(OWNER),adapters(root):
        # A normal due pulse must not rely on startup scanning to fence a
        # legacy plain script lacking positive admission evidence.
        run_reconciler.reconcile_now('missing')
        assert run_store.get('missing')['cases'][0]['execution_started']=='unknown'
        assert (root/'executions').read_text().splitlines()==['unknown']
        a=run_recovery.start_recovered_runs();b=run_recovery.start_recovered_runs()
        assert 'certified' in a and 'certified' in b and isinstance(a['certified'],dict)
        assert run_store.get('certified')[C.KEY]==receipt['checkpoint']
        duplicate=dict(run_id='different-proposed-id',owner_user_id=OWNER,status='running',
                       client_request_id=receipt['request_id'],request_digest='original-certified',cases=[])
        run_store._upsert_run(duplicate)
        assert duplicate['run_id']=='certified' and duplicate['cases'][0]['execution_unit_id']==receipt['unit']
        assert run_store.get('missing')['cases'][0]['execution_started']=='unknown'
        def kickoff(_):
            with execution_user(OWNER):run_reconciler.reconcile_now('certified')
        with ThreadPoolExecutor(max_workers=3) as pool:list(pool.map(kickoff,range(3)))
        # A concurrent schedule write may make the nonblocking checkpoint
        # probe yield. Bounded original due-work pulses must then advance it.
        for _ in range(3):
            if not run_store.task_is_live(run_store.get('certified')):
                break
            Q.schedule('certified',wake=True)
            run_reconciler.reconcile_now('certified')
        assert (root/'executions').read_text().splitlines()==['unknown','certified']
        doc=run_store.get('certified');assert doc['cases'][0]['execution_unit_id']==receipt['unit']
        assert not run_store.task_is_live(doc) and Q.get('certified')['state']=='finished'
        run_reconciler.reconcile_now('certified')
        for _ in range(3):
            Q.schedule('unknown',wake=True);run_reconciler.reconcile_now('unknown')
            job=Q.get('unknown');assert job['claim_token']=='' and job['state']=='pending'
        assert (root/'executions').read_text().splitlines()==['unknown','certified']
        assert set((root/'lookups').read_text().splitlines())=={receipt['unknown_attempt']+'\t'+'record.status'}
        assert records.get(receipt['unknown_attempt'])['context']['legacy_never_submitted'] is False
        assert run_store.task_is_live(run_store.get('unknown'))
        # Retired .194 scheduling tokens cannot advance the #13 checkpoint.
        Q.schedule('unknown',wake=True);work=Q.claim(task_id='unknown');before=C.current(run_store.get('unknown'))
        with db.session_scope() as session:
            row=session.get(RunReconciliation,'unknown');row.claim_until=0
        run_reconciler._execute(work)
        assert C.current(run_store.get('unknown'))==before
        with db.session_scope() as session:
            assert session.query(RunAdmission).filter_by(request_id='certified').count()==1
        assert (root/'executions').read_text().splitlines()==['unknown','certified']
    print('PASS .194 cold start/repeated scans/concurrent durable claims: certified original once, missing proof fenced, unknown status-only, retired token inert')


def multi_pulse(root):
    db=setup(root)
    from sqlalchemy import event
    from mino_nexus.casework import run_store,worker_checkpoint as C
    from mino_nexus.loop import case_exec,run_reconciler,scout_record_tasks as tasks
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import run_reconciliation as Q,scout_record_store as records
    from mino_nexus.core import protocol as P
    begins=[]
    event.listen(db.engine,'before_cursor_execute',
                 lambda c,cur,sql,p,ctx,many:begins.append(sql) if sql=='BEGIN IMMEDIATE' else None)
    with execution_user(OWNER):
        # 1. Idle claim must not acquire a SQLite writer lock.
        before=len(begins)
        assert Q.claim() is None
        assert len(begins)==before, f'idle claim took writer lock: {begins[before:]}'

        # 2. Multi-case formal task across multiple async pulses.
        cases=[
            run_store.seed_case('multi',dict(case_id='c1',script_path='synthetic.py'),0,sn='dev-m'),
            run_store.seed_case('multi',dict(case_id='c2',script_path='synthetic.py'),1,sn='dev-m'),
        ]
        run_store.put(dict(run_id='multi',owner_user_id=OWNER,status='running',durable_reconciliation=True,
            client_request_id='multi',request_digest='original-multi',sn='dev-m',sns=['dev-m'],platform='android',
            cases=cases,device_targets={'dev-m':dict(sn='dev-m',node_id='synthetic',platform='android')}))
        # Non-wake schedule on an already-registered reconciliation row takes 0 writer locks.
        before=len(begins)
        Q.schedule('multi',wake=False)
        assert len(begins)==before, f'noop schedule took writer lock: {begins[before:]}'

        dispatched=[]
        sealed={}
        finishes=[]
        emits=[]
        def execute_async(*,run_id,cases,worker_checkpoint=None,**kwargs):
            for case in cases:
                assert C.allow_dispatch(run_id,worker_checkpoint,units=[case['execution_unit_id']])
                sid=case['report_run_id']
                data=dict(run_id=run_id,task_id=run_id,session_id=sid,attempt_id=sid,owner_user_id=OWNER,
                    node_id='synthetic',case_id=case['case_id'],sn=case['sn'],platform='android',
                    script_path='synthetic.py',execution_unit_id=case['execution_unit_id'])
                records.register(node_id='synthetic',payload=data,context={})
                dispatched.append(case['case_id'])
                if run_id=='ui-no-req':
                    records.receive('synthetic',{**data,'status':'skipped','sealed':True,'summary_version':1,
                        'execution_started':'no','execution_stopped':True})
                    run_store.patch_case(run_id,case['case_id'],execution_unit_id=case['execution_unit_id'],status='skipped')
                    return None
                return {'execution_pending':True,'session_id':sid,'attempt_id':sid}
        def fake_wait(row):
            verdict=sealed.get(row['case_id'])
            if not verdict:
                return {'execution_pending':True,'session_id':row['session_id'],'attempt_id':row['attempt_id']}
            records.receive('synthetic',{**row['payload'],'status':verdict,'sealed':True,'summary_version':1,
                'execution_started':'yes' if verdict=='fail' else 'no','execution_stopped':True})
            run_store.patch_case(row['task_id'],row['case_id'],
                execution_unit_id=row['payload']['execution_unit_id'],status=verdict)
            return {'status':verdict}
        with patch.object(case_exec,'_run_case_list',side_effect=execute_async), \
             patch.object(case_exec,'_release_completed_run'), \
             patch.object(case_exec,'persist_run_finish',side_effect=finishes.append), \
             patch.object(case_exec,'emit_testing_task',side_effect=emits.append), \
             patch('mino_nexus.loop.observe.persist_run_finish.persist_run_finish',side_effect=finishes.append), \
             patch('mino_nexus.loop.observe.agent_stream.emit_testing_task',side_effect=emits.append), \
             patch('mino_nexus.casework.run_resource_release.release_run_resource_holdings'), \
             patch.object(tasks,'wait_attempt',side_effect=fake_wait):
            # Pulse 1: dispatches c1 only (execution_pending).
            run_reconciler.reconcile_now('multi')
            assert dispatched==['c1']
            assert run_store.task_is_live(run_store.get('multi'))
            # Pulse 2: c1 still running -> c2 must NOT dispatch early.
            Q.schedule('multi',wake=True);run_reconciler.reconcile_now('multi')
            assert dispatched==['c1']
            # Pulse 3: c1 seals as fail -> c2 dispatches once.
            sealed['c1']='fail'
            Q.schedule('multi',wake=True);run_reconciler.reconcile_now('multi')
            assert dispatched==['c1','c2']
            assert run_store.task_is_live(run_store.get('multi'))
            # Pulse 4: c2 seals as skipped -> run finishes with accurate fail status (not hardcoded done).
            sealed['c2']='skipped'
            Q.schedule('multi',wake=True);run_reconciler.reconcile_now('multi')
            final=run_store.get('multi')
            assert not run_store.task_is_live(final) and final['status']=='fail', final['status']
            assert finishes and any(e.get('event')=='task_finished' and e.get('run_id')=='multi' for e in emits)

            # 3. Fresh UI script run without client_request_id must execute, not fail as nexus_restarted.
            ui_case=run_store.seed_case('ui-no-req',dict(case_id='ui1',script_path='synthetic.py'),0,sn='dev-ui')
            ui_doc=run_store.put(dict(run_id='ui-no-req',owner_user_id=OWNER,status='running',
                durable_reconciliation=True,sn='dev-ui',sns=['dev-ui'],platform='android',cases=[ui_case],
                device_targets={'dev-ui':dict(sn='dev-ui',node_id='synthetic',platform='android')}))
            assert C.current(ui_doc) is not None
            run_reconciler.reconcile_now('ui-no-req')
            ui_final=run_store.get('ui-no-req')
            assert not run_store.task_is_live(ui_final) and ui_final['cases'][0]['status']=='skipped', ui_final
            assert ui_final['cases'][0].get('reason_code')!='nexus_restarted'

            # 4. Mixed evidence: c1 crossed allow_dispatch with missing ScoutRecord -> isolated; c2 stays pending.
            mix_cases=[
                run_store.seed_case('mix',dict(case_id='m1',script_path='synthetic.py'),0,sn='dev-mix'),
                run_store.seed_case('mix',dict(case_id='m2',script_path='synthetic.py'),1,sn='dev-mix'),
            ]
            mix_doc=run_store.put(dict(run_id='mix',owner_user_id=OWNER,status='running',durable_reconciliation=True,
                client_request_id='mix',request_digest='original-mix',sn='dev-mix',sns=['dev-mix'],platform='android',
                cases=mix_cases,device_targets={'dev-mix':dict(sn='dev-mix',node_id='synthetic',platform='android')}))
            mix_claim=C.transition('mix',C.current(mix_doc))
            assert C.allow_dispatch('mix',mix_claim,units=[mix_cases[0]['execution_unit_id']])
            Q.schedule('mix',wake=True);run_reconciler.reconcile_now('mix')
            mix_after=run_store.get('mix')
            assert run_store.task_is_live(mix_after)
            assert mix_after['cases'][0]['reason_code']=='coordinator_dispatch_unconfirmed'
            assert mix_after['cases'][0]['execution_started']=='unknown' and mix_after['cases'][0]['resource_isolated']
            assert mix_after['cases'][1]['status']=='pending'
    print('PASS multi-pulse, no-request-id UI run, idle zero-write claim/schedule, and mixed-evidence fencing')


def main():
    if len(sys.argv)>1:
        globals()[sys.argv[1]](Path(sys.argv[2]));return
    with tempfile.TemporaryDirectory(prefix='nexus194-lock-') as root:
        for stage in ('prepare','recover'):
            subprocess.run([sys.executable,'-B',__file__,stage,root],check=True,timeout=25)
    with tempfile.TemporaryDirectory(prefix='nexus194-multi-') as root:
        subprocess.run([sys.executable,'-B',__file__,'multi_pulse',root],check=True,timeout=25)
    print(json.dumps(dict(status='passed',production_access=False,real_physical_sqlite_connections=True,
                         public_formal_debug_claim_requests=0,simulated_executions={'unknown_original':1,'certified':1})))


if __name__=='__main__':main()
