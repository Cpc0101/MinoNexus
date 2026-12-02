"""Durable formal-result writeback; uncertain writes are reconciled by read only."""
import re

from sqlalchemy import text

from mino_nexus.contract.quality import digest, now
from mino_nexus.core.database import session_scope
from mino_nexus.models.workflow_sheet_writeback import WorkflowSheetWriteback

_COLOR = {'passed': '#008000', 'failed': '#C00000'}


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


class SheetReadError(Exception):
    pass


def _cli(binding, action, options, *, write=False):
    from mino_nexus.resources.node_plugin_call import PluginCallError, call_plugin
    try:
        reply = call_plugin(kind='cli', plugin_id='feishu', capability_id='plugin.cli.feishu',
                            node_id=binding['node_id'], timeout=30,
                            params={'action': 'command', 'mode': 'write' if write else 'read',
                                    'command': ['sheets', action], 'options': {
                                        'spreadsheet-token': binding['spreadsheet_token'], **options}})
    except PluginCallError:
        raise SheetReadError('sheet_write_outcome_unknown' if write else 'sheet_read_unavailable') from None
    payload = reply.get('data')
    if reply.get('ok') is not True or not isinstance(payload, dict) or payload.get('ok') is False:
        raise SheetReadError('sheet_write_outcome_unknown' if write else 'sheet_read_unavailable')
    return payload.get('data', payload)


def _read(binding, ranges):
    payload = _cli(binding, '+cells-get', {'sheet-id': binding['sheet_id'], 'range': ','.join(ranges),
                                           'include': 'value,formula,style', 'format': 'json'})
    blocks = payload.get('ranges') if isinstance(payload, dict) and not payload.get('has_more') else None
    if not isinstance(blocks, list) or len(blocks) != len(ranges):
        raise SheetReadError('sheet_read_incomplete')
    out = []
    for expected, block in zip(ranges, blocks):
        if not isinstance(block, dict) or block.get('truncated'):
            raise SheetReadError('sheet_read_incomplete')
        actual = str(block.get('actual_range') or block.get('range') or '').replace('$', '')
        if '!' in actual:
            tab, actual = actual.rsplit('!', 1)
            if tab.strip("'") != binding['sheet_id']:
                raise SheetReadError('sheet_read_identity_mismatch')
        if actual == expected.split(':')[0] and len(set(expected.split(':'))) == 1:
            actual = expected
        cells = block.get('cells')
        if actual != expected or not isinstance(cells, list) or len(cells) != 1 or not isinstance(cells[0], list):
            raise SheetReadError('sheet_read_identity_mismatch')
        if len(cells[0]) != 1 or not isinstance(cells[0][0], dict):
            raise SheetReadError('sheet_read_incomplete')
        out.append(cells[0][0])
    return out


def _matches(binding, cells):
    ident, note, header = cells
    if (ident.get('value') != binding['case_id'] or ident.get('formula')
            or header.get('value') != binding['result_header'] or header.get('formula') or note.get('formula')):
        raise SheetReadError('sheet_row_or_header_changed')
    style = ident.get('cell_styles') or ident.get('style') or {}
    return note.get('value') == binding['text'] and (
        isinstance(style, dict) and str(style.get('font_color') or '').upper() == binding['color'])


def _inspect(binding):
    names = [binding[k] for k in ('id_cell', 'result_cell', 'header_cell')]
    cells = _read(binding, [f'{name}:{name}' for name in names])
    return _matches(binding, cells), cells[1].get('value')


def _observe(binding):
    return _inspect(binding)[0]


def _send(binding):
    sheet_id = binding['sheet_id']
    _cli(binding, '+batch-update', {'yes': True, 'operations': [
        {'shortcut': '+cells-set', 'input': {'sheet_id': sheet_id, 'range': binding['result_cell'],
                                            'cells': [[{'value': binding['text']}]]}},
        {'shortcut': '+cells-set-style', 'input': {'sheet_id': sheet_id, 'range': binding['id_cell'],
                                                  'font_color': binding['color']}},
    ]}, write=True)


def _current_source(db, owner, source_read_id):
    from mino_nexus.models.case_source import CaseSource
    from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
    from mino_nexus.platform.project_guard import owned
    from mino_nexus.platform.quality_access import project_actor

    snapshot = db.get(CaseSourceSnapshot, source_read_id)
    if not snapshot:
        raise ValueError('sheet_writeback_source_missing')
    owned(db, snapshot.project_id, write=True)
    project_actor(db, snapshot.project_id)
    source = db.get(CaseSource, snapshot.source_id)
    if (not source or source.kind != 'sheets' or source.owner_user_id != owner
            or source.generation != snapshot.generation or source.content_digest != snapshot.content_hash):
        raise ValueError('sheet_writeback_source_changed')
    cfg = snapshot.configuration
    if not cfg or cfg != source.configuration or not cfg.get('node_id'):
        raise ValueError('sheet_writeback_configuration_unpinned')
    return snapshot.project_id, cfg


