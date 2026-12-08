"""Disposable DBAPI writer observations; no real service, account or credentials."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from mino_nexus.core import sqlite_writer_observation as W


def main():
    with patch.dict(os.environ,{},clear=True):assert W.configured_factory() is None
    for bad in ['0','301','true','secret','-1']:
        with patch.dict(os.environ,{W.SETTING:bad}):assert W.configured_factory() is None
    with patch.object(W.time,'time',return_value=1000),patch.object(W.Observation,'start'):
        with patch.dict(os.environ,{W.SETTING:'1120'}):assert W.configured_factory() is not None
        with patch.dict(os.environ,{W.SETTING:'1301'}):assert W.configured_factory() is None
    with patch.object(W.time,'time',return_value=1121),patch.dict(os.environ,{W.SETTING:'1120'}):
        assert W.configured_factory() is None  # Restart cannot re-arm an expired absolute window.
    production_bounds=W.Observation(300,sink=lambda row:None)
    for i in range(1000):production_bounds.emit('bounded',i,0)
    for i in range(256):production_bounds.writer_start(i,0)
    assert len(production_bounds.queue)==512 and len(production_bounds.active)==128 and production_bounds.dropped>0
    with tempfile.TemporaryDirectory(prefix='writer-observation-') as root:
        rows=[];o=W.Observation(300,cap=512,active_cap=16,sink=rows.append);factory=W.connection_factory(o)
        path=str(Path(root)/'fixture.sqlite')
        c=sqlite3.connect(path,factory=factory,check_same_thread=False,timeout=2)
        c.execute('CREATE TABLE markers(value TEXT)');c.commit()
        c.execute('BEGIN IMMEDIATE');c.execute('INSERT INTO markers VALUES (?)',('PRIVATE_SECRET_SQL_PARAMETER',));c.commit()
        c.execute('INSERT INTO markers VALUES (?)',('PRIVATE_SECRET_SQL_PARAMETER',));c.rollback()
        with c:c.execute('INSERT INTO markers VALUES (?)',('PRIVATE_SECRET_SQL_PARAMETER',))
        try:
            with c:
                c.execute('INSERT INTO markers VALUES (?)',('PRIVATE_SECRET_SQL_PARAMETER',));raise ValueError('PRIVATE_ERROR')
        except ValueError:pass
        c.execute('SAVEPOINT outer');c.execute('INSERT INTO markers VALUES (NULL)');c.execute('SAVEPOINT inner')
        c.execute('ROLLBACK TO inner');assert c._observation_writer is not None
        c.execute('RELEASE inner');assert c._observation_writer is not None
        c.execute('RELEASE outer');assert c._observation_writer is None
        c.executemany('INSERT INTO markers VALUES (?)',[(None,),(None,)]);c.commit()
        c.execute('INSERT INTO markers VALUES (NULL)');c.isolation_level=None;assert c._observation_writer is None
        c.execute('INSERT INTO markers VALUES (NULL)')
        c.executescript('BEGIN; INSERT INTO markers VALUES (NULL); COMMIT;')
        c.execute('CREATE INDEX idx ON markers(value)')
        c.execute('WITH x AS (SELECT 1) INSERT INTO markers SELECT NULL FROM x')
        c.execute('BEGIN IMMEDIATE');c.close()
        o.drain();events={r['event'] for r in rows}
        assert {'writer_acquired','commit_complete','rollback_complete','context_commit_complete','context_rollback_complete','outer_release_complete','connection_mode_boundary_unknown','autocommit_write_interval_unknown','statement_write_ownership_unknown','close_returned_release_unknown'} <= events
        assert 'PRIVATE' not in json.dumps(rows) and 'markers' not in json.dumps(rows)
        # Deferred FK violation is a real failed commit. The writer remains live.
        c=sqlite3.connect(path,factory=factory);c.execute('PRAGMA foreign_keys=ON')
        c.execute('CREATE TABLE parent(id INTEGER PRIMARY KEY)');c.execute('CREATE TABLE child(id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)');c.commit()
        c.execute('INSERT INTO child VALUES (999)')
        try:c.commit()
        except sqlite3.IntegrityError:pass
        else:raise AssertionError('commit should fail')
        assert c.in_transaction and c._observation_writer is not None;c.rollback();c.close()
        try:c.rollback()
        except sqlite3.ProgrammingError:pass
        else:raise AssertionError('closed rollback must retain DBAPI error')
        o.drain();assert {'commit_error','rollback_error'} <= {r['event'] for r in rows}
        c=sqlite3.connect(path,factory=factory);c.execute('BEGIN IMMEDIATE')
        def wrong_thread():
            for method in [c.commit,c.rollback,c.close]:
                try:method()
                except sqlite3.ProgrammingError:pass
                else:raise AssertionError('thread ownership error lost')
        with ThreadPoolExecutor(max_workers=1) as pool:pool.submit(wrong_thread).result(timeout=2)
        assert c.in_transaction and c._observation_writer is not None
        c.rollback();c.close();o.drain()
        assert 'close_error' in {r['event'] for r in rows}
        # Real held writer versus real BEGIN waiter: only A is acquired until release.
        acquired=threading.Event();requested=threading.Event();release=threading.Event()
        def writer():
            db=sqlite3.connect(path,factory=factory);db.execute('BEGIN IMMEDIATE');acquired.set();assert release.wait(3);db.commit();db.close()
        def waiter():
            db=sqlite3.connect(path,factory=factory);requested.set();db.execute('BEGIN IMMEDIATE');db.rollback();db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            a=pool.submit(writer);assert acquired.wait(2);b=pool.submit(waiter);assert requested.wait(2)
            release.set();a.result(timeout=3);b.result(timeout=3)
        o.drain();assert not o.active
        # Pool reuse has one physical anonymous ID, increasing transaction generations.
        from sqlalchemy import create_engine
        from sqlalchemy.pool import QueuePool
        engine=create_engine('sqlite:///'+path,connect_args={'factory':factory},poolclass=QueuePool,pool_size=1,max_overflow=0)
        for _ in range(2):
            with engine.begin() as db:db.exec_driver_sql('INSERT INTO markers VALUES (NULL)')
        engine.dispose();o.drain()
        ids={r['connection'] for r in rows if r['event']=='connection_open'}
        assert len(ids)>=5
        assert any(r['generation']>=2 for r in rows)
        # Observer/sink/queue failure must never change SQL semantics.
        broken=W.Observation(300,cap=2,active_cap=1,sink=lambda r:(_ for _ in ()).throw(RuntimeError('PRIVATE')))
        db=sqlite3.connect(':memory:',factory=W.connection_factory(broken));db.execute('CREATE TABLE x(id)')
        with patch.object(broken,'writer_start',side_effect=RuntimeError('PRIVATE')):
            db.execute('INSERT INTO x VALUES (1)');db.commit()
        assert db.execute('SELECT count(*) FROM x').fetchone()[0]==1;db.close();broken.drain()
        assert len(broken.queue)<=2 and len(broken.active)<=1 and broken.dropped>0 and broken.sink_failures>0
        clock=[0.0];expired=W.Observation(1,clock=lambda:clock[0]);clock[0]=2;expired.emit('ignored',1,1);assert not expired.queue
        timer=[0.0];background=W.Observation(1,clock=lambda:timer[0],sink=lambda r:(_ for _ in ()).throw(RuntimeError('PRIVATE')))
        background.start();background.emit('safe',1,1);timer[0]=2;background.wake.set();background.worker.join(timeout=2)
        assert not background.worker.is_alive() and background.closed and background.sink_failures>0
        # Coordinate whitelist excludes arbitrary code filenames/locals/parameters.
        assert W.operation('/* PRIVATE */ INSERT INTO secret VALUES (1)')=='unknown'
        assert W.operation('WITH sensitive AS (SELECT 1) UPDATE private SET x=1')=='unknown'
        assert all(len(r.get('locations',[]))<=3 for r in rows)
        print(json.dumps({'events':len(rows),'connections':len(ids),'queue_cap':broken.cap,'drops':broken.dropped,'sink_failures':broken.sink_failures,'checks':'explicit/implicit/savepoint/autocommit/executemany/DDL/CTE/context-manager/commit-failure/rollback-error/close/pool/writer-waiter/privacy/default-off/expiry'},sort_keys=True))
        def bench(f=None):
            start=time.perf_counter();db=sqlite3.connect(':memory:',**({'factory':f} if f else {}));db.execute('CREATE TABLE x(id)')
            for _ in range(500):db.execute('INSERT INTO x VALUES (1)');db.commit()
            db.close();return round((time.perf_counter()-start)*1000,3)
        benchmark_observer=W.Observation(300,cap=4096,sink=lambda row:None)
        costs={'baseline_ms':bench(),'enabled_ms':bench(W.connection_factory(benchmark_observer)),
               'scope':'500 local in-memory insert+commit, test-only queue4096 to avoid dropped events; not production guarantee',
               'queued':len(benchmark_observer.queue),'dropped':benchmark_observer.dropped}
        assert benchmark_observer.dropped==0
        print(json.dumps(costs))
    print('PASS bounded default-off DBAPI writer observation fixtures')


if __name__=='__main__':main()


def review_counterexamples():
    import gc
    rows=[];observer=W.Observation(300,cap=4096,sink=rows.append);factory=W.connection_factory(observer)
    with tempfile.TemporaryDirectory(prefix='writer-counterexamples-') as directory:
        path=str(Path(directory)/'wal.sqlite')
        native=sqlite3.connect(path);native.execute('PRAGMA journal_mode=WAL');native.execute('CREATE TABLE u(id INTEGER UNIQUE)');native.commit();native.close()
        def busy():
            probe=sqlite3.connect(path,timeout=0,isolation_level=None)
            try:
                probe.execute('BEGIN IMMEDIATE');probe.rollback();return False
            except sqlite3.OperationalError as exc:
                assert 'locked' in str(exc).lower();return True
            finally:probe.close()
        db=sqlite3.connect(path,factory=factory)
        db.executemany('INSERT INTO u VALUES (?)',[])
        assert db.in_transaction and db._observation_writer is None and not busy();db.rollback()
        side_effects=[]
        def values():
            for v in [1,1]:side_effects.append(v);yield (v,)
        iter_calls=[]
        class OneShotValues:
            def __iter__(self):iter_calls.append(1);return values()
        try:db.executemany('INSERT INTO u VALUES (?)',OneShotValues())
        except sqlite3.IntegrityError:pass
        else:raise AssertionError('partial batch should fail')
        assert iter_calls==[1]
        assert side_effects==[1,1] and db.execute('SELECT count(*) FROM u').fetchone()[0]==1
        assert busy() and db._observation_writer is None;db.rollback();assert not busy()
        db.execute('INSERT INTO u VALUES (2)');old=db._observation_writer;generation=db._observation_generation
        try:db.execute('INSERT OR ROLLBACK INTO u VALUES (2)')
        except sqlite3.IntegrityError:pass
        else:raise AssertionError('OR ROLLBACK should fail')
        assert not db.in_transaction and db._observation_writer is None and not busy()
        db.execute('BEGIN DEFERRED');assert db._observation_generation>generation and db._observation_writer is None;db.rollback()
        db.execute('PRAGMA foreign_keys=ON');db.execute('CREATE TABLE p(id PRIMARY KEY)');db.execute('CREATE TABLE f(id REFERENCES p(id) DEFERRABLE INITIALLY DEFERRED)');db.commit()
        try:
            with db:db.execute('INSERT INTO f VALUES (123)')
        except sqlite3.IntegrityError:pass
        else:raise AssertionError('context FK should fail')
        assert db._observation_writer is None and not db.in_transaction and not busy()
        db.execute('INSERT INTO f VALUES (456)');old=db._observation_writer
        try:db.commit()
        except sqlite3.IntegrityError:pass
        else:raise AssertionError('direct FK should fail')
        assert db._observation_writer==old and db.in_transaction and busy();db.rollback();assert not busy()
        db.execute('INSERT INTO u VALUES (3)');old_generation=db._observation_generation
        db.executescript('BEGIN DEFERRED;')
        assert db.in_transaction and db._observation_writer is None and db._observation_generation>old_generation and not busy();db.rollback();db.close()
        if hasattr(sqlite3,'LEGACY_TRANSACTION_CONTROL'):
            db=sqlite3.connect(path,factory=factory,autocommit=False)
            db.execute('INSERT INTO u VALUES (4)');old=db._observation_writer;generation=db._observation_generation;assert busy()
            db.commit();assert db.in_transaction and db._observation_writer is None and not busy() and db._observation_generation>generation
            db.execute('INSERT INTO u VALUES (5)');assert db._observation_writer!=old and busy()
            db.rollback();assert db.in_transaction and db._observation_writer is None and not busy();db.close()
            db=sqlite3.connect(path,factory=factory,autocommit=True);db.execute('BEGIN IMMEDIATE');old=db._observation_writer
            db.commit();db.rollback()
            with db:pass
            assert db._observation_writer==old and busy();db.execute('ROLLBACK');db.close()
        db=sqlite3.connect(path,factory=factory)
        cursor=db.execute('INSERT INTO u VALUES (6),(7) RETURNING id');assert busy()
        db.close();observer.drain()
        assert busy() and db._observation_writer is None
        assert any(row['event']=='close_returned_release_unknown' for row in rows)
        del cursor;gc.collect();assert not busy()
        # Classification and each sampling failure must call the DBAPI once.
        db=sqlite3.connect(path,factory=factory)
        for target in ['operation','coordinates']:
            with patch.object(W,target,side_effect=RuntimeError('PRIVATE_OBSERVER_ERROR')):
                assert db.execute('SELECT 1').fetchone()[0]==1
                db.execute('INSERT INTO u VALUES (?)',(100+len(db.execute('SELECT * FROM u').fetchall()),));db.commit()
        for method in ['clock','writer_start']:
            before=db.execute('SELECT count(*) FROM u').fetchone()[0]
            with patch.object(observer,method,side_effect=RuntimeError('PRIVATE_SAMPLING_ERROR')):
                db.execute('INSERT INTO u VALUES (?)',(1000+before,));db.commit()
            assert db.execute('SELECT count(*) FROM u').fetchone()[0]==before+1
        with patch.object(W,'operation',side_effect=RuntimeError('PRIVATE')):
            before=db.execute('SELECT count(*) FROM u').fetchone()[0]
            db.execute('INSERT INTO u VALUES (9999)');db.commit()
            assert db.execute('SELECT count(*) FROM u').fetchone()[0]==before+1
            try:db.execute('INSERT INTO u VALUES (9999)')
            except sqlite3.IntegrityError:pass
            else:raise AssertionError('native integrity error was changed')
        db.rollback();db.close();observer.drain()
        class SamplingFault(factory):
            fail_sampling=False
            def __getattribute__(self,name):
                if name=='in_transaction' and self.fail_sampling:raise RuntimeError('PRIVATE_SAMPLE')
                return super().__getattribute__(name)
        db=sqlite3.connect(path,factory=SamplingFault);db.fail_sampling=True
        before=db.execute('SELECT count(*) FROM u').fetchone()[0]
        db.execute('INSERT INTO u VALUES (20001)');db.commit()
        assert db.execute('SELECT count(*) FROM u').fetchone()[0]==before+1
        with patch.object(W,'operation',return_value=[]):
            db.execute('INSERT INTO u VALUES (20002)');db.commit()
        assert db.execute('SELECT count(*) FROM u').fetchone()[0]==before+2
        db.close();observer.drain()
        assert 'PRIVATE' not in json.dumps(rows)
        with patch.dict(os.environ,{W.SETTING:str(int(time.time())+120),'MINO_NEXUS_DATA_DIR':directory,'MINO_NEXUS_DEV_DATA_DIR':directory}),patch.object(W.threading.Thread,'start',side_effect=RuntimeError('PRIVATE_THREAD_ERROR')):
            assert W.configured_factory() is None
            from mino_nexus.core import database
            engine=database._build_engine()
            with engine.connect() as connection:
                assert type(connection.connection.driver_connection) is sqlite3.Connection
                assert connection.exec_driver_sql('SELECT 1').scalar()==1
            engine.dispose()
        assert not observer.active
    print('PASS review four groups: real WAL lock oracle, batch iteration, cross-generation ownership, RETURNING close, exactly-once faults/startup fallback')


if __name__=='__main__':review_counterexamples()


def transient_failures_after_writer():
    with tempfile.TemporaryDirectory(prefix='writer-transient-') as directory:
        path=str(Path(directory)/'wal.sqlite')
        raw=sqlite3.connect(path);raw.execute('PRAGMA journal_mode=WAL');raw.execute('CREATE TABLE u(id UNIQUE)');raw.commit();raw.close()
        def busy():
            probe=sqlite3.connect(path,timeout=0,isolation_level=None)
            try:probe.execute('BEGIN IMMEDIATE');probe.rollback();return False
            except sqlite3.OperationalError:return True
            finally:probe.close()
        outcomes=[]
        for index,scenario in enumerate(['commit_clock','error_clock','before_state','after_state','context_mode','commit_emit']):
            rows=[];observer=W.Observation(300,cap=4096,sink=rows.append);base=W.connection_factory(observer)
            class OneFaultConnection(base):
                fail_state=False;fail_mode=False
                def __getattribute__(self,name):
                    if name=='in_transaction' and self.fail_state:
                        self.fail_state=False;raise RuntimeError('PRIVATE_STATE')
                    if name=='autocommit' and self.fail_mode:
                        self.fail_mode=False;raise RuntimeError('PRIVATE_MODE')
                    return super().__getattribute__(name)
            db=sqlite3.connect(path,factory=OneFaultConnection,**({'autocommit':True} if scenario=='context_mode' else {}))
            if scenario=='context_mode':db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO u VALUES (?)',(index,));old=db._observation_writer;generation=db._observation_generation
            assert old is not None and busy()
            trace=[]
            def tracing(sql):
                trace.append(sql)
                if scenario=='after_state' and sql=='ROLLBACK':db.fail_state=True
            db.set_trace_callback(tracing)
            original_clock=observer.clock;triggered=[]
            def clock():
                should=(scenario=='commit_clock' or scenario=='error_clock' and any('OR ROLLBACK' in sql for sql in trace))
                if should and not triggered:triggered.append(1);raise RuntimeError('PRIVATE_CLOCK')
                return original_clock()
            if scenario in {'commit_clock','error_clock'}:
                with patch.object(observer,'clock',side_effect=clock):
                    if scenario=='commit_clock':db.commit()
                    else:
                        try:db.execute('INSERT OR ROLLBACK INTO u VALUES (?)',(index,))
                        except sqlite3.IntegrityError:pass
                        else:raise AssertionError('native conflict lost')
            elif scenario in {'before_state','after_state'}:
                if scenario=='before_state':db.fail_state=True
                db.execute('ROLLBACK')
            elif scenario=='context_mode':
                db.fail_mode=True
                with db:pass
            else:
                original_emit=observer.emit;failed=[]
                def emit(*args,**kwargs):
                    if args[0]=='commit_enter' and not failed:failed.append(1);raise RuntimeError('PRIVATE_EMIT')
                    return original_emit(*args,**kwargs)
                with patch.object(observer,'emit',side_effect=emit):db.commit()
            assert not db._observation_valid and db._observation_writer is None and db._observation_generation>generation
            assert busy()==(scenario=='context_mode')
            if scenario=='commit_clock' or scenario=='commit_emit':assert trace.count('COMMIT')==1
            elif scenario in {'before_state','after_state'}:assert trace.count('ROLLBACK')==1
            elif scenario=='error_clock':assert sum('INSERT OR ROLLBACK' in sql for sql in trace)==1
            else:assert not any(sql in {'COMMIT','ROLLBACK'} for sql in trace)
            observer.drain()
            if scenario=='context_mode':
                assert not any(row['event']=='context_commit_complete' for row in rows)
                db.execute('ROLLBACK')
            # Restore every sampler and begin a new real transaction. This
            # connection must remain unobserved rather than reusing old identity.
            db.execute('INSERT INTO u VALUES (?)',(100+index,))
            assert db._observation_writer is None and not db._observation_valid
            db.commit();db.close();observer.drain()
            assert not observer.active and observer.dropped>0
            assert 'PRIVATE' not in json.dumps(rows)
            outcomes.append(scenario)
        print('PASS writer-first single transient faults with native WAL oracle and exact SQL counts: '+','.join(outcomes))


if __name__=='__main__':transient_failures_after_writer()


def strict_mode_counterexamples():
    with tempfile.TemporaryDirectory(prefix='writer-strict-mode-') as directory:
        path=str(Path(directory)/'wal.sqlite')
        raw=sqlite3.connect(path);raw.execute('PRAGMA journal_mode=WAL');raw.execute('CREATE TABLE u(id)');raw.commit();raw.close()
        def busy():
            probe=sqlite3.connect(path,timeout=0,isolation_level=None)
            try:probe.execute('BEGIN IMMEDIATE');probe.rollback();return False
            except sqlite3.OperationalError:return True
            finally:probe.close()
        completed=[]
        for value in ['attribute_error',None,0,1,'legacy',2]:
            for entrance in ['context','commit','rollback']:
                rows=[];observer=W.Observation(300,cap=4096,sink=rows.append);base=W.connection_factory(observer)
                class Fault(base):
                    armed=False
                    def __getattribute__(self,name):
                        if name=='autocommit' and self.armed:
                            self.armed=False
                            if value=='attribute_error':raise AttributeError('PRIVATE_MODE')
                            return value
                        return super().__getattribute__(name)
                db=sqlite3.connect(path,factory=Fault,autocommit=True)
                db.execute('BEGIN IMMEDIATE');db.execute('INSERT INTO u VALUES (1)')
                old=db._observation_writer;generation=db._observation_generation
                assert old is not None and busy()
                trace=[];db.set_trace_callback(trace.append);db.armed=True
                if entrance=='context':
                    with db:pass
                else:getattr(db,entrance)()
                assert trace==[] and busy()
                assert not db._observation_valid and db._observation_writer is None and db._observation_generation>generation
                observer.drain()
                assert not any(row['event'] in {'context_commit_complete','commit_complete','rollback_complete'} for row in rows)
                db.execute('ROLLBACK');assert trace.count('ROLLBACK')==1 and not busy()
                db.execute('BEGIN IMMEDIATE');assert db._observation_writer is None and not db._observation_valid
                db.execute('ROLLBACK');db.close();observer.drain();assert not observer.active
                completed.append((repr(value),entrance))
        print('PASS strict native-descriptor mode reads: '+str(len(completed))+' writer-first AttributeError/None/int/string invalid no-op cases; native WAL busy and exact SQL traces')


if __name__=='__main__':strict_mode_counterexamples()
