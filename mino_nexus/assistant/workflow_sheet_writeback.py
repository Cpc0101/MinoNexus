"""Historical writeback receipts and pure spreadsheet address helpers; no provider IO."""
import re
from mino_nexus.contract.quality import digest
from mino_nexus.core.database import session_scope
from mino_nexus.models.workflow_sheet_writeback import WorkflowSheetWriteback


def _col(name):
    out = 0
    if not re.fullmatch(r'[A-Z]{1,3}', name):
        raise ValueError('sheet_column_invalid')
    for c in name:
        out = out * 26 + ord(c) - 64
    return out


def _letters(n):
    name = ''
    while n:
        n, rem = divmod(n - 1, 26)
        name = chr(65 + rem) + name
    return name


def receipt_identity(owner, workflow_id, case_id, source_read_id, receipt_set_hash):
    return 'sheet-' + digest({'owner': owner, 'workflow': workflow_id, 'case': case_id,
                               'source': source_read_id, 'evidence': receipt_set_hash})


def sync_native_uncertainty(db, owner, state):
    """Project retained uncertain rows into the frozen native receipt ledger."""
    from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
    from mino_nexus.contract.native_reconciliation import legacy_context
    rows = db.query(WorkflowSheetWriteback).filter_by(
        owner_user_id=owner, workflow_id=state['workflow_id']).filter(
            WorkflowSheetWriteback.status.in_(['writing', 'unknown'])).all()
    for row in rows:
        writes = state.setdefault('native_writes', {})
        if row.id in writes:
            continue
        snapshot = db.get(CaseSourceSnapshot, row.binding.get('source_read_id'))
        context = {}
        if snapshot:
            try:
                context = legacy_context(row.id, row.binding, snapshot.configuration)
            except ValueError:
                pass
        writes[row.id] = {**context, 'request_id': row.id, 'case_id': row.case_id,
                          'receipt_set_hash': row.binding.get('receipt_set_hash', ''),
                          'status': 'unknown', 'legacy': True,
                          'reason_code': row.reason_code or 'native_write_original_reconciliation_required'}


def recover(owner, workflow_id, case_id, writeback_id=''):
    from mino_nexus.models.agent_workflow import AgentWorkflow
    from mino_nexus.platform.quality_access import project_actor
    with session_scope() as db:
        workflow = db.get(AgentWorkflow, (owner, workflow_id))
        if not workflow:
            raise ValueError('workflow_missing')
        project_actor(db, workflow.state['project_id'])
        query = db.query(WorkflowSheetWriteback).filter_by(owner_user_id=owner, workflow_id=workflow_id, case_id=case_id)
        if writeback_id:
            query = query.filter_by(id=writeback_id)
        rows = query.order_by(WorkflowSheetWriteback.updated_at.desc()).limit(100).all()
        from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
        from mino_nexus.contract.native_reconciliation import legacy_context
        def context(row):
            snapshot = db.get(CaseSourceSnapshot, row.binding.get('source_read_id'))
            return legacy_context(row.id, row.binding, snapshot.configuration) if snapshot and row.status in {'writing', 'unknown'} else {}
        return {'items': [{'native_reconciliation': context(r), 'writeback_id': r.id, 'status': r.status, 'reason_code': r.reason_code,
                          'binding': r.binding, 'updated_at': r.updated_at} for r in rows],
                'read_only': True, 'remote_reconciled': False, 'reason_code': 'integration_agent_native',
                'next_tool': 'source_write_receipt'}


def apply(*args, **kwargs):
    raise ValueError('integration_agent_native')