def _candidate_row(owner, workflow_id, case_id, body):
    from mino_nexus.assistant.agent_workflow import operate
    view = operate(owner, workflow_id, 'get', {
        'section': 'execution', 'writeback_case_id': case_id, 'limit': 1,
        'app_id': body.app_id, 'environment': body.environment, 'surface': body.surface,
        'expected_sheet_id': body.sheet_id, 'expected_spreadsheet_token': body.spreadsheet_token})
    candidate = next((c for c in view.get('writeback_candidates', []) if c['case_id'] == case_id), None)
    if not candidate:
        raise ValueError(view['next_action'].get('reason_code') if not view.get('source')
                         else 'sheet_writeback_formal_verdict_required')
    with session_scope() as db:
        project_id, cfg = _current_source(db, owner, view.get('output_source_read_id', view['source_read_id']))
    match = re.fullmatch(r'([A-Z]{1,3})([1-9][0-9]*):([A-Z]{1,3})([1-9][0-9]*)', cfg.get('range', ''))
    if not match or not cfg.get('header_rows', 1):
        raise ValueError('sheet_writeback_header_unbound')
    left, top, right, bottom = _col(match[1]), int(match[2]), _col(match[3]), int(match[4])
    id_col = left + cfg['columns']['external_case_no']
    result_col = _col(body.result_column)
    # Do not permit writes into a locked source input column, even when a caller mislabels it.
    protected = {left + index for index in cfg['columns'].values()}
    row = candidate['row']
    header = top + cfg.get('header_rows', 1) - 1
    if (result_col in protected or id_col > right or not header < row <= bottom
            or body.result_column != cfg.get('result_column', body.result_column)):
        raise ValueError('sheet_writeback_result_column_invalid')
    if body.result_header != cfg.get('result_header', body.result_header):
        raise ValueError('sheet_writeback_result_header_invalid')
    if candidate['verdict'] == 'failed' and not body.note.strip():
        raise ValueError('sheet_writeback_failure_note_required')
    receipt_hash = candidate['receipt_set_hash']
    label = '通过' if candidate['verdict'] == 'passed' else '失败'
    note = body.note.strip()
    return {
        'project_id': project_id, 'case_id': case_id, 'source_read_id': view.get('output_source_read_id', view['source_read_id']),
        'input_source_read_id': view['source_read_id'], 'receipt_set_hash': receipt_hash,
        'task_ids': candidate['task_ids'], 'verdict': candidate['verdict'], 'row': row,
        'node_id': cfg['node_id'], 'spreadsheet_token': candidate['spreadsheet_token'], 'sheet_id': candidate['sheet_id'],
        'id_cell': f'{_letters(id_col)}{row}', 'result_cell': f'{body.result_column}{row}',
        'header_cell': f'{body.result_column}{header}', 'result_header': body.result_header,
        'color': _COLOR[candidate['verdict']], 'text': f'{label}{("：" + note) if note else ""} [Mino {receipt_hash[:16]}]',
    }


def _public(row):
    return {'writeback_id': row.id, 'workflow_id': row.workflow_id, 'case_id': row.case_id,
            'status': row.status, 'reason_code': row.reason_code, 'updated_at': row.updated_at,
            **{k: row.binding[k] for k in ('verdict', 'sheet_id', 'row', 'id_cell', 'result_cell', 'receipt_set_hash', 'task_ids')}}


def receipt_identity(owner, workflow_id, case_id, source_read_id, receipt_set_hash):
    return 'sheet-' + digest({'owner': owner, 'workflow': workflow_id, 'case': case_id,
                               'source': source_read_id, 'evidence': receipt_set_hash})


def _load(owner, workflow_id, case_id, writeback_id):
    from mino_nexus.platform.quality_access import project_actor
    with session_scope() as db:
        row = db.get(WorkflowSheetWriteback, writeback_id)
        if not row or (owner, workflow_id, case_id) != (row.owner_user_id, row.workflow_id, row.case_id):
            raise ValueError('sheet_writeback_missing')
        project_actor(db, row.binding['project_id'])
        return _public(row), dict(row.binding)


