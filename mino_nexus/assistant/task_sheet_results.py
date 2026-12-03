"""Durable task-column outbox. Remote writes run outside record callbacks."""
from copy import deepcopy
import logging

from sqlalchemy import text as sql

from mino_nexus.assistant import task_sheet_io as io
from mino_nexus.contract.quality import digest, now
from mino_nexus.contract.task_sheet_results import debug, formal
from mino_nexus.core.database import session_scope
from mino_nexus.models.agent_workflow import AgentWorkflow
from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
from mino_nexus.models.run import AppRegressionRun
from mino_nexus.models.task_sheet_result import TaskSheetResult as Journal

LOG = logging.getLogger(__name__)


def _key(owner, task_id, kind, receipt=''):
    return 'task-sheet-' + digest([owner, task_id, kind, receipt])


def _public(row):
    binding = row.binding
    return {'id': row.id, 'task_id': row.task_id, 'kind': row.kind, 'status': row.status,
            'reason_code': row.reason_code, 'updated_at': row.updated_at,
            **{key: binding[key] for key in ('workflow_id', 'case_id', 'request_id', 'column', 'header_cell',
                                          'result_cell', 'sheet_id', 'verdict', 'text', 'header_text', 'execution_kind') if key in binding}}


def _load(ident):
    with session_scope() as db:
        row = db.get(Journal, ident)
        return deepcopy(row.binding), row.status, row.owner_user_id


def _state(ident, status, reason=''):
    with session_scope() as db:
        db.execute(sql('BEGIN IMMEDIATE'))
        row = db.get(Journal, ident)
        if row.status != 'confirmed':
            row.status, row.reason_code, row.updated_at = status, reason, now()


def _source(db, owner, doc, workflow_id):
    from mino_nexus.assistant.workflow_sheet_binding import resolve_output
    from mino_nexus.assistant.workflow_sheet_writeback import _current_source, _letters
    from mino_nexus.casework.case_sources import resolve_successful_read
    row = db.get(AgentWorkflow, (owner, workflow_id))
    if not row or row.state.get('project_id') != doc.get('project_id'):
        raise ValueError('sheet_workflow_scope_mismatch')
    state = row.state
    original = resolve_successful_read(state.get('source_read_id', ''), owner, db=db)
    if set(original['expected_units']) != set(state.get('expected_units', [])):
        raise ValueError('sheet_workflow_source_mismatch')
    output = resolve_output(db, owner, state, original)
    if output.get('kind') != 'sheets':
        raise ValueError('sheet_output_not_bound')
    _, cfg = _current_source(db, owner, output['read_id'])
    snapshot = db.get(CaseSourceSnapshot, output['read_id'])
    left, top, right, bottom = io.bounds(cfg.get('range'), cfg['sheet_id'])
    headers = cfg.get('header_rows', 1)
    if type(headers) is not int or not 1 <= headers <= bottom - top:
        raise ValueError('sheet_header_unbound')
    rows = {}
    for item in snapshot.rows:
        row_number = item.get('position', {}).get('row')
        if type(row_number) is not int or not top + headers <= row_number <= bottom:
            raise ValueError('sheet_case_row_invalid')
        cells = {}
        for name, index in cfg['columns'].items():
            if type(index) is not int or not left <= left + index <= right:
                raise ValueError('sheet_source_column_invalid')
            value = item['number'] if name == 'external_case_no' else item['fields'].get(name, '')
            cells[_letters(left + index) + str(row_number)] = str(value)
        rows[item['number']] = {'row': row_number, 'cells': cells}
    if len({r['row'] for r in rows.values()}) != len(rows):
        raise ValueError('sheet_case_row_duplicate')
    return {'task_id': doc['run_id'], 'header_text': doc['run_id'] + ('（调试）' if doc.get('execution_kind') == 'debug' else ''),
            'execution_kind': 'debug' if doc.get('execution_kind') == 'debug' else 'formal',
            'workflow_id': workflow_id, 'project_id': doc['project_id'],
            'source_read_id': output['read_id'], 'input_source_read_id': original['read_id'],
            'node_id': cfg['node_id'], 'spreadsheet_token': cfg['spreadsheet_token'], 'sheet_id': cfg['sheet_id'],
            'header_row': top + headers - 1, 'rows': rows}


