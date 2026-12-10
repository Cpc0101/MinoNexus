"""Durable coordinator boundary: absence of a receipt is never a no-send proof."""
from contextlib import ExitStack
from copy import deepcopy
from uuid import uuid4

from sqlalchemy import text

from mino_nexus.core.database import override_sqlite_busy_timeout, session_scope
from mino_nexus.models.run import AppRegressionRun
from mino_nexus.platform.identity import require_user_id

KEY = 'worker_checkpoint'


def initial(doc):
    doc.pop(KEY, None)
    if (doc.get('execution_kind', 'case') == 'case' and doc.get('owner_user_id')
            and doc.get('cases') and any(case.get('script_path') for case in doc['cases'])
            and all(case.get('status') in {None, 'pending'}
                    and not case.get('attempt_id') and not case.get('started_at')
                    for case in doc['cases'])
            and not any(entry.get('mode') == 'bundle' for entry in (doc.get('resource_queue') or {}).values())):
        # Created in the original request/admission transaction, before any job.
        doc[KEY] = dict(contract=1, generation=0, phase='unstarted', token='', units=[])


def current(doc):
    value = (doc or {}).get(KEY) or {}
    return value if value.get('contract') == 1 else None


def transition(run_id, expected, *, dispatch=False, units=None, nonblocking=False):
    from mino_nexus.casework import run_store
    with ExitStack() as lock_scope:
        if not nonblocking:
            lock_scope.enter_context(run_store.locked())
        with session_scope() as db:
            if nonblocking:
                # A recovery probe waits for neither the writer nor the run lock.
                # Admission to the pool occurs before taking the shared run lock.
                override_sqlite_busy_timeout(db.connection(), 0)
                if not run_store._LOCK.acquire(blocking=False):
                    return None
                lock_scope.callback(run_store._LOCK.release)
            db.execute(text('BEGIN IMMEDIATE'))
            row = db.get(AppRegressionRun, run_id)
            if row is None or row.owner_user_id != require_user_id() or row.status not in {'running', 'queued'}:
                return None
            doc = deepcopy(row.payload)
            checkpoint = current(doc)
            if checkpoint != expected:
                return None
            if dispatch:
                if checkpoint['phase'] not in {'preparing', 'may_dispatch'}:
                    return None
                updated = {**checkpoint, 'phase': 'may_dispatch'}
                if 'units' in checkpoint:
                    requested = units if units is not None else [case['execution_unit_id'] for case in doc['cases']]
                    updated['units'] = sorted(set(checkpoint['units']) | set(requested))
            else:
                if checkpoint['phase'] not in {'unstarted', 'preparing', 'may_dispatch'}:
                    return None
                updated = {**checkpoint, 'generation': checkpoint['generation'] + 1, 'token': uuid4().hex}
                if updated['phase'] == 'unstarted':
                    updated['phase'] = 'preparing'
                if updated['phase'] == 'preparing':
                    from mino_nexus.models.scout_record import ScoutRecord
                    from mino_nexus.models.execution_resource import ExecutionResource
                    from mino_nexus.models.session_event import SessionMeta
                    from mino_nexus.records.write_state import unresolved
                    # Positive admission checkpoint is required; contradictory
                    # execution evidence always downgrades it to unknown.
                    if (db.query(ScoutRecord).filter_by(task_id=run_id).first()
                            or db.query(ExecutionResource).filter_by(run_id=run_id).first()
                            or db.query(SessionMeta).filter_by(run_id=run_id).first() or unresolved(doc)):
                        updated['phase'] = 'may_dispatch'
                        if 'units' in updated:
                            all_units = [case['execution_unit_id'] for case in doc.get('cases') or []
                                         if case.get('execution_unit_id')]
                            updated['units'] = sorted(set(updated['units']) | set(all_units))
            doc[KEY] = updated
            row.payload = doc
        run_store._cache_committed_locked(run_id, doc)
        return updated


def allow_dispatch(run_id, checkpoint, *, units=None):
    from mino_nexus.casework import run_store
    with run_store.locked():
        # Same generation already crossed this sticky boundary; no extra write.
        if (checkpoint.get('phase') == 'may_dispatch' and
                (units is None or set(units).issubset(checkpoint.get('units', [])))):
            rows = run_store._fetch_payloads(limit=1, run_id=run_id)
            return bool(rows and current(rows[0]) == checkpoint and run_store.task_is_live(rows[0]))
        updated = transition(run_id, deepcopy(checkpoint), dispatch=True, units=units)
        if updated is None:
            return False
        checkpoint.update(updated)
        return True


def owns(run_id, checkpoint):
    from mino_nexus.casework import run_store
    with run_store.locked():
        expected = deepcopy(checkpoint)
    rows = run_store._fetch_payloads(limit=1, run_id=run_id)
    return bool(rows and current(rows[0]) == expected)