def _update(writeback_id, *, confirmed, reason, after_send=False):
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        row = db.get(WorkflowSheetWriteback, writeback_id)
        if row.status != 'confirmed' and (confirmed or after_send):
            row.status = 'confirmed' if confirmed else 'unknown'
            row.reason_code = '' if confirmed else reason
            row.updated_at = now()
        return _public(row)


def reconcile(owner, workflow_id, case_id, writeback_id):
    row, binding = _load(owner, workflow_id, case_id, writeback_id)
    if row['status'] == 'confirmed':
        return row
    try:
        if _observe(binding):
            return _update(writeback_id, confirmed=True, reason='')
        return {**row, 'reason_code': 'sheet_writeback_not_confirmed_read_only'}
    except SheetReadError as exc:
        return {**row, 'reason_code': str(exc)}


def recover(owner, workflow_id, case_id, writeback_id=''):
    if writeback_id:
        return reconcile(owner, workflow_id, case_id, writeback_id)
    from mino_nexus.platform.quality_access import project_actor
    with session_scope() as db:
        rows = db.query(WorkflowSheetWriteback).filter_by(owner_user_id=owner, workflow_id=workflow_id,
               case_id=case_id).order_by(WorkflowSheetWriteback.updated_at.desc()).limit(10).all()
        for project_id in {r.binding['project_id'] for r in rows}:
            project_actor(db, project_id)
        return {'items': [_public(r) for r in rows],
                'status': 'found' if rows else 'not_recorded'}


def apply(owner, workflow_id, case_id, body):
    binding = _candidate_row(owner, workflow_id, case_id, body)
    ident = receipt_identity(owner, workflow_id, case_id, binding['source_read_id'], binding['receipt_set_hash'])
    slot = digest({k: binding[k] for k in ('spreadsheet_token', 'sheet_id', 'row')})
    with session_scope() as db:
        row = db.get(WorkflowSheetWriteback, ident)
        if row and row.binding != binding:
            raise ValueError('sheet_writeback_parameters_conflict')
        existing = row is not None
    if existing:
        return reconcile(owner, workflow_id, case_id, ident)

    read_started_at = now()
    try:
        observed, previous_value = _inspect(binding)
    except SheetReadError as exc:
        return {'workflow_id': workflow_id, 'case_id': case_id, 'status': 'blocked', 'reason_code': str(exc)}
    existing = False
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        row = db.get(WorkflowSheetWriteback, ident)
        if row:
            if row.binding != binding:
                raise ValueError('sheet_writeback_parameters_conflict')
            existing = True
        else:
            _current_source(db, owner, binding['source_read_id'])
            prior = db.query(WorkflowSheetWriteback).filter(
                WorkflowSheetWriteback.slot == slot,
                WorkflowSheetWriteback.status.in_(['writing', 'unknown'])).first()
            if prior:
                return {'status': 'blocked', 'reason_code': 'sheet_previous_write_unresolved',
                        **({'writeback_id': prior.id} if prior.owner_user_id == owner
                           and prior.workflow_id == workflow_id and prior.case_id == case_id else {})}
            known = db.query(WorkflowSheetWriteback).filter_by(slot=slot, status='confirmed').order_by(
                WorkflowSheetWriteback.updated_at.desc()).limit(10).all()
            if known and known[0].updated_at >= read_started_at:
                return {'status': 'blocked', 'reason_code': 'sheet_changed_during_preflight'}
            if not observed and previous_value not in (None, ''):
                if not any(r.binding['text'] == previous_value and r.binding['result_cell'] == binding['result_cell']
                           and r.owner_user_id == owner and r.case_id == case_id for r in known):
                    return {'status': 'blocked', 'reason_code': 'sheet_result_cell_contains_unmanaged_value'}
            row = WorkflowSheetWriteback(id=ident, slot=slot, owner_user_id=owner, workflow_id=workflow_id,
                                         case_id=case_id, status='confirmed' if observed else 'writing',
                                         binding=binding, reason_code='', updated_at=now())
            db.add(row)
        if row.status == 'confirmed':
            return _public(row)
    if existing:
        return reconcile(owner, workflow_id, case_id, ident)
    try:
        _send(binding)
        confirmed = _observe(binding)
        return _update(ident, confirmed=confirmed, reason='sheet_writeback_not_confirmed', after_send=True)
    except SheetReadError as exc:
        # Even a transport error can follow a committed remote write.
        return _update(ident, confirmed=False, reason=str(exc), after_send=True)
