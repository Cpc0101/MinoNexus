"""Audited equivalent sheet output, independent of the immutable input lock."""
from copy import deepcopy
import re

from sqlalchemy import text as sql

from mino_nexus.contract.agent_workflow import text
from mino_nexus.contract.quality import digest, now
from mino_nexus.core.database import session_scope
from mino_nexus.models.agent_task import AgentTask
from mino_nexus.models.agent_workflow import AgentWorkflow
from mino_nexus.models.case_source import CaseSource
from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
from mino_nexus.models.run import AppRegressionRun
from mino_nexus.models.workflow_sheet_writeback import WorkflowSheetWriteback


def _task(db, owner, task_id, state):
    from mino_nexus.assistant.agent_task_runtime import current
    from mino_nexus.platform.quality_access import project_actor
    if current.get() is not None and current.get() != (owner, task_id):
        raise ValueError('sheet_output_task_binding_mismatch')
    task = db.get(AgentTask, (owner, task_id))
    if (not task or task.project_id != state.get('project_id')
            or task.state.get('source') == 'tool_call'
            or task.state.get('status') not in {'running', 'waiting_tool'}
            or task.state.get('requires_visible_startup')):
        raise ValueError('sheet_output_task_binding_invalid')
    if not any(link.get('kind') == 'workflow' and link.get('id') == state['workflow_id']
               and link.get('relation', 'scope') == 'scope' for link in task.state.get('links', [])):
        raise ValueError('sheet_output_workflow_scope_required')
    if project_actor(db, task.project_id) != owner:
        raise ValueError('sheet_output_task_binding_mismatch')
    return task


def _settled(db, owner, state, task):
    from mino_nexus.casework.task_snapshot import snapshot
    if (state.get('testing_control') or {}).get('status', 'running') != 'running':
        raise ValueError('sheet_output_workflow_not_running')
    if any(not a.get('outcome') for a in state.get('attempts', [])):
        raise ValueError('sheet_output_attempt_in_progress')
    if any(a.get('write_outcome') == 'unknown' and a.get('attempt_id') not in state.get('resolutions', {})
           for a in state.get('attempts', [])):
        raise ValueError('sheet_output_unknown_write')
    collections = [state.get('execution_receipts', {}), state.get('testing_run_receipts', {})]
    for rows in collections:
        if any(r.get('resource_isolated') or r.get('business_baseline_pending')
               or r.get('execution_started') == 'unknown' for entries in rows.values() for r in entries):
            raise ValueError('sheet_output_unknown_write')
    from mino_nexus.contract.native_reconciliation import reconciled
    historical = db.query(WorkflowSheetWriteback).filter_by(owner_user_id=owner, workflow_id=state['workflow_id']).filter(
        WorkflowSheetWriteback.status.in_(['writing', 'unknown'])).all()
    if any(not reconciled(state, r.id) for r in historical):
        raise ValueError('sheet_output_unknown_writeback')
    refs = set(state.get('task_contexts', {}))
    refs.update(a['task_id'] for a in state.get('attempts', []) if a.get('task_id'))
    refs.update(link.get('task_id') or link.get('id') for link in task.state.get('links', [])
                if link.get('kind') in {'execution', 'debug'} and link.get('relation', 'scope') == 'scope')
    for task_id in refs:
        run = db.get(AppRegressionRun, task_id)
        if not run or run.owner_user_id != owner or not isinstance(run.payload, dict):
            raise ValueError('sheet_output_execution_state_unavailable')
        doc = run.payload
        if doc.get('run_id') != task_id or doc.get('project_id') != state.get('project_id'):
            raise ValueError('sheet_output_execution_scope_mismatch')
        view = snapshot(doc, view='summary')
        if view['resource_isolated']:
            raise ValueError('sheet_output_unknown_write')
        if (run.status in {'running', 'pending', 'queued', 'cancel_requested'}
                or view['execution_pending'] or view.get('sessions_open')):
            raise ValueError('sheet_output_execution_in_progress')


