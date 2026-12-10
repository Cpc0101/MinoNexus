"""Optional bounded DBAPI writer intervals; no SQL, parameters or identity retained."""
from collections import deque
import itertools
import json
import logging
import os
import re
import sqlite3
import sys
from uuid import uuid4
import threading
import time

SETTING = 'MINO_SQLITE_WRITER_TRACE_UNTIL_EPOCH'
MODULES = frozenset({'core/database.py', 'casework/run_store.py',
    'resources/node_store.py', 'resources/node_registry.py',
    'resources/pool_account_store.py', 'resources/accounts/lease.py',
    'resources/resource_claim_tx.py', 'casework/execution_resources.py',
    'resources/scout_record_store.py', 'loop/scout_record_tasks.py'})
ERRORS = frozenset({'Error','DatabaseError','OperationalError','IntegrityError',
    'ProgrammingError','InterfaceError','DataError','NotSupportedError','InternalError'})
LOGGER = logging.getLogger(__name__)


def coordinates():
    result = []
    frame = sys._getframe(1)
    for _ in range(32):
        if frame is None:break
        path = frame.f_code.co_filename.replace('\\', '/')
        suffix = path.rsplit('/mino_nexus/', 1)[-1]
        if suffix in MODULES and re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,79}', frame.f_code.co_name):
            result.append(f'{suffix}:{frame.f_lineno}:{frame.f_code.co_name}')
            if len(result) == 3:break
        frame = frame.f_back
    return result


def operation(sql):
    # Comments, CTEs and complex statements remain unknown, not guessed writes.
    if not isinstance(sql, str):return 'unknown'
    match = re.match(r'^\s*([A-Za-z]+)(?:\s+([A-Za-z]+))?', sql[:128])
    if not match:return 'unknown'
    first, second = (part.upper() if part else '' for part in match.groups())
    if first == 'BEGIN':return 'begin_write' if second in {'IMMEDIATE','EXCLUSIVE'} else 'begin_deferred'
    if first in {'INSERT','UPDATE','DELETE','REPLACE'}:return 'dml'
    if first in {'COMMIT','END'}:return 'commit_sql'
    if first == 'ROLLBACK':return 'rollback_to' if second == 'TO' else 'rollback_sql'
    if first in {'SAVEPOINT','RELEASE'}:return first.lower()
    if first in {'SELECT','EXPLAIN'}:return 'read_only'
    if first == 'PRAGMA':return 'unknown'
    return 'unknown'


class Observation:
    def __init__(self, seconds, *, cap=512, active_cap=128, sink=None, clock=time.monotonic):
        self.clock = clock
        self.pid = os.getpid()
        self.epoch = uuid4().hex
        self.deadline = clock() + seconds
        self.cap = cap
        self.active_cap = active_cap
        self.queue = deque()
        self.active = {}
        self.lock = threading.Lock()
        self.sequence = itertools.count(1)
        self.dropped = 0
        self.sink_failures = 0
        self.sink = sink or (lambda row: LOGGER.warning('sqlite_writer_observation %s', json.dumps(row, separators=(',', ':'))))
        self.wake = threading.Event()
        self.closed = False
        self.worker = None

    def enabled(self):return self.pid == os.getpid() and not self.closed and self.clock() < self.deadline

    def emit(self, event, connection, generation, *, writer=None, duration_ms=None, error=None, acquisition=None):
        if not self.enabled():return
        if not self.lock.acquire(blocking=False):
            self.dropped += 1
            return
        try:
            if len(self.queue) >= self.cap:
                self.dropped += 1
                return
            row = {'schema':1, 'epoch':self.epoch, 'event':event, 'connection':connection, 'generation':generation,
                   'at_monotonic':round(self.clock(),6), 'locations':coordinates(),
                   'coverage':'process_local_only_external_and_pre_enable_writers_unknown'}
            if writer is not None:
                row['writer']=writer
                row['interval_scope']='post_successful_statement_confirmation_not_exact_sqlite_acquisition'
            if duration_ms is not None:row['duration_ms']=round(duration_ms,3)
            if error is not None:row['error_class']=error if error in ERRORS else 'unrecognized_error'
            if acquisition is not None:row['acquisition']=acquisition
            self.queue.append(row)
        finally:self.lock.release()
        self.wake.set()

    def writer_start(self, token, generation):
        if not self.enabled():return None
        if not self.lock.acquire(blocking=False):
            self.dropped += 1
            return None
        try:
            if len(self.active) >= self.active_cap:
                self.dropped += 1
                return None
            writer = next(self.sequence)
            self.active[token] = (writer, generation)
            return writer
        finally:self.lock.release()

    def writer_end(self, token):
        if self.pid != os.getpid():return
        if not self.lock.acquire(blocking=False):
            self.dropped += 1
            return
        try:self.active.pop(token,None)
        finally:self.lock.release()

    def drain(self):
        if not self.lock.acquire(blocking=False):return
        try:
            rows=list(self.queue);self.queue.clear()
        finally:self.lock.release()
        for row in rows:
            try:self.sink(row)
            except Exception:self.sink_failures += 1

    def start(self):
        def run():
            while self.enabled():
                self.wake.wait(.1);self.wake.clear();self.drain()
            self.drain()
            # Loss and active writers at expiry are explicit incomplete coverage.
            try:self.sink({'schema':1,'epoch':self.epoch,'event':'observation_closed','dropped':self.dropped,
                'sink_failures':self.sink_failures,'active_unfinished':len(self.active),
                'coverage':'incomplete_process_local_window'})
            except Exception:self.sink_failures += 1
            self.closed=True
        self.worker=threading.Thread(target=run,name='sqlite-writer-observation',daemon=True)
        self.worker.start()


