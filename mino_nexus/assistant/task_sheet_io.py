"""Feishu task columns, using the existing authenticated Scout CLI bridge."""
import re

from mino_nexus.assistant.workflow_sheet_writeback import SheetReadError, _cli, _col, _letters, _read


def bounds(value, sheet_id):
    value = str(value or '').replace('$', '')
    if '!' in value:
        tab, value = value.rsplit('!', 1)
        if tab.strip("'") != sheet_id:
            raise SheetReadError('sheet_read_identity_mismatch')
    match = re.fullmatch(r'([A-Z]{1,3})([1-9][0-9]*):([A-Z]{1,3})([1-9][0-9]*)', value)
    if not match:
        raise SheetReadError('sheet_range_missing')
    left, top, right, bottom = _col(match[1]), int(match[2]), _col(match[3]), int(match[4])
    if left > right or top > bottom:
        raise SheetReadError('sheet_range_invalid')
    return left, top, right, bottom


def table(binding):
    payload = _cli(binding, '+table-get', {'sheet-id': binding['sheet_id'], 'max-chars': 500000, 'no-header': True, 'format': 'json'})
    if not isinstance(payload, dict) or payload.get('truncated') or payload.get('has_more') or payload.get('complete') is False:
        raise SheetReadError('sheet_read_incomplete')
    sheets = payload.get('sheets')
    if not isinstance(sheets, list) or len(sheets) != 1:
        raise SheetReadError('sheet_read_identity_mismatch')
    sheet = sheets[0]
    if sheet.get('truncated') or sheet.get('has_more') or sheet.get('complete') is False:
        raise SheetReadError('sheet_read_incomplete')
    ident = sheet.get('sheet_id') or sheet.get('sheetId') or sheet.get('reference_id') or sheet.get('id')
    if ident is not None and ident != binding['sheet_id']:
        raise SheetReadError('sheet_read_identity_mismatch')
    area = bounds(sheet.get('actual_range') or sheet.get('range'), binding['sheet_id'])
    columns = sheet.get('columns')
    rows = sheet.get('data', sheet.get('rows'))
    if not isinstance(columns, list) or not isinstance(rows, list):
        raise SheetReadError('sheet_read_incomplete')
    header = [c.get('name') if isinstance(c, dict) else c for c in columns]
    # --no-header retains literal row-one values rather than normalized column names.
    values = rows
    left, top, right, bottom = area
    if len(header) != right - left + 1 or len(values) != bottom - top + 1 or any(not isinstance(r, list) or len(r) != len(header) for r in values):
        raise SheetReadError('sheet_read_incomplete')
    return area, values


def header_plan(binding):
    area, values = table(binding)
    left, top, right, bottom = area
    header_row = binding['header_row']
    if not top <= header_row <= bottom:
        raise SheetReadError('sheet_header_missing')
    if binding['header_text'] in values[header_row - top]:
        raise SheetReadError('sheet_task_header_unmanaged')
    if right >= 18278:
        raise SheetReadError('sheet_column_limit')
    for item in binding['rows'].values():
        for coordinate, expected in item['cells'].items():
            match = re.fullmatch(r'([A-Z]+)([0-9]+)', coordinate)
            column_index, row_index = _col(match[1]), int(match[2])
            if not left <= column_index <= right or not top <= row_index <= bottom:
                raise SheetReadError('sheet_source_row_changed')
            value = values[row_index - top][column_index - left]
            if str(value if value is not None else '') != expected:
                raise SheetReadError('sheet_source_row_changed')
    column = _letters(right + 1)
    return {**binding, 'column': column, 'header_cell': column + str(header_row), 'prior_right': right}


def header_observed(binding):
    area, values = table(binding)
    left, top, right, bottom = area
    row, column = binding['header_row'], _col(binding['column'])
    if not top <= row <= bottom or not left <= column <= right:
        return False
    matches = [left + i for i, value in enumerate(values[row - top]) if value == binding['header_text']]
    return matches == [column]


def verify_header_position(binding):
    area, _ = table(binding)
    if area[2] != binding['prior_right']:
        raise SheetReadError('sheet_changed_during_preflight')


def write_header(binding):
    # Insertion and header assignment are separately committed remote operations.
    _cli(binding, '+dim-insert', {'sheet-id': binding['sheet_id'], 'position': binding['column'], 'count': 1, 'yes': True}, write=True)
    _cli(binding, '+cells-set', {'sheet-id': binding['sheet_id'], 'range': binding['header_cell'],
                               'cells': [[{'value': binding['header_text']}]], 'yes': True}, write=True)


def inspect_result(binding):
    source = binding['rows'][binding['case_id']]['cells']
    coordinates = [binding['header_cell'], *source, binding['result_cell']]
    cells = _read(binding, [c + ':' + c for c in coordinates])
    header, cell = cells[0], cells[-1]
    if header.get('formula') or header.get('value') != binding['header_text']:
        raise SheetReadError('sheet_task_header_changed')
    for expected, original in zip(source.values(), cells[1:-1]):
        if original.get('formula') or str(original.get('value') if original.get('value') is not None else '') != expected:
            raise SheetReadError('sheet_source_row_changed')
    if cell.get('formula'):
        raise SheetReadError('sheet_result_formula_present')
    style = cell.get('cell_styles') or cell.get('style') or {}
    matched = cell.get('value') == binding['text'] and isinstance(style, dict) and str(style.get('background_color') or '').upper() == binding['color'] and style.get('word_wrap') in {'auto-wrap', 'WRAP', 'wrap', 2}
    return matched, cell.get('value')


def write_result(binding):
    _cli(binding, '+batch-update', {'yes': True, 'operations': [
        {'shortcut': '+cells-set', 'input': {'sheet_id': binding['sheet_id'], 'range': binding['result_cell'], 'cells': [[{'value': binding['text']}]]}},
        {'shortcut': '+cells-set-style', 'input': {'sheet_id': binding['sheet_id'], 'range': binding['result_cell'],
          'background_color': binding['color'], 'word_wrap': 'auto-wrap', 'vertical_alignment': 'top', 'number_format': '@'}},
    ]}, write=True)
