"""Claim before dispatch; a restarted worker only reconciles original admissions."""
from copy import deepcopy
from sqlalchemy import text
from mino_nexus.core.database import session_scope
from mino_nexus.contract.quality import now
from mino_nexus.contract.testing_managed import select_job
from mino_nexus.contract.testing_plan import sync_receipts
from mino_nexus.models.agent_workflow import AgentWorkflow, WorkflowReport
from mino_nexus.models.run import AppRegressionRun
from mino_nexus.models.run_admission import RunAdmission
from mino_nexus.models.project import App
from mino_nexus.platform.identity import execution_user


def _evaluate_workflow(db, identity, row, stamp):
    state = deepcopy(row.state)
    tasks = {}
    for tid in state.get('task_contexts', {}):
        run = db.get(AppRegressionRun, tid)
        tasks[tid] = deepcopy(run.payload) if run and run.owner_user_id == identity[0] else None
    sync_receipts(state, tasks, identity[0])
    for job in state.get('testing_managed', {}).get('jobs', {}).values():
        if job['status'] not in {'dispatching', 'unknown'}:
            continue
        admission = db.query(RunAdmission).filter_by(owner_user_id=identity[0], request_id=job['request_id']).one_or_none()
        if admission:
            job.update(status='admitted', task_id=admission.run_id, error='', updated_at=stamp)
        else:
            job.update(status='unknown', error='reconcile_original_admission', updated_at=stamp)
    claim = select_job(state, stamp)
    needs_seal = (state.get('testing_managed', {}).get('status') == 'complete'
                  and state.get('delivery_status') not in {'delivered', 'delivered_with_findings'})
    return state, claim, needs_seal


def tick(*, dispatch=None):
    from mino_nexus.loop.case_runner import run_cases
    dispatch = dispatch or run_cases
    with session_scope() as db:
        keys = [(r.owner_user_id, r.workflow_id) for r in db.query(AgentWorkflow).filter(
            AgentWorkflow.state['testing_managed']['enabled'].as_boolean() == True
        ).order_by(AgentWorkflow.updated_at).limit(20)]
    for identity in keys:
        with session_scope() as db:
            row = db.get(AgentWorkflow, identity)
            if not row:
                continue
            probe_state, probe_claim, probe_seal = _evaluate_workflow(db, identity, row, now())
            if probe_state == row.state and not probe_claim and not probe_seal:
                continue
        claim = None
        with session_scope() as db:
            db.execute(text('BEGIN IMMEDIATE'))
            row = db.get(AgentWorkflow, identity)
            if not row:
                continue
            stamp = now()
            state, claim, needs_seal = _evaluate_workflow(db, identity, row, stamp)
            if needs_seal:
                from mino_nexus.contract.workflow_delivery import seal_report
                seal_report(state, stamp, final=True)
                for report in state.get('reports', []):
                    snapshot = report.pop('snapshot', None)
                    if snapshot is not None and db.get(WorkflowReport, (*identity, report['report_id'])) is None:
                        db.add(WorkflowReport(owner_user_id=identity[0], workflow_id=identity[1], report_id=report['report_id'],
                            metadata_json=deepcopy(report), snapshot=snapshot))
            if claim:
                app = db.get(App, claim[1]['run']['app_id'])
                if app is None or app.project_id != state['project_id']:
                    state['testing_managed']['jobs'][claim[0]].update(status='blocked', error='app_scope_mismatch')
                    claim = None
                else:
                    app_data = {c.name: getattr(app, c.name) for c in app.__table__.columns}
            if state != row.state:
                row.state, row.revision, row.updated_at = state, row.revision + 1, stamp
        if not claim:
            continue
        key, job = claim
        error = ''
        try:
            args = {k: v for k, v in job['run'].items() if k != 'app_id'}
            with execution_user(identity[0]):
                dispatch(app_data, **args, plugin_user_id=identity[0], client_request_id=job['request_id'], async_exec=True)
        except Exception as exc:
            error = type(exc).__name__
        with session_scope() as db:
            db.execute(text('BEGIN IMMEDIATE'))
            row = db.get(AgentWorkflow, identity)
            state = deepcopy(row.state)
            current = state['testing_managed']['jobs'][key]
            admission = db.query(RunAdmission).filter_by(owner_user_id=identity[0], request_id=job['request_id']).one_or_none()
            current.update(status='admitted' if admission else 'unknown', task_id=admission.run_id if admission else '',
                           error='' if admission else error or 'dispatch_missing_admission', updated_at=now())
            row.state, row.revision, row.updated_at = state, row.revision + 1, now()