def connection_factory(observer):
    class ObservedConnection(sqlite3.Connection):
        def __init__(self,*args,**kwargs):
            super().__init__(*args,**kwargs)
            self._observation_valid=False
            self._observation_token=0
            self._observation_generation=0
            self._observation_writer=None
            self._observation_started=None
            try:
                self._observation_token=next(observer.sequence)
                self._observation_valid=True
                self._observe('connection_open')
            except Exception:pass

        def _invalidate(self):
            # Discard identity before any optional sampling or event delivery.
            self._observation_valid=False
            self._observation_writer=None
            self._observation_started=None
            self._observation_generation += 1
            try:observer.writer_end(self._observation_token)
            except Exception:pass
            try:observer.dropped += 1
            except Exception:pass
            try:observer.emit('connection_observation_disabled_unknown',self._observation_token,self._observation_generation)
            except Exception:pass

        def _observe(self,event,**fields):
            try:observer.emit(event,self._observation_token,self._observation_generation,**fields)
            except Exception:self._invalidate()

        def _transaction(self):
            try:
                value=self.in_transaction
                if type(value) is not bool:raise ValueError('invalid_transaction_sample')
                return value
            except Exception:
                self._invalidate()
                return None

        def _finish(self,event):
            try:
                writer=self._observation_writer
                if writer is not None:
                    self._observe(event,writer=writer,duration_ms=(observer.clock()-self._observation_started)*1000)
            except Exception:self._invalidate()
            finally:
                try:observer.writer_end(self._observation_token)
                except Exception:pass
                self._observation_writer=None;self._observation_started=None

        def _enabled(self):
            try:return self._observation_valid and observer.enabled()
            except Exception:
                self._invalidate()
                return False

        def _mode(self):
            # Legacy fallback is a property of the native API, never of a
            # failed instance lookup (getattr defaults swallow AttributeError).
            if 'autocommit' not in vars(sqlite3.Connection):return 'legacy'
            try:
                value=self.autocommit
                if value is True:return 'automatic'
                if value is False:return 'transactional'
                if type(value) is int and value == sqlite3.LEGACY_TRANSACTION_CONTROL:return 'legacy'
            except Exception:pass
            self._invalidate()
            return None

        def _operation(self,sql):
            try:
                value=operation(sql)
                return value if isinstance(value,str) and value in {'unknown','begin_write','begin_deferred','dml','commit_sql','rollback_to','rollback_sql','savepoint','release','read_only'} else 'unknown'
            except Exception:
                self._observe('classification_failed_unknown')
                return 'unknown'

        def _boundary(self,event):
            self._finish(event)
            self._observation_generation += 1

        def _call(self, fn, kind):
            if not self._enabled():return fn()
            before=self._transaction()
            if before is None:
                self._invalidate()
                return fn()
            if kind in {'batch','script','unknown'}:
                # One DBAPI call may commit, open, or partially execute several
                # transactions. End attribution, never infer a batch's writer.
                self._boundary('opaque_statement_boundary_unknown')
            try:
                started=observer.clock()
                if kind in {'begin_write','dml','batch'}:self._observe('write_request')
            except Exception:
                self._invalidate()
                return fn()
            try:result=fn()
            except BaseException as exc:
                try:
                    self._observe('statement_error',error=type(exc).__name__,duration_ms=(observer.clock()-started)*1000)
                    after=self._transaction()
                    if after is False:self._boundary('error_transaction_ended_release_time_unknown')
                    elif after is None:self._boundary('error_transaction_state_unknown')
                    elif kind in {'batch','script','unknown'}:self._observe('statement_write_ownership_unknown')
                except Exception:self._invalidate()
                raise
            if not self._observation_valid:return result
            try:
                after=self._transaction()
                if before is False and after is True:self._observation_generation += 1
                if kind in {'begin_write','dml'} and after is True and self._observation_writer is None:
                    try:writer=observer.writer_start(self._observation_token,self._observation_generation)
                    except Exception:
                        self._invalidate()
                        writer=None
                    if writer is not None:
                        self._observation_writer=writer;self._observation_started=observer.clock()
                        self._observe('writer_acquired',writer=writer,acquisition='explicit_begin' if kind=='begin_write' else 'successful_dml_in_transaction')
                    else:self._observe('writer_tracking_unknown')
                if kind=='dml' and before is False and after is False:
                    self._observe('autocommit_write_interval_unknown',duration_ms=(observer.clock()-started)*1000)
                if after is False:
                    end={'commit_sql':'commit_sql_complete','rollback_sql':'rollback_sql_complete','release':'outer_release_complete'}.get(kind,'transaction_end_unknown')
                    self._boundary(end)
                if after is None:self._invalidate()
                if kind in {'unknown','script','batch'} or after is None:
                    self._observe('statement_write_ownership_unknown')
            except Exception:self._invalidate()
            return result

        def __exit__(self,*args):
            try:result=super().__exit__(*args)
            except BaseException as exc:
                self._observe('context_exit_error',error=type(exc).__name__)
                self._boundary('context_failure_boundary_unknown')
                raise
            if not self._observation_valid:return result
            mode=self._mode()
            if mode is None:return result
            if mode == 'automatic':self._observe('context_autocommit_mode_noop_unknown')
            else:self._boundary('context_rollback_complete' if args[0] is not None else 'context_commit_complete')
            return result

        def __setattr__(self,name,value):
            observed=name in {'isolation_level','autocommit'} and hasattr(self,'_observation_token')
            try:super().__setattr__(name,value)
            except BaseException:
                if observed:self._boundary('connection_mode_assignment_failed_unknown')
                raise
            if observed:self._boundary('connection_mode_boundary_unknown')

        def cursor(self,*args,**kwargs):
            if 'factory' not in kwargs and not args:kwargs['factory']=ObservedCursor
            return super().cursor(*args,**kwargs)

        def execute(self,sql,parameters=()):return self.cursor().execute(sql,parameters)
        def executemany(self,sql,parameters):return self.cursor().executemany(sql,parameters)
        def executescript(self,sql):return self.cursor().executescript(sql)

        def _end_method(self,fn,label):
            if not self._enabled():return fn()
            self._observe(label+'_enter',writer=self._observation_writer)
            try:result=fn()
            except BaseException as exc:
                self._observe(label+'_error',error=type(exc).__name__)
                state=self._transaction()
                if state is False:self._boundary(label+'_error_transaction_ended_unknown')
                elif state is None:self._boundary(label+'_error_state_unknown')
                # A direct deferred-FK commit failure leaves the old transaction
                # live; do not discard confirmed ownership in that case.
                raise
            if not self._observation_valid:return result
            mode=self._mode()
            if mode is None:return result
            if mode == 'automatic':
                self._observe(label+'_autocommit_mode_noop_unknown')
            else:self._boundary(label+'_complete')
            return result

        def commit(self):return self._end_method(super().commit,'commit')
        def rollback(self):return self._end_method(super().rollback,'rollback')

        def close(self):
            if not self._enabled():return super().close()
            self._observe('close_enter',writer=self._observation_writer)
            try:result=super().close()
            except BaseException as exc:
                self._observe('close_error',error=type(exc).__name__)
                raise
            # Live RETURNING cursors can retain the SQLite write lock after
            # Connection.close returns. This is not a release timestamp.
            self._boundary('close_returned_release_unknown')
            self._observe('connection_closed')
            return result

    class ObservedCursor(sqlite3.Cursor):
        def execute(self,sql,parameters=()):return self.connection._call(lambda:super(ObservedCursor,self).execute(sql,parameters),self.connection._operation(sql))
        def executemany(self,sql,parameters):return self.connection._call(lambda:super(ObservedCursor,self).executemany(sql,parameters),'batch')
        def executescript(self,sql):return self.connection._call(lambda:super(ObservedCursor,self).executescript(sql),'script')
    return ObservedConnection


def configured_factory():
    observer=None
    try:
        value=os.environ.get(SETTING,'')
        if not re.fullmatch(r'[0-9]{1,12}',value):return None
        remaining=int(value)-time.time()
        if not 0 < remaining <= 300:return None
        observer=Observation(remaining)
        try:observer.start()
        except Exception:
            observer.closed=True
            return None
        return connection_factory(observer)
    except Exception:
        if observer is not None:
            observer.closed=True
            observer.wake.set()
        return None
