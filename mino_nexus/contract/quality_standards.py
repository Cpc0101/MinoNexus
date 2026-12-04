"""Executable, user-editable tailoring profiles; not a claim of standards conformance."""
from copy import deepcopy
import json
from mino_nexus.core.stable_digest import digest

KINDS = {'case', 'defect'}
OPERATIONS = {'create', 'update', 'archive', 'restore', 'close', 'reopen'}
REFERENCES = {
    'ieee-829-1998': ('IEEE 829-1998', 'https://standards.ieee.org/standard/829-1998.html'),
    'ieee-829-2008': ('IEEE 829-2008', 'https://standards.ieee.org/standard/829-2008.html'),
    'iso-29119-3-2021': ('ISO/IEC/IEEE 29119-3:2021', 'https://www.iso.org/standard/79429.html'),
    'ieee-1044-2009': ('IEEE 1044-2009', 'https://standards.ieee.org/standard/1044-2009.html'),
    'istqb': ('ISTQB CTFL', 'https://istqb.org/certifications/certified-tester-foundation-level/'),
}


def presets():
    result = []
    tailoring = {
        'case': {
            'minimal': ([], False, 'Title, actions and observable expectations only.'),
            'ieee-829-1998': (['preconditions', 'data', 'environment', 'source_refs', 'inputs', 'outputs', 'procedure_refs'], True,
                'Local document-oriented tailoring: identify inputs, outputs and procedure references. This is not a transcription of IEEE 829-1998.'),
            'ieee-829-2008': (['preconditions', 'data', 'environment', 'source_refs', 'test_level', 'risk_refs', 'completion_criteria'], True,
                'Local level/risk-oriented tailoring: record test level, risk references and completion criteria. This is not a transcription of IEEE 829-2008.'),
            'iso-29119-3-2021': (['preconditions', 'data', 'environment', 'source_refs', 'objective', 'coverage_refs', 'procedure_refs'], True,
                'Local traceability-oriented tailoring: connect objective, coverage references and executable procedures. This is not a transcription of ISO/IEC/IEEE 29119-3:2021.'),
            'istqb': (['preconditions', 'data', 'environment', 'source_refs', 'technique', 'priority'], False,
                'Local technique-oriented tailoring: explain the chosen test technique and priority. ISTQB is a certification/syllabus reference, not a document-format standard.'),
        },
        'defect': {
            'minimal': ([], False, 'Record the observed difference and its original evidence.'),
            'ieee-1044-2009': (['environment', 'severity', 'classification', 'discovery_phase', 'impact'], False,
                'Local anomaly-classification tailoring: record discovery phase, classification and impact. This is not a transcription of IEEE 1044-2009.'),
            'istqb': (['environment', 'severity', 'priority', 'source_refs'], False,
                'Local defect-report tailoring: distinguish severity from priority and retain source traceability. ISTQB is a certification/syllabus reference, not a document-format standard.'),
        },
    }
    lists = {'evidence', 'source_refs', 'procedure_refs', 'risk_refs', 'coverage_refs'}
    for kind, choices in tailoring.items():
        base = ['title', 'steps', 'expected'] if kind == 'case' else ['title', 'steps', 'expected', 'actual', 'evidence']
        for name, (extra, paired, instructions) in choices.items():
            required = base + extra
            result.append({'profile_id': f'{kind}:{name}', 'revision': 1, 'kind': kind,
                'name': f'{REFERENCES[name][0] if name in REFERENCES else "Minimal"} · {kind}',
                'reference': REFERENCES.get(name, ('', ''))[1], 'tailored': True,
                'rules': {'required': required, 'fields': {f: {'type': 'text' if f == 'title' else 'list' if f in lists else 'text_or_list'} for f in required},
                          'quality': {'paired_steps': paired, 'distinct_expected_actual': kind == 'defect'},
                          'operations': {op: {'reason_required': op != 'create', 'required': ['evidence'] if op == 'close' else []} for op in sorted(OPERATIONS)},
                          'instructions': instructions + ' Use source-grounded observable expectations. Missing business facts must be asked, never invented.'}})
    return result


def normalize_rules(value):
    if not isinstance(value, dict) or set(value) - {'required', 'fields', 'quality', 'operations', 'instructions', 'mapping'}:
        raise ValueError('standard_rules_invalid')
    if len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode()) > 64000:
        raise ValueError('standard_rules_too_large')
    rules = deepcopy(value)
    required = rules.setdefault('required', [])
    fields = rules.setdefault('fields', {})
    if not isinstance(required, list) or len(required) > 100 or any(not isinstance(f, str) for f in required) or len(set(required)) != len(required) or not isinstance(fields, dict) or len(fields) > 100:
        raise ValueError('standard_fields_invalid')
    for name in [*required, *fields]:
        if not isinstance(name, str) or not name.isidentifier() or len(name) > 80:
            raise ValueError('standard_field_invalid')
    for field in fields.values():
        if not isinstance(field, dict) or set(field) - {'type', 'enum', 'min_items', 'label'} or field.get('type', 'text_or_list') not in {'text', 'list', 'text_or_list', 'number', 'boolean'}:
            raise ValueError('standard_field_rule_invalid')
        if 'enum' in field and (not isinstance(field['enum'], list) or not field['enum'] or len(field['enum']) > 100 or any(type(v) not in (str, int, float, bool) for v in field['enum'])):
            raise ValueError('standard_enum_invalid')
        if 'min_items' in field and (type(field['min_items']) is not int or not 0 <= field['min_items'] <= 1000):
            raise ValueError('standard_min_items_invalid')
    quality = rules.setdefault('quality', {})
    if not isinstance(quality, dict) or set(quality) - {'paired_steps', 'distinct_expected_actual'} or any(type(v) is not bool for v in quality.values()):
        raise ValueError('standard_quality_invalid')
    operations = rules.setdefault('operations', {})
    if not isinstance(operations, dict) or set(operations) - OPERATIONS:
        raise ValueError('standard_operations_invalid')
    for op in operations.values():
        if not isinstance(op, dict) or set(op) - {'reason_required', 'required'} or type(op.get('reason_required', False)) is not bool:
            raise ValueError('standard_operation_rule_invalid')
        if not isinstance(op.get('required', []), list) or any(not isinstance(f, str) or not f.isidentifier() for f in op.get('required', [])):
            raise ValueError('standard_operation_required_invalid')
    if not isinstance(rules.setdefault('instructions', ''), str) or len(rules['instructions']) > 16000:
        raise ValueError('standard_instructions_invalid')
    mapping = rules.setdefault('mapping', {})
    if not isinstance(mapping, dict) or set(mapping) - {'title', 'steps', 'expected', 'actual', 'preconditions', 'evidence', 'source_refs', 'environment', 'classification', 'severity', 'priority'} or any(not isinstance(v, str) or not v.isidentifier() for v in mapping.values()):
        raise ValueError('standard_mapping_invalid')
    return rules