def _snapshot(db, canonical):
    snapshot = db.get(CaseSourceSnapshot, canonical['read_id'])
    source = db.get(CaseSource, canonical['source_id'])
    if (not snapshot or not source or snapshot.generation != canonical['generation']
            or snapshot.configuration != source.configuration
            or len(snapshot.rows) != len(canonical['expected_units'])
            or len({r['number'] for r in snapshot.rows}) != len(snapshot.rows)):
        raise ValueError('sheet_output_snapshot_invalid')
    return snapshot


def _order(canonical):
    positions = canonical['source_positions']
    rows = [positions.get(u, {}).get('row') for u in canonical['expected_units']]
    if any(type(r) is not int or r < 1 for r in rows) or len(set(rows)) != len(rows):
        raise ValueError('sheet_output_positions_invalid')
    return sorted(canonical['expected_units'], key=lambda u: positions[u]['row'])


def equivalent_output(db, owner, state, output_read_id):
    from mino_nexus.casework.case_sources import resolve_successful_read
    from mino_nexus.assistant.workflow_sheet_writeback import _col
    original = resolve_successful_read(state.get('source_read_id'), owner, db=db)
    output = resolve_successful_read(output_read_id, owner, db=db)
    if (original['source'] != state.get('source') or original['project_id'] != state.get('project_id')
            or original['expected_units'] != state.get('expected_units')):
        raise ValueError('sheet_output_original_lock_mismatch')
    if output['project_id'] != original['project_id'] or output['kind'] != 'sheets':
        raise ValueError('sheet_output_source_scope_mismatch')
    if output['expected_units'] != original['expected_units']:
        raise ValueError('sheet_output_case_set_mismatch')
    if output['case_sources'] != original['case_sources']:
        raise ValueError('sheet_output_case_text_mismatch')
    input_snapshot, output_snapshot = _snapshot(db, original), _snapshot(db, output)
    order = _order(original)
    if _order(output) != order:
        raise ValueError('sheet_output_case_order_mismatch')
    cfg = output_snapshot.configuration
    info = output['source']
    match = re.fullmatch(r'([A-Z]{1,3})([1-9][0-9]*):([A-Z]{1,3})([1-9][0-9]*)', cfg.get('range', ''))
    if (not match or not cfg.get('node_id') or not cfg.get('sheet_id') or not cfg.get('spreadsheet_token')
            or not cfg.get('result_column') or not cfg.get('result_header')
            or any(info.get(k) != cfg.get(k) for k in ('sheet_id', 'spreadsheet_token', 'range'))):
        raise ValueError('sheet_output_configuration_unpinned')
    left, top, right, bottom = _col(match[1]), int(match[2]), _col(match[3]), int(match[4])
    columns, headers = cfg.get('columns') or {}, cfg.get('header_rows', 1)
    if (type(headers) is not int or headers < 1 or not columns or 'external_case_no' not in columns
            or any(type(i) is not int or i < 0 or left + i > right for i in columns.values())):
        raise ValueError('sheet_output_configuration_invalid')
    result_col = _col(cfg['result_column'])
    if not left <= result_col <= right or result_col in {left + i for i in columns.values()}:
        raise ValueError('sheet_output_result_column_invalid')
    for pos in output['source_positions'].values():
        if pos.get('sheet_id') != cfg['sheet_id'] or not top + headers <= pos['row'] <= bottom:
            raise ValueError('sheet_output_positions_invalid')
    evidence = {'input_read_id': original['read_id'], 'input_source': original['source'],
                'input_snapshot_hash': digest({'configuration': input_snapshot.configuration, 'rows': input_snapshot.rows}),
                'output_read_id': output['read_id'], 'output_source': info,
                'output_snapshot_hash': digest({'configuration': cfg, 'rows': output_snapshot.rows}),
                'expected_units_hash': digest(original['expected_units']), 'case_order_hash': digest(order),
                'case_text_hash': digest(original['case_sources']),
                'position_mapping_hash': digest({'input': original['source_positions'], 'output': output['source_positions']})}
    return output, {'case_count': len(order), **evidence, 'equivalence_hash': digest(evidence)}


