"""Disposable retention protection, atomic recheck, clock and concurrency fixtures."""
import ast
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def scenario(root, concurrent=False):
    from sqlalchemy import create_engine,event,text
    from sqlalchemy.orm import sessionmaker
    from mino_nexus.core import database
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.run_admission import RunAdmission
    from mino_nexus.models.assistant import AssistantSubscription
    from mino_nexus.models.allure_report_work import AllureReportWork
    from mino_nexus.models.agent_workflow import AgentWorkflow
    from mino_nexus.casework import run_store
    from mino_nexus.platform.identity import execution_user
    path=Path(root)/('parallel.sqlite' if concurrent else 'protection.sqlite')
    engine=create_engine('sqlite:///'+str(path),connect_args={'check_same_thread':False,'timeout':2})
    database.Base.metadata.create_all(engine,tables=[AppRegressionRun.__table__,RunAdmission.__table__,AgentWorkflow.__table__,AssistantSubscription.__table__,AllureReportWork.__table__])
    factory=sessionmaker(bind=engine);owner='fixture-owner'
    targets=['admission','derived','workflow','pending','isolated','eligible']
    current={'run_id':'current','owner_user_id':owner,'status':'running','cases':[],'started_at':'2026-01-03T00:00:00Z'}
    with factory.begin() as db:
        for rid in targets+['queued','running']+['filler-'+str(i) for i in range(400)]+['parent','current']:
            status=rid if rid in {'queued','running'} else 'running' if rid=='current' else 'pass'
            doc={'run_id':rid,'owner_user_id':owner,'status':status,'cases':[],'write_safety':{},'started_at':'2026-01-01T00:00:00Z'}
            if rid=='current':doc=deepcopy(current)
            if rid=='parent':doc['derived_from']='derived'
            if rid in {'pending','isolated'}:doc['write_safety']={'original':{'state':rid,'sn':'fixture-sn'}}
            db.add(AppRegressionRun(run_id=rid,owner_user_id=owner,status=status,started_at=doc['started_at'],payload=doc))
            if rid=='admission' or rid=='parent' or rid.startswith('filler-'):
                db.add(RunAdmission(id='admit-'+rid,owner_user_id=owner,request_id='request-'+rid,request_digest='fixture',run_id=rid))
        db.add(AgentWorkflow(owner_user_id=owner,workflow_id='wf',state={'task_contexts':{'workflow':{}}},revision=1,updated_at='fixture'))
    run_store._LIVE.clear()
    run_store._LIVE.update({rid:{'run_id':rid} for rid in targets})
    with patch.object(database,'engine',engine),patch.object(database,'SessionLocal',factory),patch.object(database,'ensure_db'):
        if concurrent:
            updated=threading.Event();trim_requested=threading.Event()
            @event.listens_for(engine,'before_cursor_execute')
            def update_boundary(conn,cursor,statement,params,context,many):
                if statement.startswith('UPDATE app_regression_runs'):
                    updated.set();assert trim_requested.wait(2)
            run_store._TRIM_NEXT_AT=time.monotonic()+60
            def writer():
                with execution_user(owner):run_store.put({**current,'derived_from':'eligible'})
            def cleaner():
                assert updated.wait(2);trim_requested.set()
                run_store._trim_runs()
            with ThreadPoolExecutor(max_workers=2) as pool:
                a=pool.submit(writer);b=pool.submit(cleaner)
                a.result(timeout=5);b.result(timeout=5)
        else:
            run_store._trim_runs()
        with factory() as db:
            present={r.run_id for r in db.query(AppRegressionRun).all()}
            if concurrent:assert db.get(AppRegressionRun,'current').payload['derived_from']=='eligible'
        protected=set(targets)-{'eligible'}|{'queued','running'}
        assert protected<=present
        assert ('eligible' in present)==concurrent
        assert ('eligible' in run_store._LIVE)==concurrent
        # Schedule tests use real cleanup, controlled monotonic time and the same lock.
        clock=[100.0]
        real_trim=run_store._trim_runs
        with patch.object(run_store,'time',SimpleNamespace(monotonic=lambda:clock[0],perf_counter=time.perf_counter)),patch.object(run_store,'_trim_runs',wraps=real_trim) as sweep:
            run_store._TRIM_NEXT_AT=0
            with run_store._LOCK:
                run_store.trim_history();run_store.trim_history()
                clock[0]=159.999;run_store.trim_history();assert sweep.call_count==1
                clock[0]=160.0;run_store.trim_history();assert sweep.call_count==2
        with patch.object(run_store,'time',SimpleNamespace(monotonic=lambda:clock[0])),patch.object(run_store,'_trim_runs',side_effect=RuntimeError('fixture')) as sweep:
            run_store._TRIM_NEXT_AT=0
            with run_store._LOCK:
                try:run_store.trim_history()
                except RuntimeError:pass
                else:raise AssertionError('Cleanup error was hidden')
                run_store.trim_history();assert sweep.call_count==1
    engine.dispose();run_store._LIVE.clear()
    print('PASS: '+('actual concurrent put reference protected before serialized deletion' if concurrent else 'admission/derived/workflow/pending/isolated/live protection; eligible-only deletion'))
    print('PASS: sixty-second bounded attempts, exact boundary, failures propagate and back off')


