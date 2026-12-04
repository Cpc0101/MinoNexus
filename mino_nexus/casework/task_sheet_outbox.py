"""Persist prepared task-column bindings with run admission, without remote IO."""
from mino_nexus.contract.quality import digest, now
from mino_nexus.models.task_sheet_result import TaskSheetResult


def column_id(owner, task_id):
    return 'task-sheet-' + digest([owner, task_id, 'column', ''])


def register(db, doc):
    prepared = doc.get('sheet_result_binding')
    if not prepared or prepared.get('status') == 'agent_native':
        return
    owner, task_id = doc['owner_user_id'], doc['run_id']
    ident = column_id(owner, task_id)
    if db.get(TaskSheetResult, ident):
        return
    binding = prepared['binding']
    db.add(TaskSheetResult(id=ident, owner_user_id=owner, task_id=task_id, kind='column',
                          sheet_key=digest([binding['spreadsheet_token'], binding['sheet_id']]) if prepared['status'] == 'pending' else '',
                          slot='column', status=prepared['status'], binding=binding,
                          reason_code=prepared.get('reason_code', ''), updated_at=now()))