def _public(binding):
    return {k: deepcopy(binding[k]) for k in ('task_id', 'event_id', 'expected_revision', 'proof_hash',
            'output_read_id', 'output_source', 'case_count', 'equivalence_hash', 'created_at', 'request_hash')}


def operate(owner, workflow_id, args, *, commit=False):
    owner, workflow_id = text(owner, 'owner', 128), text(workflow_id, 'workflow_id', 128)
    task_id = text(args.get('task_id'), 'task_id', 128)
    output_read_id = text(args.get('output_read_id'), 'output_read_id', 128)
    if commit:
        event_id = text(args.get('event_id'), 'event_id', 128)
        if args.get('confirm_equivalent_output') is not True:
            raise ValueError('sheet_output_confirmation_required')
        if type(args.get('expected_revision')) is not int or args['expected_revision'] < 1:
            raise ValueError('sheet_output_revision_required')
        if not re.fullmatch(r'[0-9a-f]{64}', str(args.get('proof_hash', ''))):
            raise ValueError('sheet_output_proof_required')
        request = {k: args[k] for k in ('task_id', 'output_read_id', 'event_id', 'expected_revision',
                                       'proof_hash', 'confirm_equivalent_output')}
    with session_scope() as db:
        db.execute(sql('BEGIN IMMEDIATE' if commit else 'BEGIN'))
        row = db.get(AgentWorkflow, (owner, workflow_id))
        if not row:
            raise ValueError('Unknown workflow')
        state = row.state
        task = _task(db, owner, task_id, state)
        binding = state.get('sheet_output_binding')
        if commit and binding:
            if binding['event_id'] == event_id:
                if binding['request_hash'] != digest(request):
                    raise ValueError('sheet_output_event_conflict')
                return {'workflow_id': workflow_id, 'revision': row.revision, 'binding': _public(binding), 'idempotent': True}
            raise ValueError('sheet_output_binding_immutable')
        if binding and binding['output_read_id'] != output_read_id:
            raise ValueError('sheet_output_binding_immutable')
        _settled(db, owner, state, task)
        output, evidence = equivalent_output(db, owner, state, output_read_id)
        proof_hash = digest({'owner': owner, 'workflow_id': workflow_id, 'revision': row.revision,
                             'task_id': task_id, 'evidence': evidence})
        if not commit:
            return {'workflow_id': workflow_id, 'expected_revision': row.revision, 'proof_hash': proof_hash,
                    'task_id': task_id, **evidence, 'read_only': True,
                    'binding': _public(binding) if binding else None}
        if row.revision != args['expected_revision']:
            raise ValueError('sheet_output_revision_conflict')
        if proof_hash != args['proof_hash']:
            raise ValueError('sheet_output_proof_conflict')
        binding = {**evidence, 'task_id': task_id, 'event_id': event_id,
                   'expected_revision': row.revision, 'proof_hash': proof_hash,
                   'request_hash': digest(request), 'created_at': now()}
        row.state = {**deepcopy(state), 'sheet_output_binding': binding}
        row.revision += 1
        row.updated_at = binding['created_at']
        return {'workflow_id': workflow_id, 'revision': row.revision, 'binding': _public(binding), 'idempotent': False}


def resolve_output(db, owner, state, original):
    binding = state.get('sheet_output_binding')
    if not binding:
        return original
    output, evidence = equivalent_output(db, owner, state, binding['output_read_id'])
    if binding['equivalence_hash'] != evidence['equivalence_hash']:
        raise ValueError('sheet_output_binding_proof_changed')
    return output


def get_binding(owner, workflow_id):
    from mino_nexus.platform.quality_access import project_actor
    with session_scope() as db:
        row = db.get(AgentWorkflow, (owner, workflow_id))
        if not row:
            raise ValueError('Unknown workflow')
        if project_actor(db, row.state['project_id']) != owner:
            raise ValueError('sheet_output_task_binding_mismatch')
        binding = row.state.get('sheet_output_binding')
        return {'workflow_id': workflow_id, 'revision': row.revision,
                'binding': _public(binding) if binding else None, 'read_only': True,
                'verification': 'stored_binding_only_not_current_source_or_business_verdict'}