def main():
    root=Path(__file__).resolve().parents[1]
    print('Protection fixtures exercise independent bounded cleanup and atomic deletion rechecks')
    with tempfile.TemporaryDirectory(prefix='retention-safety-') as directory:
        os.environ['MINO_NEXUS_DATA_DIR']=directory;os.environ['MINO_NEXUS_DEV_DATA_DIR']=directory
        scenario(directory);scenario(directory,True)


if __name__=='__main__':main()


def independent_boundaries():
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from mino_nexus.core import database
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.run_admission import RunAdmission
    from mino_nexus.models.assistant import AssistantSubscription
    from mino_nexus.models.allure_report_work import AllureReportWork
    from mino_nexus.models.agent_workflow import AgentWorkflow
    from mino_nexus.casework import run_store
    with tempfile.TemporaryDirectory(prefix='retention-boundaries-') as root:
        engine=create_engine('sqlite:///'+root+'/fixture.sqlite',connect_args={'check_same_thread':False})
        with engine.connect() as conn:conn.exec_driver_sql('PRAGMA journal_mode=WAL')
        database.Base.metadata.create_all(engine,tables=[AppRegressionRun.__table__,RunAdmission.__table__,AgentWorkflow.__table__,AssistantSubscription.__table__,AllureReportWork.__table__])
        factory=sessionmaker(bind=engine)
        def seed():
            with factory.begin() as db:
                db.query(AgentWorkflow).delete();db.query(RunAdmission).delete();db.query(AppRegressionRun).delete()
                for i in range(605):
                    rid=f'r{i:04}'
                    doc={'run_id':rid,'status':'pass','write_safety':{}}
                    db.add(AppRegressionRun(run_id=rid,owner_user_id='owner',status='pass',started_at=f'{i:06}',payload=doc))
                    if i<200:db.add(RunAdmission(id=rid,owner_user_id='owner',request_id=rid,request_digest='fixture',run_id=rid))
            run_store._TRIM_CURSOR=0
        def present(rid):
            with factory() as db:return db.get(AppRegressionRun,rid) is not None
        with patch.object(database,'engine',engine),patch.object(database,'SessionLocal',factory),patch.object(database,'ensure_db'):
            seed()
            # Reach the unprotected suffix through two bounded protected batches.
            run_store._trim_runs();assert run_store._TRIM_CURSOR==100
            run_store._trim_runs();assert run_store._TRIM_CURSOR==200
            actual=run_store._retention_refs;calls=[0]
            def new_reference(conn, ids):
                refs=actual(conn,ids);calls[0]+=1
                if calls[0]==1:
                    # A different committed writer changes references after the read snapshot.
                    with factory.begin() as db:
                        db.add(AgentWorkflow(owner_user_id='owner',workflow_id='new',state={'task_contexts':{'r0200':{}}},revision=1,updated_at='fixture'))
                        row=db.get(AppRegressionRun,'r0201');row.payload={**row.payload,'write_safety':{'original':{'state':'pending','sn':'fixture'}}}
                        db.get(AppRegressionRun,'r0202').status='running'
                return refs
            with patch.object(run_store,'_retention_refs',side_effect=new_reference):run_store._trim_runs()
            assert calls[0]==2
            assert all(present(r) for r in ['r0200','r0201','r0202'])
            assert not present('r0203') and not present('r0204')
            print('PASS: separate committed workflow reference, unknown write and running transition rechecked before deletion')
            seed();run_store._trim_runs();run_store._trim_runs()
            with engine.connect() as writer:
                writer.exec_driver_sql('BEGIN IMMEDIATE')
                started=time.perf_counter()
                try:run_store._trim_runs()
                except Exception as exc:
                    assert 'locked' in str(exc).lower()
                else:raise AssertionError('writer contention not detected')
                assert time.perf_counter()-started<1
                writer.rollback()
            assert present('r0200')
            assert run_store._LOCK.acquire(blocking=False);run_store._LOCK.release()
            # A busy global lock is skipped, not waited upon.
            held=threading.Event();release=threading.Event()
            def lock_owner():
                with run_store._LOCK:held.set();assert release.wait(3)
            with ThreadPoolExecutor(max_workers=1) as pool:
                task=pool.submit(lock_owner);assert held.wait(2)
                run_store._TRIM_CURSOR=200;started=time.perf_counter();run_store._trim_runs()
                assert time.perf_counter()-started<1;release.set();task.result()
            assert present('r0200')
            for _ in range(8):run_store._trim_runs()
            assert not present('r0200')
            with factory() as db:assert db.query(AppRegressionRun).count()==600
            print('PASS: maintenance writer/global-lock contention defers without deleting; bounded cursor eventually reclaims all five eligible prefix rows')
        engine.dispose()


if __name__=='__main__':independent_boundaries()


