"""Recover debug command receipts before processing the durable sheet outbox."""
from mino_nexus.assistant import task_sheet_results as sheets
from mino_nexus.core.database import session_scope
from mino_nexus.models.task_sheet_result import TaskSheetResult
from mino_nexus.platform.identity import execution_user


def tick(limit=20):
    from mino_nexus.loop.debug_cases import DebugCallError, control
    with session_scope() as db:
        pending = db.query(TaskSheetResult).filter_by(kind='command', status='pending').order_by(
            TaskSheetResult.updated_at, TaskSheetResult.id).limit(limit).all()
        commands = [(r.id, r.owner_user_id, r.task_id, dict(r.binding)) for r in pending]
    for ident, owner, task_id, binding in commands:
        with execution_user(owner):
            try:
                summary = control(binding['session_id'], 'status', {'client_request_id': binding['request_id']})
                sheets.capture_debug(owner, task_id, summary)
            except (DebugCallError, ValueError):
                # Absence or a disconnected node is not a skipped case or a pass.
                pass
            finally:
                from mino_nexus.contract.quality import now
                with session_scope() as db:
                    row = db.get(TaskSheetResult, ident)
                    if row:
                        row.updated_at = now()
    sheets.tick(limit=limit)