def _register(db, owner, doc, workflow_id):
    ident = _key(owner, doc['run_id'], 'column')
    prior = db.get(Journal, ident)
    if prior:
        if prior.binding.get('workflow_id') != workflow_id:
            raise ValueError('sheet_task_workflow_conflict')
        return prior
    binding = _source(db, owner, doc, workflow_id)
    row = Journal(id=ident, owner_user_id=owner, task_id=doc['run_id'], kind='column', status='pending',
                  sheet_key=digest([binding['spreadsheet_token'], binding['sheet_id']]), slot='column',
                  binding=binding, reason_code='', updated_at=now())
    db.add(row)
    db.flush()
    return row


def prepare_formal(owner, doc):
    """Freeze the output mapping before durable admission; no external IO."""
    workflow_id = (doc.get('workflow_binding') or {}).get('workflow_id')
    if not workflow_id or doc.get('execution_kind') == 'debug':
        return
    with session_scope() as db:
        try:
            binding = _source(db, owner, doc, workflow_id)
            doc['sheet_result_binding'] = {'status': 'pending', 'binding': binding}
        except (ValueError, io.SheetReadError) as exc:
            doc['sheet_result_binding'] = {'status': 'unbound', 'binding': {'workflow_id': workflow_id},
                                          'reason_code': str(exc)}


def bind_debug(owner, task_id, session_id, args):
    workflow_id, case_id = args.get('workflow_id', ''), args.get('case_id', '')
    if not workflow_id and not case_id:
        return {'status': 'unbound', 'reason_code': 'debug_sheet_case_binding_required'}
    if not workflow_id or not case_id or not args.get('client_request_id'):
        raise ValueError('debug_sheet_case_binding_required')
    request = args['client_request_id']
    fingerprint = digest({k: v for k, v in args.items() if k not in {'workflow_id', 'case_id'}})
    ident = _key(owner, task_id, 'command', request)
    with session_scope() as db:
        db.execute(sql('BEGIN IMMEDIATE'))
        run = db.get(AppRegressionRun, task_id)
        if not run or run.owner_user_id != owner or run.payload.get('execution_kind') != 'debug' or not any(c.get('report_run_id') == session_id for c in run.payload.get('cases', [])):
            raise ValueError('debug_sheet_task_scope_mismatch')
        prior = db.get(Journal, ident)
        identity = {'workflow_id': workflow_id, 'case_id': case_id, 'request_id': request,
                    'session_id': session_id, 'fingerprint': fingerprint}
        if prior:
            if any(prior.binding.get(k) != v for k, v in identity.items()):
                raise ValueError('debug_sheet_request_binding_conflict')
            return _public(prior)
        column = _register(db, owner, run.payload, workflow_id)
        if case_id not in column.binding['rows']:
            raise ValueError('debug_sheet_case_not_in_source')
        previous = db.query(Journal).filter_by(owner_user_id=owner, task_id=task_id, kind='command').order_by(Journal.sequence.desc()).first()
        row = Journal(id=ident, owner_user_id=owner, task_id=task_id, kind='command', status='pending',
                      sequence=previous.sequence + 1 if previous else 1, binding=identity,
                      sheet_key=column.sheet_key, slot=case_id, updated_at=now())
        db.add(row)
        return _public(row)


def capture_debug(owner, task_id, summary):
    command = summary.get('command') or {}
    if not command.get('request_id') or not debug(command):
        return
    ident = _key(owner, task_id, 'command', command['request_id'])
    with session_scope() as db:
        db.execute(sql('BEGIN IMMEDIATE'))
        row = db.get(Journal, ident)
        if row and row.status == 'pending':
            # Preserve only display feedback and the original receipt identity.
            row.binding = {**row.binding, 'display': debug(command)}
            row.status, row.updated_at = 'ready', now()


