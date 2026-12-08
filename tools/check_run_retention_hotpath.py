"""Real put/get/project and retention SQL on disposable databases; no services."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def exercise(directory, count, payload_size, workflow_count, workflow_padding):
    from sqlalchemy import create_engine, event, text
    from sqlalchemy.orm import sessionmaker
    from mino_nexus.core import database
    import mino_nexus.models
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.run_admission import RunAdmission
    from mino_nexus.models.agent_workflow import AgentWorkflow
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.casework import run_store
    from mino_nexus.loop import scout_record_tasks
    from mino_nexus.platform.identity import execution_user
    engine=create_engine(f'sqlite:///{directory}/history-{count}.sqlite',connect_args={'check_same_thread':False,'timeout':2})
    with engine.connect() as db:db.exec_driver_sql('PRAGMA journal_mode=WAL')
    tables=[AppRegressionRun.__table__,RunAdmission.__table__,AgentWorkflow.__table__,ScoutRecord.__table__]
    database.Base.metadata.create_all(engine,tables=tables)
    factory=sessionmaker(bind=engine)
    owner='fixture-owner'
    ids=[f'history-{i:05}' for i in range(count-1)]
    current={'run_id':'current','owner_user_id':owner,'status':'running','project_id':'fixture-project','cases':[], 'started_at':'2026-01-02T00:00:00Z'}
    with factory.begin() as db:
        for rid in ids:
            payload={'run_id':rid,'owner_user_id':owner,'status':'pass','finished_at':'2026-01-01T00:00:01Z','padding':'x'*payload_size}
            db.add(AppRegressionRun(run_id=rid,owner_user_id=owner,status='pass',started_at='2026-01-01T00:00:00Z',payload=payload))
            db.add(RunAdmission(id='admission-'+rid,owner_user_id=owner,request_id='request-'+rid,request_digest='fixture',run_id=rid))
        db.add(AppRegressionRun(run_id='current',owner_user_id=owner,status='running',started_at=current['started_at'],payload=current))
        for i in range(workflow_count):
            db.add(AgentWorkflow(owner_user_id=owner,workflow_id=f'workflow-{i}',state={'task_contexts':dict.fromkeys(ids,{}),'padding':'w'*workflow_padding},revision=1,updated_at='fixture'))
        db.add(ScoutRecord(session_id='fixture-session',attempt_id='fixture-session',task_id=ids[0],owner_user_id=owner,node_id='fixture-node',case_id='fixture-case',sn='fixture-sn',status='running',payload={'run_id':ids[0]},context={},summary={'status':'running'},updated_at='fixture'))
    calls=[];phase_counts={};retention=[];reader_waits=[];project_waits=[];trim_active=threading.Event()
    original=run_store._trim_runs
    def measured_trim(*args,**kwargs):
        held=run_store._LOCK._is_owned()
        t=time.perf_counter();trim_active.set()
        try:return original(*args,**kwargs)
        finally:
            retention.append({'elapsed_ms':round((time.perf_counter()-t)*1000,3),'global_lock_owned':held})
    @event.listens_for(engine,'before_cursor_execute')
    def sql_start(conn,cursor,statement,parameters,context,executemany):
        label=('workflow_json_scan' if 'json_each' in statement else 'derived_reference_scan' if 'json_extract(payload' in statement else 'history_payload_scan' if 'SELECT run_id, payload FROM app_regression_runs WHERE status NOT IN' in statement else 'retention_count' if statement=='SELECT COUNT(*) FROM app_regression_runs' else '')
        if label:phase_counts[label]=phase_counts.get(label,0)+1
    def put():
        with execution_user(owner):
            t=time.perf_counter();run_store.put(deepcopy(current));calls.append(round((time.perf_counter()-t)*1000,3))
    def read():
        with execution_user(owner):
            t=time.perf_counter();assert run_store.get('current')['run_id']=='current';reader_waits.append(round((time.perf_counter()-t)*1000,3))
    def project():
        with execution_user(owner):
            row={'owner_user_id':owner,'session_id':'fixture-session','task_id':ids[0],'summary':{},'payload':{},'context':{},'status':'running','case_id':'fixture-case','sn':'fixture-sn'}
            t=time.perf_counter();assert scout_record_tasks.project(row) is False;project_waits.append(round((time.perf_counter()-t)*1000,3))
    run_store._LIVE.clear()
    throttled = True
    if throttled:
        run_store._TRIM_NEXT_AT = 0.0
    with patch.object(database,'engine',engine),patch.object(database,'SessionLocal',factory),patch.object(database,'ensure_db'),patch.object(run_store,'_trim_runs',side_effect=measured_trim):
        # Existing current run bypasses only new-resource admission, using actual put/get/project bodies.
        put()
        for _ in range(4):
            with ThreadPoolExecutor(max_workers=3) as pool:
                trim_active.clear()
                writer=pool.submit(put)
                if not throttled:
                    assert trim_active.wait(2)
                reads=[pool.submit(read),pool.submit(project)]
                writer.result(timeout=10)
                for item in reads:item.result(timeout=10)
        assert not retention and not phase_counts, (retention, phase_counts)
        with ThreadPoolExecutor(max_workers=3) as pool:
            cleaner=pool.submit(run_store.trim_history)
            assert trim_active.wait(2)
            readers=[pool.submit(read),pool.submit(project)]
            cleaner.result(timeout=10)
            for item in readers:item.result(timeout=10)
        assert all(not item['global_lock_owned'] for item in retention)
        with engine.connect() as db:remaining=db.execute(text('SELECT count(*) FROM app_regression_runs')).scalar()
    assert remaining==count, 'Protected fixture history was deleted'
    expected_sweeps = 1 if throttled else 5
    assert len(retention)==expected_sweeps
    if count<=400:assert not phase_counts.get('workflow_json_scan')
    else:assert phase_counts.get('workflow_json_scan')==expected_sweeps, (count,phase_counts,retention)
    engine.dispose();run_store._LIVE.clear()
    return {'rows':count,'payload_bytes_each':payload_size,'workflow_count':workflow_count,'workflow_padding_each':workflow_padding,'puts_ms':calls,'retention':retention,'get_wait_ms':reader_waits,'project_wait_ms':project_waits,'sql_counts':phase_counts,'protected_history_remaining':remaining}


def main():
    with tempfile.TemporaryDirectory(prefix='nexus-retention-hotpath-') as root:
        os.environ['MINO_NEXUS_DATA_DIR']=root;os.environ['MINO_NEXUS_DEV_DATA_DIR']=root
        results=[exercise(root,*args) for args in [(399,1024,1,1024),(400,1024,1,1024),(401,1024,1,1024),(1201,16384,6,4*1024*1024)]]
    print(json.dumps({'scope':'offline real retention SQL and real put/get/project; local timings not production root-cause proof','results':results},indent=2))


if __name__=='__main__':main()