def single_sweep():
    from mino_nexus.casework import run_store
    entered=threading.Event();release=threading.Event()
    def sweep():
        entered.set();assert release.wait(3)
    run_store._TRIM_NEXT_AT=0
    with patch.object(run_store,'_trim_runs',side_effect=sweep) as observed:
        with ThreadPoolExecutor(max_workers=2) as pool:
            active=pool.submit(run_store.trim_history);assert entered.wait(2)
            pool.submit(run_store.trim_history).result(timeout=2)
            release.set();active.result(timeout=2)
        assert observed.call_count==1
    print('PASS: concurrent policy invocations execute at most one sweep')


if __name__=='__main__':single_sweep()


def json_safety_and_policy():
    import asyncio
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from mino_nexus.core import database
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.run_admission import RunAdmission
    from mino_nexus.models.assistant import AssistantSubscription
    from mino_nexus.models.allure_report_work import AllureReportWork
    from mino_nexus.models.agent_workflow import AgentWorkflow
    from mino_nexus.casework import run_store
    missing=object()
    variants={'string':'{}','null':None,'array':[], 'number':3,'bool':False,
              'missing':missing,'missing-state':{'x':{}},'unknown':{'x':{'state':'unknown'}},
              'bad-entry':{'x':'settled'},'pending':{'x':{'state':'pending'}},
              'isolated':{'x':{'state':'isolated'}},'empty':{},
              'settled':{'x':{'state':'settled'}},'recovered':{'x':{'state':'recovered'}}}
    with tempfile.TemporaryDirectory(prefix='retention-json-') as directory:
        engine=create_engine('sqlite:///'+directory+'/fixture.sqlite')
        with engine.connect() as conn:conn.exec_driver_sql('PRAGMA journal_mode=WAL')
        database.Base.metadata.create_all(engine,tables=[AppRegressionRun.__table__,RunAdmission.__table__,AgentWorkflow.__table__,AssistantSubscription.__table__,AllureReportWork.__table__])
        factory=sessionmaker(bind=engine)
        def seed(values):
            with factory.begin() as db:
                db.query(AppRegressionRun).delete()
                for name,value in values.items():
                    doc={'run_id':name,'status':'pass'}
                    if value is not missing:doc['write_safety']=value
                    db.add(AppRegressionRun(run_id=name,owner_user_id='owner',status='pass',started_at='0000',payload=doc))
                for i in range(400):
                    rid=f'z-{i:04}'
                    db.add(AppRegressionRun(run_id=rid,owner_user_id='owner',status='pass',started_at='9999',payload={'write_safety':{}}))
            run_store._TRIM_CURSOR=0
        def names():
            with factory() as db:return {r.run_id for r in db.query(AppRegressionRun)}
        with patch.object(database,'engine',engine),patch.object(database,'ensure_db'):
            seed(variants);run_store._trim_runs()
            assert set(variants)-{'empty','settled','recovered'} <= names()
            assert not {'empty','settled','recovered'} & names()
            seed({'a-invalid':'{}','b-unknown':{'x':{'state':'unknown'}},'c-pending':{'x':{'state':'pending'}},'d-new':{}})
            run_store._trim_runs(keep=403)
            assert {'a-invalid','b-unknown','c-pending','d-new'}<=names()
            for label,value in variants.items():
                if label in {'empty','settled','recovered'}:continue
                seed({'a-target':{}});actual=run_store._retention_refs;calls=[0]
                def change(conn,ids):
                    result=actual(conn,ids);calls[0]+=1
                    if calls[0]==1:
                        with factory.begin() as db:
                            row=db.get(AppRegressionRun,'a-target');doc={'status':'pass'}
                            if value is not missing:doc['write_safety']=value
                            row.payload=doc
                    return result
                with patch.object(run_store,'_retention_refs',side_effect=change):run_store._trim_runs()
                assert calls[0]==2 and 'a-target' in names(),label
        engine.dispose()
    # Execute the actual nested policy function without starting app lifespan.
    source=(Path(__file__).resolve().parents[1]/'mino_nexus/app.py').read_text()
    tree=ast.parse(source)
    worker=next(n for n in ast.walk(tree) if isinstance(n,ast.AsyncFunctionDef) and n.name=='execution_policy_worker')
    module=ast.Module(body=[worker],type_ignores=[]);ast.fix_missing_locations(module)
    order=[]
    async def call(fn):
        order.append(fn.__name__)
        if fn.__name__=='trim_history':raise RuntimeError('fixture writer busy')
    class EndIteration(BaseException):pass
    async def sleep(seconds):raise EndIteration()
    namespace={'asyncio':SimpleNamespace(to_thread=call,sleep=sleep),'SLog':SimpleNamespace(w=lambda *a:order.append('logged')),'TAG':'fixture'}
    exec(compile(module,'actual-policy-worker','exec'),namespace)
    try:asyncio.run(namespace['execution_policy_worker']())
    except EndIteration:pass
    assert order==['expire_runs','reap_expired_account_leases','repair_terminal_resources','tick','tick','trim_history','logged'],order
    print('PASS: real DELETE rejects abnormal/missing JSON and unknown entries in both snapshots; exact four-row prefix preserved')
    print('PASS: actual policy coroutine executes both wake ticks before busy retention and logs the error')


if __name__=='__main__':json_safety_and_policy()