def get_status(owner, task_id, *, reconcile=False):
    from mino_nexus.platform.quality_access import project_actor
    with session_scope() as db:
        run = db.get(AppRegressionRun, task_id)
        if not run or run.owner_user_id != owner:
            raise ValueError('sheet_task_not_found')
        project_actor(db, run.payload['project_id'])
        header = task_id + ('（调试）' if run.payload.get('execution_kind') == 'debug' else '')
        rows = db.query(Journal).filter_by(owner_user_id=owner, task_id=task_id).order_by(Journal.updated_at, Journal.id).all()
        ids = [r.id for r in rows if r.status in {'writing', 'unknown'}] if reconcile else []
    for ident in ids:
        _reconcile(ident)
    with session_scope() as db:
        rows = db.query(Journal).filter_by(owner_user_id=owner, task_id=task_id).order_by(Journal.updated_at, Journal.id).all()
        return {'task_id': task_id, 'column_header': header, 'items': [_public(r) for r in rows],
                'status': 'recorded' if rows else 'unbound',
                'reason_code': '' if rows else 'sheet_task_source_binding_missing'}


def _reconcile(ident):
    binding, status, owner = _load(ident)
    if status not in {'writing', 'unknown'}:
        return
    from mino_nexus.platform.identity import execution_user
    try:
        with execution_user(owner):
            confirmed = io.header_observed(binding) if 'case_id' not in binding else io.inspect_result(binding)[0]
        _state(ident, 'confirmed' if confirmed else 'unknown', '' if confirmed else 'sheet_write_not_confirmed_read_only')
    except io.SheetReadError as exc:
        _state(ident, 'unknown', str(exc))


def _column(ident):
    binding, status, _ = _load(ident)
    if status == 'confirmed':
        return binding
    if status in {'writing', 'unknown'}:
        _reconcile(ident)
        binding, status, _ = _load(ident)
        return binding if status == 'confirmed' else None
    if status == 'unbound':
        return None
    try:
        planned = io.header_plan(binding)
    except io.SheetReadError as exc:
        _state(ident, 'blocked', str(exc))
        return None
    with session_scope() as db:
        db.execute(sql('BEGIN IMMEDIATE'))
        row = db.get(Journal, ident)
        if row.status not in {'pending', 'blocked'}:
            return None
        active = db.query(Journal).filter(Journal.sheet_key == row.sheet_key, Journal.kind == 'column',
                                         Journal.status.in_(['writing', 'unknown']), Journal.id != ident).first()
        if active:
            row.status, row.reason_code = 'blocked', 'sheet_previous_column_write_unresolved'
            return None
        row.binding, row.status, row.updated_at = planned, 'writing', now()
    try:
        io.verify_header_position(planned)
    except io.SheetReadError as exc:
        # No write has been issued, so a new preflight is safe.
        _state(ident, 'blocked', str(exc))
        return None
    try:
        io.write_header(planned)
        confirmed = io.header_observed(planned)
        _state(ident, 'confirmed' if confirmed else 'unknown', '' if confirmed else 'sheet_header_write_not_confirmed')
        return planned if confirmed else None
    except io.SheetReadError as exc:
        _state(ident, 'unknown', str(exc))
        return None


def _result(owner, task_id, column, case_id, display, revision):
    binding = {**column, **display, 'case_id': case_id,
               'result_cell': column['column'] + str(column['rows'][case_id]['row'])}
    ident = _key(owner, task_id, 'result', digest([case_id, revision, display]))
    if len(display['text']) > 45000:
        _record_blocked(owner, task_id, ident, binding, 'sheet_feedback_cell_limit')
        return
    with session_scope() as db:
        prior = db.get(Journal, ident)
        if prior:
            status = prior.status
        else:
            status = 'pending'
    if status in {'writing', 'unknown'}:
        _reconcile(ident)
        return
    if status == 'confirmed':
        return
    try:
        observed, value = io.inspect_result(binding)
    except io.SheetReadError as exc:
        _record_blocked(owner, task_id, ident, binding, str(exc))
        return
    with session_scope() as db:
        db.execute(sql('BEGIN IMMEDIATE'))
        row = db.get(Journal, ident)
        if row and row.status not in {'blocked', 'pending'}:
            return
        key = digest([column['spreadsheet_token'], column['sheet_id']])
        active = db.query(Journal).filter(Journal.sheet_key == key, Journal.slot == binding['result_cell'],
                                          Journal.status.in_(['writing', 'unknown']), Journal.id != ident).first()
        if active:
            return
        previous = db.query(Journal).filter_by(sheet_key=key, slot=binding['result_cell'], status='confirmed').all()
        if value not in (None, '') and not observed and not any(p.owner_user_id == owner and p.binding.get('text') == value for p in previous):
            reason = 'sheet_result_cell_contains_unmanaged_value'
            if row:
                row.status, row.reason_code, row.updated_at = 'blocked', reason, now()
            else:
                db.add(Journal(id=ident, owner_user_id=owner, task_id=task_id, kind='result', sheet_key=key,
                               slot=binding['result_cell'], status='blocked', binding=binding, reason_code=reason, updated_at=now()))
            return
        if not row:
            row = Journal(id=ident, owner_user_id=owner, task_id=task_id, kind='result', sheet_key=key,
                          slot=binding['result_cell'], binding=binding, updated_at=now())
            db.add(row)
        row.status, row.reason_code = ('confirmed' if observed else 'writing'), ''
    if observed:
        return
    try:
        io.write_result(binding)
        confirmed = io.inspect_result(binding)[0]
        _state(ident, 'confirmed' if confirmed else 'unknown', '' if confirmed else 'sheet_result_write_not_confirmed')
    except io.SheetReadError as exc:
        _state(ident, 'unknown', str(exc))


