"""Verify the evidence index against an immutable execution admission."""
from mino_nexus.core.protocol import execution_digest, expectation_obligations, validate_case_execution_contract


def bound(case, doc):
    try:
        contract = validate_case_execution_contract(case.get('execution_contract'))
        if not contract:
            return False
        evidence = case.get('execution_evidence') or {}
        report = case.get('test_report') or {}
        target = contract['target']
        if (evidence.get('contract') != 'case_evidence.v1'
                or evidence.get('contract_hash') != execution_digest(contract)
                or case.get('contract_hash') != execution_digest(contract)
                or evidence.get('source_text_hash') != contract['source_text_hash']
                or case.get('source_text_hash') != contract['source_text_hash']
                or evidence.get('script_commit') != contract['script_commit']
                or (case.get('revision') or doc.get('revision')) != contract['script_commit']
                or target['sn'] != case.get('sn') or target['app_id'] != doc.get('app_id')
                or target['environment'] != doc.get('env_profile') or target['platform'] != case.get('platform')
                or contract['inputs_hash'] != execution_digest(case.get('inputs') or {})):
            return False
        context = report.get('context') or {}
        for key, expected in {'task_id': doc.get('task_id') or doc.get('run_id'), 'case_id': case.get('case_id'),
                'session_id': case.get('session_id'), 'attempt_id': case.get('attempt_id'),
                'revision': contract['script_commit'], 'source_hash': case.get('source_hash'),
                'contract_hash': execution_digest(contract), 'source_text_hash': contract['source_text_hash']}.items():
            if not expected or context.get(key) != expected:
                return False
        admission = evidence.get('admission') or {}
        if (admission.get('checker') != 'scout_static.v1' or admission.get('passed') is not True
                or not isinstance(admission.get('scope_hash'), str) or len(admission['scope_hash']) != 64):
            return False
        obligations = expectation_obligations(contract['source_text']['expectations'])
        coverage = evidence.get('obligations') or {}
        required = {item['id'] for rows in obligations.values() for item in rows}
        if coverage.get('expected') != len(required) or not isinstance(coverage.get('missing'), list) or not set(coverage['missing']) <= required:
            return False
        atoms = evidence.get('atom_counts') or {}
        if (any(type(atoms.get(k)) is not int or atoms[k] < 0 for k in ('total', 'pass', 'fail', 'unknown', 'not_run'))
                or atoms['total'] != len(required) or atoms['total'] != sum(atoms[k] for k in ('pass', 'fail', 'unknown', 'not_run'))):
            return False
        for row in report.get('items', []):
            expected_parts = {p['id'] for p in obligations.get(row.get('source_ref'), [])}
            parts = row.get('obligations') or []
            if not expected_parts or len(parts) != len(expected_parts) or {p['id'] for p in parts} != expected_parts:
                return False
        counts = report.get('counts') or {}
        if counts.get('total') != len(obligations):
            return False
        if not report.get('items_truncated') and {row['source_ref'] for row in report.get('items', [])} != set(obligations):
            return False
        knowledge = evidence.get('knowledge') or {}
        if knowledge.get('required_refs') != contract['knowledge']['required_refs'] or not isinstance(knowledge.get('used_refs'), list):
            return False
        refs = {r['revision_id'] for r in contract['knowledge']['items']}
        if not set(knowledge['used_refs']) <= refs:
            return False
        if evidence.get('tested_build', '') != (case.get('tested_build') or ''):
            return False
        if target['build']:
            actual = evidence.get('tested_build') or ''
            if not (actual == target['build'] or actual.startswith(target['build'] + ' ') or actual.startswith(target['build'] + '(')):
                return False
        return True
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def passed(case, doc):
    if not bound(case, doc) or case.get('case_body_started') is not True:
        return False
    evidence = case['execution_evidence']
    counts = case['test_report'].get('counts') or {}
    if (counts.get('pass') != counts.get('total') or counts.get('unknown') != 0
            or counts.get('not_run') != 0 or counts.get('fail') != 0):
        return False
    if (evidence['obligations']['missing'] or case.get('accepted_differences')
            or evidence['atom_counts']['pass'] != evidence['atom_counts']['total']):
        return False
    if not set(evidence['knowledge']['required_refs']) <= set(evidence['knowledge']['used_refs']):
        return False
    return all(row.get('observation_id') and row.get('obligations') and all(p.get('status') == 'pass' for p in row['obligations'])
               for row in case['test_report'].get('items', []))


def judged(case, doc):
    counts = (case.get('test_report') or {}).get('counts') or {}
    return bool(bound(case, doc) and case.get('record_source') == 'scout' and case.get('sealed') is True
                and case.get('case_body_started') is True and case.get('started_at') and counts.get('total', 0) > 0
                and (case['execution_evidence']['atom_counts']['unknown'] == 0
                     and case['execution_evidence']['atom_counts']['not_run'] == 0)
                and counts.get('unknown') == 0 and counts.get('not_run') == 0
                and counts.get('pass', 0) + counts.get('fail', 0) == counts['total']
                and all(row.get('observation_id') and all(p.get('status') in {'pass', 'fail'} for p in row.get('obligations', []))
                        for row in (case.get('test_report') or {}).get('items', [])))
