"""Finite public capability metadata; configured values are not schema data."""
import json
import math

OTP_FIELDS = frozenset({'to_address', 'since_ts', 'deadline_ts', 'from_allowlist', 'subject_contains',
                        'poll_interval_ms', 'max_wait_ms'})
SCHEMA_NUMBERS = frozenset({'minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum',
                            'minLength', 'maxLength', 'minItems', 'maxItems', 'default'})


def _schema(raw, depth=0):
    if not isinstance(raw, dict) or depth > 4:
        raise ValueError('plugin_schema_invalid')
    result = {}
    for key, value in raw.items():
        if key == 'type' and value in ('object', 'array', 'string', 'number', 'integer', 'boolean'):
            result[key] = value
        elif key == 'additionalProperties' and type(value) is bool:
            result[key] = value
        elif key in SCHEMA_NUMBERS and type(value) in (int, float) and math.isfinite(value):
            result[key] = value
        elif key == 'properties' and isinstance(value, dict) and set(value) <= OTP_FIELDS:
            result[key] = {name: _schema(rule, depth + 1) for name, rule in value.items()}
        elif key == 'items':
            result[key] = _schema(value, depth + 1)
        elif key == 'required' and isinstance(value, list) and all(v in OTP_FIELDS for v in value):
            result[key] = list(value)
        else:
            raise ValueError('plugin_schema_invalid')
    if 'type' not in result:
        raise ValueError('plugin_schema_invalid')
    return result


def public_capabilities(kind, plugin_id, raw):
    if kind != 'mail' or plugin_id != 'gmail' or not isinstance(raw, list) or len(raw) > 16:
        return None
    try:
        if len(json.dumps(raw, allow_nan=False).encode()) > 16384:
            return None
        result = []
        for row in raw:
            if not isinstance(row, dict) or row.get('id') != 'plugin.gmail.fetch_otp':
                return None
            item = {'id': row['id'], 'input_schema': _schema(row.get('input_schema')),
                    'semantics': 'OTP extraction only; filters are selection constraints, not mail-content assertion evidence'}
            for key, allowed in (
                ('execution_required', OTP_FIELDS),
                ('permissions', {'node_owner', 'configured_imap_readonly'}),
                ('result_fields', {'code', 'source', 'otp_diagnostics'}),
                ('unsupported', {'list', 'search', 'read_message', 'mail_content_assertion'})):
                values = row.get(key, [])
                if not isinstance(values, list) or any(not isinstance(v, str) or v not in allowed for v in values):
                    return None
                item[key] = list(values)
            result.append(item)
        return result
    except (TypeError, ValueError, RecursionError):
        return None