def _record_blocked(owner, task_id, ident, binding, reason):
    with session_scope() as db:
        db.execute(sql('BEGIN IMMEDIATE'))
        row = db.get(Journal, ident)
        if not row:
            row = Journal(id=ident, owner_user_id=owner, task_id=task_id, kind='result',
                          sheet_key=digest([binding['spreadsheet_token'], binding['sheet_id']]),
                          slot=binding['result_cell'], binding=binding, status='blocked', updated_at=now())
            db.add(row)
        if row.status in {'pending', 'blocked'}:
            row.status, row.reason_code, row.updated_at = 'blocked', reason, now()


def process(ident):
    binding, _, owner = _load(ident)
    from mino_nexus.casework import run_store
    from mino_nexus.platform.identity import execution_user
    with execution_user(owner):
        doc = run_store.get(binding['task_id']) if binding.get('task_id') else None
        if not doc:
            return
        if doc.get('execution_kind') == 'debug':
            for case in doc.get('cases', []):
                capture_debug(owner, doc['run_id'], case)
        # Resolve earlier unknown result writes before considering newer receipts.
        with session_scope() as db:
            pending = db.query(Journal.id).filter_by(owner_user_id=owner, task_id=doc['run_id'], kind='result').filter(Journal.status.in_(['writing', 'unknown'])).all()
        for (result_id,) in pending:
            _reconcile(result_id)
        with session_scope() as db:
            from mino_nexus.assistant.workflow_sheet_writeback import _current_source
            try:
                _current_source(db, owner, binding['source_read_id'])
            except ValueError as exc:
                row = db.get(Journal, ident)
                # A confirmed column keeps its identity even if its source is later invalidated.
                row.reason_code = str(exc)
                return
        column = _column(ident)
        if not column:
            return
        if doc.get('execution_kind') == 'debug':
            with session_scope() as db:
                commands = db.query(Journal).filter_by(owner_user_id=owner, task_id=doc['run_id'], kind='command', status='ready').order_by(Journal.sequence).all()
                latest = {c.binding['case_id']: (deepcopy(c.binding['display']), c.id) for c in commands}
            for case_id, (display, revision) in latest.items():
                _result(owner, doc['run_id'], column, case_id, display, revision)
        else:
            ids = {c['case_id'] for c in [*doc.get('cases', []), *doc.get('skipped_cases', [])]}
            for case_id in sorted(ids & set(column['rows'])):
                display = formal(doc, case_id)
                if display:
                    revision = digest([{k: c.get(k) for k in ('session_id', 'attempt_id', 'summary_version', 'execution_unit_id')} for c in doc.get('cases', []) if c.get('case_id') == case_id])
                    _result(owner, doc['run_id'], column, case_id, display, revision)


def tick(limit=20):
    with session_scope() as db:
        rows = db.query(Journal).filter(Journal.kind == 'column', Journal.status != 'unbound').order_by(Journal.updated_at, Journal.id).limit(limit).all()
        ids = [r.id for r in rows]
    for ident in ids:
        try:
            process(ident)
        except Exception:
            # The persisted write claim survives process interruption; never replay it.
            LOG.exception('Task sheet processing deferred: %s', ident)
        finally:
            with session_scope() as db:
                row = db.get(Journal, ident)
                if row:
                    row.updated_at = now()
