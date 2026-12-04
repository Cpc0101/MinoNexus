"""Read retained task-column receipts; external writes belong to native agents."""
from mino_nexus.contract.quality import digest
from mino_nexus.core.database import session_scope
from mino_nexus.models.run import AppRegressionRun
from mino_nexus.models.task_sheet_result import TaskSheetResult as Journal


def _key(owner, task_id, kind, receipt=''):
    return 'task-sheet-' + digest([owner, task_id, kind, receipt])


def _public(row):
    binding = row.binding
    return {'id': row.id, 'task_id': row.task_id, 'kind': row.kind, 'status': row.status,
            'reason_code': row.reason_code, 'updated_at': row.updated_at,
            **{key: binding[key] for key in ('workflow_id', 'case_id', 'request_id', 'column', 'header_cell',
                                          'result_cell', 'sheet_id', 'verdict', 'text', 'header_text', 'execution_kind') if key in binding}}


def prepare_formal(owner, doc):
    doc['sheet_result_binding'] = {'status': 'agent_native', 'reason_code': 'integration_agent_native'}


def bind_debug(*args, **kwargs):
    return {'status': 'agent_native', 'reason_code': 'integration_agent_native'}


def capture_debug(*args, **kwargs):
    return None


def get_status(owner, task_id, *, reconcile=False):
    from mino_nexus.platform.quality_access import project_actor
    with session_scope() as db:
        run = db.get(AppRegressionRun, task_id)
        if not run or run.owner_user_id != owner:
            raise ValueError('sheet_task_not_found')
        project_actor(db, run.payload['project_id'])
        header = task_id + ('（调试）' if run.payload.get('execution_kind') == 'debug' else '')
        rows = db.query(Journal).filter_by(owner_user_id=owner, task_id=task_id).order_by(Journal.updated_at, Journal.id).all()
        return {'task_id': task_id, 'column_header': header, 'items': [_public(r) for r in rows],
                'read_only': True, 'remote_reconciled': False, 'execution': 'agent_native',
                'status': 'recorded' if rows else 'unbound',
                'reason_code': '' if rows else 'sheet_task_source_binding_missing'}



def tick(limit=20):
    return 0
