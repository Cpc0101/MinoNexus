"""Dispatch declared scripts once; crash recovery only queries admission receipts."""
from datetime import datetime, timezone
import re
from sqlalchemy import text, case
from mino_nexus.contract.agent_workflow import _time
from mino_nexus.contract.quality import digest, now
from mino_nexus.core.database import session_scope
from mino_nexus.models.agent_workflow import WorkflowWake
from mino_nexus.models.run import AppRegressionRun
from mino_nexus.models.run_admission import RunAdmission
from mino_nexus.models.project import App
from mino_nexus.platform.identity import execution_user


def tick(*, dispatch=None, timestamp=None):
    from mino_nexus.loop.case_runner import run_cases
    dispatch = dispatch or run_cases
    timestamp = datetime.fromtimestamp(_time(timestamp or now()), timezone.utc).isoformat()
    with session_scope() as db:
        keys = [(r.owner_user_id, r.workflow_id, r.wake_id) for r in db.query(WorkflowWake).filter(
            WorkflowWake.status.in_(['queued', 'dispatching', 'unknown']), WorkflowWake.due_at <= timestamp
        ).order_by(case((WorkflowWake.status == 'queued', 0), else_=1), WorkflowWake.due_at).limit(20)]
    for key in keys:
        with session_scope() as db:
            db.execute(text('BEGIN IMMEDIATE'))
            row = db.get(WorkflowWake, key)
            request_id = 'wake-' + digest(list(key))
            admitted = db.query(RunAdmission).filter_by(owner_user_id=key[0], request_id=request_id).one_or_none()
            if admitted:
                row.status, row.task_id, row.updated_at = 'dispatched', admitted.run_id, timestamp
                continue
            if row.status != 'queued':
                if _time(timestamp) - _time(row.updated_at) > 120:
                    row.status, row.error = 'unknown', 'dispatch_ack_unknown_reconcile_original_admission'
                continue
            original = db.get(AppRegressionRun, row.request['original_task_id'])
            if not original or original.owner_user_id != key[0]:
                row.status, row.error = 'failed', 'original_task_missing'
                continue
            if original.status in {'running', 'queued', 'cancelling'} or (original.payload or {}).get('business_baseline_pending') or any(c.get('resource_isolated') or c.get('execution_started') == 'unknown' for c in (original.payload or {}).get('cases', []) if c['case_id'] in {cid for t in row.request['run']['script_targets'] for cid in t['case_ids']}):
                row.due_at = datetime.fromtimestamp(_time(timestamp) + 30, timezone.utc).isoformat()
                continue
            app = db.get(App, row.request['run']['app_id'])
            if app is None:
                row.status, row.error = 'failed', 'app_missing'
                continue
            app_data = {c.name: getattr(app, c.name) for c in app.__table__.columns}
            args = {k: v for k, v in row.request['run'].items() if k != 'app_id'}
            args.update(workflow_id=key[1], plugin_user_id=key[0], client_request_id=request_id,
                        derived_from=row.request['original_task_id'], async_exec=True)
            row.status, row.updated_at = 'dispatching', timestamp
        try:
            with execution_user(key[0]):
                dispatch(app_data, **args)
            with session_scope() as db:
                row = db.get(WorkflowWake, key)
                admission = db.query(RunAdmission).filter_by(owner_user_id=key[0], request_id=request_id).one_or_none()
                row.status, row.task_id = ('dispatched', admission.run_id) if admission else ('unknown', '')
                row.error = '' if admission else 'dispatch_missing_admission'
                row.updated_at = timestamp
        except Exception as exc:
            # A failure can follow accepted work: retain unknown until admission is reconciled.
            with session_scope() as db:
                row = db.get(WorkflowWake, key)
                row.status, row.error, row.updated_at = 'unknown', str(exc) if isinstance(exc, ValueError) and re.fullmatch(r'[a-z_]+', str(exc)) else type(exc).__name__, timestamp