def canonical_content(profile, content):
    result = deepcopy(content)
    for key, source in profile['rules'].get('mapping', {}).items():
        if source in content:
            result[key] = deepcopy(content[source])
    return result


def freeze(profile):
    value = {k: deepcopy(profile[k]) for k in ('profile_id', 'revision', 'kind', 'name', 'reference', 'rules')}
    value['rules'] = normalize_rules(value['rules'])
    return {**value, 'hash': digest(value), 'tailored': True}


def validate(profile, content, operation='create', reason=''):
    if operation not in OPERATIONS or not isinstance(content, dict):
        raise ValueError('standard_content_invalid')
    if len(json.dumps(content, ensure_ascii=False, allow_nan=False).encode()) > 256000:
        raise ValueError('standard_content_too_large')
    rules = normalize_rules(profile['rules'])
    op = rules['operations'].get(operation, {})
    issues = []
    required = rules['required'] if operation in {'create', 'update', 'restore', 'close', 'reopen'} else []
    for name in dict.fromkeys([*required, *op.get('required', [])]):
        value = content.get(name)
        if value is None or isinstance(value, (str, list, dict)) and not value:
            issues.append({'field': name, 'code': 'required'})
        elif isinstance(value, str) and not value.strip():
            issues.append({'field': name, 'code': 'required'})
    for name, rule in rules['fields'].items():
        value = content.get(name)
        if value is None:
            continue
        kind = rule.get('type', 'text_or_list')
        good = {'text': isinstance(value, str), 'list': isinstance(value, list),
                'text_or_list': isinstance(value, (str, list)), 'number': type(value) in (int, float), 'boolean': type(value) is bool}[kind]
        if not good:
            issues.append({'field': name, 'code': 'type'})
        elif isinstance(value, list) and (any(not isinstance(v, str) or not v.strip() for v in value) or len(value) < rule.get('min_items', 0)):
            issues.append({'field': name, 'code': 'items'})
        if 'enum' in rule and value not in rule['enum']:
            issues.append({'field': name, 'code': 'enum'})
    normalized = canonical_content(profile, content)
    def items(value):
        return [v for v in value.splitlines() if v.strip()] if isinstance(value, str) else value
    steps, expected = items(normalized.get('steps')), items(normalized.get('expected'))
    if rules['quality'].get('paired_steps') and isinstance(steps, list) and isinstance(expected, list) and len(steps) != len(expected):
        issues.append({'field': 'expected', 'code': 'step_expectation_count'})
    if rules['quality'].get('distinct_expected_actual') and 'expected' in normalized and 'actual' in normalized and normalized['expected'] == normalized['actual']:
        issues.append({'field': 'actual', 'code': 'same_as_expected'})
    if op.get('reason_required') and not str(reason).strip():
        issues.append({'field': 'reason', 'code': 'required'})
    return {'valid': not issues, 'issues': issues, 'profile': {k: profile[k] for k in ('profile_id', 'revision', 'hash')}, 'semantic_review_required': True}


def case_content(raw, profile=None):
    canonical = {'title': raw.get('name') or raw.get('title') or '',
                 'steps': raw.get('steps') or raw.get('steps_raw') or '',
                 'expected': raw.get('expected') or raw.get('expected_raw') or '',
                 'preconditions': raw.get('precondition') or ''}
    original = deepcopy(raw.get('standard_fields') or {})
    content = original or canonical
    if profile and original:
        projected = canonical_content(profile, content)
        def items(value):
            return [line.strip() for line in value.splitlines() if line.strip()] if isinstance(value, str) else value
        for key, current in canonical.items():
            value = projected.get(key, current)
            if not isinstance(value, (str, list)) or isinstance(value, list) and any(not isinstance(line, str) for line in value):
                raise ValueError('standard_case_canonical_mapping_required')
            if key == 'preconditions' and isinstance(value, list):
                value = '\n'.join(value)
            if key in {'steps', 'expected'}:
                if items(value) != items(current):
                    raise ValueError('standard_case_content_conflict:' + key)
                text = raw.get(key + '_raw') or ''
                if text:
                    renderings = (value,) if isinstance(value, str) else (
                        '\n'.join(value), '\n'.join(f'{i}. {line}' for i, line in enumerate(value, 1)))
                    if text not in renderings:
                        raise ValueError('standard_case_content_conflict:' + key + '_raw')
            elif value != current:
                raise ValueError('standard_case_content_conflict:' + key)
    return content
