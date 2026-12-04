"""Bind native reports to all required formal targets, without provider IO."""
from mino_nexus.casework import native_deliveries, case_sources
from mino_nexus.contract.ownership import current_user_id
from mino_nexus.core.database import session_scope
from mino_nexus.models.agent_workflow import AgentWorkflow
from mino_nexus.platform.quality_access import project_actor
from mino_nexus.assistant.agent_workflow import operate


def receive(project_id, args):
    workflow_id, case_id = args.get('workflow_id'), args.get('case_id')
    if bool(workflow_id) != bool(case_id):
        raise ValueError('native_write_workflow_case_required')
    replay = native_deliveries.replay_write(project_id, args)
    if replay is not None:
        return replay
    if args.get('reconciles_request_id'):
        # The immutable original, not a later source/run, identifies a readback.
        # Its owned identity is rechecked inside the write transaction.
        return native_deliveries.write_receipt(project_id, args)
    if workflow_id:
        owner = current_user_id()
        # Refresh only original receipts. Execution navigation intentionally
        # needs one target, whereas writeback aggregates all required targets.
        operate(owner, workflow_id, 'get', {})
        with session_scope() as db:
            project_actor(db, project_id)
            workflow = db.get(AgentWorkflow, (owner, workflow_id))
            if not workflow or workflow.state.get('project_id') != project_id:
                raise ValueError('native_write_workflow_scope_invalid')
            from mino_nexus.assistant.workflow_sheet_binding import resolve_output
            from mino_nexus.assistant.workflow_execution_view import formal_writebacks
            source = case_sources.resolve_successful_read(workflow.state['source_read_id'], owner, db=db)
            output = resolve_output(db, owner, workflow.state, source)
            candidate = next(iter(formal_writebacks(workflow.state, source, output, case_id)), None)
            if (not candidate or candidate['case_id'] != case_id
                    or candidate['receipt_set_hash'] != args.get('receipt_set_hash')
                    or candidate.get('source_ref') != args['source_ref']
                    or candidate.get('provider') != args['provider']
                    or candidate.get('verdict') != args.get('verdict')):
                raise ValueError('native_write_current_formal_verdict_required')
    return native_deliveries.write_receipt(project_id, args)
