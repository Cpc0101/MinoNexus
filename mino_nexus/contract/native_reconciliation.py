"""Pure identity bridge for retained, pre-native spreadsheet write receipts."""
from mino_nexus.core.stable_digest import digest


def reconciled(state, request_id):
    return any(r.get('reconciles_request_id') == request_id and r['status'] == 'verified'
               for r in state.get('native_writes', {}).values())


def legacy_context(request_id, binding, configuration):
    required = {'case_id', 'receipt_set_hash', 'verdict', 'result_cell', 'text', 'source_read_id'}
    if not required <= set(binding) or binding['verdict'] not in {'passed', 'failed'}:
        raise ValueError('native_legacy_write_identity_incomplete')
    native = configuration.get('native') or {}
    source_ref = native.get('reference') or f"{configuration.get('spreadsheet_token', '')}#{configuration.get('sheet_id', '')}!{configuration.get('range', '')}"
    expected = {'cell': binding['result_cell'], 'value': binding['text']}
    return {'case_id': binding['case_id'], 'provider': native.get('provider') or 'lark',
            'source_ref': source_ref, 'receipt_set_hash': binding['receipt_set_hash'], 'verdict': binding['verdict'],
            'operation': 'update', 'write_reference': request_id, 'expected_hash': digest(expected),
            'expected_readback': expected, 'reconciles_request_id': request_id,
            'source_read_id': binding['source_read_id'], 'read_only': True}
