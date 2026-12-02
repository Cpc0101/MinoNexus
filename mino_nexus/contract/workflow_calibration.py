"""Source-linked calibration in the existing workflow ledger; never a verdict."""
from copy import deepcopy
import hashlib
import json

DIMENSIONS = ('app_id', 'platform', 'environment', 'surface', 'build', 'role', 'tenant', 'locale', 'feature_flags_hash', 'inputs_hash')
KINDS = {'path_mapping', 'business_mismatch', 'source_conflict', 'environment', 'automation', 'approved_exception'}
STATUSES = {'open', 'candidate', 'verified', 'blocked', 'invalidated', 'approved'}


def scope(raw):
    if not isinstance(raw, dict) or set(raw) != {'path_id', 'uncertainty', *DIMENSIONS}:
        raise ValueError('investigation_scope_invalid')
    if any(not isinstance(v, str) or (k != 'surface' and not v.strip()) or len(v) > 256 for k, v in raw.items()):
        raise ValueError('investigation_scope_incomplete')
    # Empty/unknown conditions cannot establish cross-case equivalence.
    if any(v.strip().lower() in {'unknown', 'unverified', '?'} for v in raw.values()):
        raise ValueError('investigation_scope_unverified')
    import re
    if any(not re.fullmatch(r'[0-9a-f]{64}', raw[k]) for k in ('feature_flags_hash', 'inputs_hash')):
        raise ValueError('investigation_scope_hash_invalid')
    return {k: raw[k].strip() for k in sorted(raw)}


def key(raw):
    return hashlib.sha256(json.dumps(scope(raw), sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def update(state, raw, now):
    from mino_nexus.contract.agent_workflow import text, facts, unit_list
    allowed = {'calibration_id', 'request_id', 'expected_revision', 'unit', 'source_ref',
               'kind', 'status', 'scope', 'expected', 'actual', 'evidence', 'receipt_id',
               'mapping', 'approval_reference', 'expires_at', 'affected_units', 'dependencies'}
    if not isinstance(raw, dict) or set(raw) - allowed:
        raise ValueError('workflow_calibration_invalid')
    ident = text(raw.get('calibration_id'), 'calibration_id', 128)
    request = text(raw.get('request_id'), 'request_id', 128)
    revision = raw.get('expected_revision')
    if type(revision) is not int or revision < 0:
        raise ValueError('workflow_calibration_revision_invalid')
    unit = text(raw.get('unit'), 'unit', 128)
    ref = text(raw.get('source_ref'), 'source_ref', 128)
    if unit not in state.get('expected_units', []):
        raise ValueError('workflow_calibration_unit_invalid')
    atoms = state.get('obligation_index', {}).get(unit, [])
    anchors = {p['source_ref'] for p in atoms}
    if ref not in anchors:
        raise ValueError('workflow_calibration_source_ref_invalid')
    expected_text = text(raw.get('expected'), 'expected')
    source_texts = [p['text'] for p in atoms if p['source_ref'] == ref]
    if expected_text not in source_texts and expected_text != '\n'.join(source_texts):
        raise ValueError('workflow_calibration_expected_mismatch')
    context = scope(raw.get('scope'))
    if not any(unit in t['case_ids'] and all(context[k] == t[k] for k in DIMENSIONS[:5])
               for t in state.get('target_matrix', [])):
        raise ValueError('workflow_calibration_target_mismatch')
    kind, status = raw.get('kind'), raw.get('status')
    if kind not in KINDS or status not in STATUSES:
        raise ValueError('workflow_calibration_status_invalid')
    evidence = facts(raw.get('evidence', []))
    mapping = raw.get('mapping', {})
    if not isinstance(mapping, dict) or set(mapping) - {'control', 'flow', 'script_commit', 'constraints'}:
        raise ValueError('workflow_calibration_mapping_invalid')
    mapping = {k: text(v, 'mapping.' + k, 2000) for k, v in mapping.items()}
    if kind == 'path_mapping' and status in {'candidate', 'verified'} and not {'control', 'flow', 'script_commit', 'constraints'} <= set(mapping):
        raise ValueError('workflow_calibration_mapping_required')
    affected = unit_list(raw.get('affected_units', [unit]), 'affected_units')
    if unit not in affected or not set(affected) <= set(state['expected_units']):
        raise ValueError('workflow_calibration_affected_units_invalid')
    payload = {'unit': unit, 'source_ref': ref, 'kind': kind, 'status': status,
               'scope': context, 'scope_hash': key(context),
               'source_content_hash': (state.get('source') or {}).get('content_hash', ''),
               'expected': expected_text,
               'actual': text(raw.get('actual'), 'actual'),
               'evidence': evidence, 'mapping': mapping, 'affected_units': affected,
               'receipt_id': text(raw.get('receipt_id', ''), 'receipt_id', 256, required=False),
               'approval_reference': text(raw.get('approval_reference', ''), 'approval_reference', required=False),
               'expires_at': text(raw.get('expires_at', ''), 'expires_at', 80, required=False)}
    payload['dependencies'] = dependencies(raw.get('dependencies', []))
    entries = state.setdefault('calibrations', [])
    previous = next((c for c in entries if c['calibration_id'] == ident), None)
    if previous:
        replay = next((h for h in previous['history'] if h['request_id'] == request), None)
        if replay:
            if {**replay['payload'], 'dependencies': replay['payload'].get('dependencies', [])} != payload:
                raise ValueError('workflow_calibration_request_conflict')
            return deepcopy(previous)
        if revision != previous['revision']:
            raise ValueError('workflow_calibration_revision_conflict')
        for field in ('unit', 'source_ref', 'kind', 'scope_hash', 'source_content_hash', 'expected', 'dependencies'):
            if payload[field] != previous.get(field, [] if field == 'dependencies' else None):
                raise ValueError('workflow_calibration_identity_locked')
        latest_review = next((r for r in reversed(previous.get('reviews', [])) if r['decision'] in {'approve_exception', 'reject', 'revoke'}), None)
        if latest_review and status != 'invalidated':
            raise ValueError('workflow_calibration_create_new_revision')
        if previous['status'] in {'verified', 'approved', 'invalidated'} and status != 'invalidated':
            raise ValueError('workflow_calibration_create_new_revision')
    elif revision != 0 or status not in {'open', 'candidate', 'blocked'}:
        raise ValueError('workflow_calibration_initial_status_invalid')
    if status in {'candidate', 'blocked', 'verified', 'approved'} and not evidence:
        raise ValueError('workflow_calibration_evidence_required')
    if status == 'verified' and previous and (previous.get('dependency_invalidated_at') or previous.get('origin_invalidated_at')):
        raise ValueError('calibration_requires_new_record')
    if status == 'verified' and any(state.get('calibration_dependencies', {}).get(dependency_key(d), d['content_hash']) != d['content_hash'] for d in payload['dependencies']):
        raise ValueError('calibration_dependency_changed')
    if status == 'verified':
        if kind != 'path_mapping':
            raise ValueError('workflow_calibration_not_path_mapping')
        receipts = state.get('execution_receipts', {}).get(unit, [])
        matches = [r for r in receipts if r.get('receipt_id') == payload['receipt_id']
                   and r.get('evidence_bound') and r.get('judged') and r.get('status') == 'passed'
                   and not r.get('resource_isolated') and not r.get('business_baseline_pending')
                   and r.get('script_commit') == mapping.get('script_commit')
                   and all(r.get('target', {}).get(k) == context[k] for k in DIMENSIONS[:5])
                   and r.get('inputs_hash') == context['inputs_hash']]
        proof = state.get('_calibration_proof') or {}
        if (not matches or payload['receipt_id'] not in evidence
                or proof.get('receipt_id') != payload['receipt_id']
                or proof.get('control') != mapping.get('control')
                or proof.get('source_ref') != ref
                or proof.get('scope_hash') != payload['scope_hash']):
            raise ValueError('workflow_calibration_requires_formal_receipt')
    if status == 'verified' and payload['expires_at']:
        from mino_nexus.contract.agent_workflow import _time
        if _time(payload['expires_at']) <= _time(now):
            raise ValueError('workflow_calibration_mapping_expired')
    if status == 'approved':
        if kind != 'approved_exception' or not payload['approval_reference'] or not payload['expires_at']:
            raise ValueError('workflow_calibration_approval_required')
        from mino_nexus.contract.agent_workflow import _time
        if _time(payload['expires_at']) <= _time(now):
            raise ValueError('workflow_calibration_approval_expired')
        # Approval is context for a new baseline, not authority to edit this one.
    if len(entries) >= 1000 and not previous or previous and len(previous['history']) >= 100:
        raise ValueError('workflow_calibration_limit')
    for dependency in payload['dependencies']:
        state.setdefault('calibration_dependencies', {}).setdefault(dependency_key(dependency), dependency['content_hash'])
    entry = {**payload, 'calibration_id': ident, 'revision': revision + 1, 'updated_at': now,
             'business_verified': False, 'auto_skip': False,
             'approval_verified': False, 'baseline_change_required': kind == 'approved_exception',
             'reviews': deepcopy(previous.get('reviews', [])) if previous else [],
             'reuse_origin': deepcopy(previous.get('reuse_origin')) if previous else None,
             'dependency_invalidated_at': previous.get('dependency_invalidated_at', '') if previous else '',
             'origin_invalidated_at': previous.get('origin_invalidated_at', '') if previous else '',
             'history': (deepcopy(previous['history']) if previous else []) +
                        [{'request_id': request, 'at': now, 'payload': payload}]}
    if previous:
        entries[entries.index(previous)] = entry
    else:
        entries.append(entry)
    return deepcopy(entry)


def probe_gate(state, attempt_scope, stage, evidence, now):
    from mino_nexus.contract.agent_workflow import _time
    digest = key(attempt_scope)
    attempts = [a for a in state.get('attempts', []) if a.get('investigation_scope_hash') == digest and a['stage'] == stage]
    active = next((a for a in attempts if not a['outcome']), None)
    if active:
        return {'allowed': False, 'reason': 'shared_investigation_in_progress',
                'attempt_id': active['attempt_id'], 'next': 'read_existing_attempt'}
    used = sum(max(0, _time(a.get('finished_at') or now) - _time(a['started_at'])) for a in attempts)
    if len(attempts) >= state['stage_budget'] or used >= state.get('stage_time_budget_sec', 1800):
        return {'allowed': False, 'reason': 'shared_investigation_budget_exhausted',
                'scope_hash': digest, 'used_sec': used, 'next': 'report_gap_continue_independent_units'}
    failed = [a for a in attempts if a['outcome'] in {'blocked', 'failed'}]
    if failed and not set(evidence) - set(failed[-1]['evidence']):
        return {'allowed': False, 'reason': 'shared_blocker_without_new_evidence',
                'attempt_id': failed[-1]['attempt_id'], 'scope_hash': digest,
                'next': 'reuse_diagnostic_not_verdict'}
    return None


def project(state, now=None):
    from mino_nexus.contract.agent_workflow import _time
    rows = deepcopy(state.get('calibrations', []))
    for row in rows:
        row.pop('history', None)
        row['applicable'] = False
        row['revalidation_reason'] = 'not_verified'
        reviewed = next((r for r in reversed(row.get('reviews', [])) if r['decision'] in {'approve_exception', 'reject', 'revoke'}), None)
        row['approval_verified'] = bool(row['status'] != 'invalidated'
            and row['source_content_hash'] == (state.get('source') or {}).get('content_hash')
            and reviewed and reviewed['decision'] == 'approve_exception'
            and reviewed.get('reviewed_content_hash') == review_hash(row) and now
            and _time(reviewed['expires_at']) > _time(now))
        if reviewed and reviewed['decision'] in {'reject', 'revoke'}:
            row['revalidation_reason'] = 'review_' + reviewed['decision']
            continue
        if row.get('dependency_invalidated_at') or row.get('origin_invalidated_at'):
            row['approval_verified'] = False
            row['revalidation_reason'] = 'dependency_changed' if row.get('dependency_invalidated_at') else 'origin_revoked'
            continue
        if any(state.get('calibration_dependencies', {}).get(dependency_key(d), d['content_hash']) != d['content_hash']
               for d in row.get('dependencies', [])):
            row['approval_verified'] = False
            row['revalidation_reason'] = 'dependency_changed'
            continue
        if row['status'] != 'verified':
            continue
        if row.get('expires_at') and now and _time(row['expires_at']) <= _time(now):
            row['revalidation_reason'] = 'expired'
            continue
        if row['source_content_hash'] != (state.get('source') or {}).get('content_hash'):
            row['revalidation_reason'] = 'source_changed'
            continue
        current = state.get('execution_receipts', {}).get(row['unit'], [])
        if not any(r.get('receipt_id') == row['receipt_id'] and r.get('evidence_bound')
                   and r.get('status') == 'passed' and not r.get('resource_isolated')
                   and not r.get('business_baseline_pending')
                   and r.get('script_commit') == row['mapping'].get('script_commit') for r in current):
            row['revalidation_reason'] = 'receipt_or_script_superseded'
            continue
        row['applicable'] = True
        row['revalidation_reason'] = ''
    return rows


def metrics(state, now):
    from mino_nexus.contract.agent_workflow import _time
    scoped = [a for a in state.get('attempts', []) if a.get('investigation_scope_hash')]
    groups = {}
    for attempt in scoped:
        groups.setdefault(attempt['investigation_scope_hash'], []).append(attempt)
    elapsed = sum(max(0, _time(a.get('finished_at') or now) - _time(a['started_at'])) for a in scoped) if now else None
    rows = project(state, now)
    samples = {}
    for row in rows:
        for review in row.get('reviews', []):
            if review['decision'] == 'assess_sample':
                samples[review['reference']] = review['classification']
    block_samples = [v for v in samples.values() if v in {'false_block', 'correct_block'}]
    defect_samples = [v for v in samples.values() if v in {'missed_defect', 'detected_defect'}]
    return {'scope': 'recorded_investigations_not_business_success',
            'scoped_attempts': len(scoped), 'distinct_uncertainties': len(groups),
            'cross_case_groups': sum(len({a['unit'] for a in g}) > 1 for g in groups.values()),
            'investigation_elapsed_sec': elapsed,
            'candidate_mappings': sum(c['kind'] == 'path_mapping' and c['status'] == 'candidate' for c in rows),
            'applicable_mappings': sum(c['applicable'] for c in rows),
            'invalidated_mappings': sum(c['status'] == 'invalidated' for c in rows),
            'product_differences': sum(c['kind'] == 'business_mismatch' for c in rows),
            'false_block_rate': block_samples.count('false_block') / len(block_samples) if block_samples else None,
            'missed_defect_rate': defect_samples.count('missed_defect') / len(defect_samples) if defect_samples else None,
            'reviewed_block_samples': len(block_samples), 'reviewed_defect_samples': len(defect_samples),
            'dependency_audit_truncated': bool(state.get('calibration_dependency_audit_truncated')),
            'rates_note': 'Requires reviewed comparison samples; unknown is not zero.'}



def dependencies(raw):
    import re
    if not isinstance(raw, list) or len(raw) > 32:
        raise ValueError('calibration_dependencies_invalid')
    result = []
    for row in raw:
        if (not isinstance(row, dict) or set(row) != {'kind', 'reference', 'content_hash'}
                or row['kind'] not in {'design', 'product', 'code', 'locator'}
                or not isinstance(row['reference'], str) or not row['reference'].strip()
                or len(row['reference']) > 2000 or not isinstance(row['content_hash'], str)
                or not re.fullmatch(r'[0-9a-f]{64}', row['content_hash'])):
            raise ValueError('calibration_dependencies_invalid')
        if any(dependency_key(d) == dependency_key(row) for d in result):
            raise ValueError('calibration_dependency_duplicate')
        result.append(deepcopy(row))
    return result


def dependency_key(row):
    return hashlib.sha256(json.dumps([row['kind'], row['reference']], separators=(',', ':')).encode()).hexdigest()


def change(state, raw, now, actor):
    from mino_nexus.contract.agent_workflow import text, facts
    if not isinstance(raw, dict) or set(raw) != {'request_id', 'dependency', 'expected_hash', 'evidence'}:
        raise ValueError('calibration_change_invalid')
    request = text(raw['request_id'], 'request_id', 128)
    dependency = dependencies([raw['dependency']])[0]
    evidence = facts(raw['evidence'])
    if not evidence:
        raise ValueError('calibration_change_evidence_required')
    ledger = state.setdefault('calibration_changes', [])
    previous = next((r for r in ledger if r['request_id'] == request), None)
    if previous:
        if previous['payload'] != raw or previous['actor'] != actor:
            raise ValueError('calibration_change_request_conflict')
        return deepcopy(previous)
    key = dependency_key(dependency)
    current = state.setdefault('calibration_dependencies', {}).get(key)
    if current is None or current != raw['expected_hash']:
        raise ValueError('calibration_change_revision_conflict')
    if len(ledger) >= 1000:
        raise ValueError('calibration_change_limit')
    impacted = sorted({u for row in state.get('calibrations', [])
                       if any(dependency_key(d) == key and d['content_hash'] != dependency['content_hash']
                              for d in row.get('dependencies', [])) for u in row['affected_units']})
    for row in state.get('calibrations', []):
        if any(dependency_key(d) == key and d['content_hash'] != dependency['content_hash'] for d in row.get('dependencies', [])):
            row['dependency_invalidated_at'] = now
    state['calibration_dependencies'][key] = dependency['content_hash']
    result = {'request_id': request, 'payload': deepcopy(raw), 'actor': actor, 'at': now,
              'affected_units': impacted, 'baseline_changed': False, 'auto_skip': False}
    ledger.append(result)
    return deepcopy(result)


def review(state, raw, now, actor):
    from mino_nexus.contract.agent_workflow import text, facts, _time
    allowed = {'calibration_id', 'request_id', 'expected_revision', 'decision', 'reason', 'reference',
               'evidence', 'expires_at', 'classification'}
    if not isinstance(raw, dict) or set(raw) - allowed:
        raise ValueError('calibration_review_invalid')
    ident = text(raw.get('calibration_id'), 'calibration_id', 128)
    request = text(raw.get('request_id'), 'request_id', 128)
    row = next((r for r in state.get('calibrations', []) if r['calibration_id'] == ident), None)
    if not row:
        raise ValueError('calibration_review_missing')
    reviews = row.setdefault('reviews', [])
    prior = next((r for r in reviews if r['request_id'] == request), None)
    if prior:
        if prior['payload'] != raw or prior['actor'] != actor:
            raise ValueError('calibration_review_request_conflict')
        return deepcopy(row)
    if type(raw.get('expected_revision')) is not int or raw['expected_revision'] != row['revision']:
        raise ValueError('calibration_review_revision_conflict')
    decision = raw.get('decision')
    if decision not in {'approve_exception', 'reject', 'revoke', 'assess_sample'}:
        raise ValueError('calibration_review_decision_invalid')
    reason = text(raw.get('reason'), 'reason')
    reference = text(raw.get('reference'), 'reference')
    evidence = facts(raw.get('evidence', []))
    if not evidence:
        raise ValueError('calibration_review_evidence_required')
    expires = text(raw.get('expires_at', ''), 'expires_at', 80, required=False)
    classification = raw.get('classification', '')
    if decision == 'approve_exception':
        if row['kind'] != 'approved_exception' or row['status'] == 'invalidated' or row.get('dependency_invalidated_at') or row.get('origin_invalidated_at'):
            raise ValueError('calibration_review_exception_required')
        if not expires or _time(expires) <= _time(now):
            raise ValueError('calibration_review_expiry_required')
    elif expires:
        raise ValueError('calibration_review_expiry_invalid')
    if decision == 'assess_sample':
        if classification not in {'false_block', 'correct_block', 'missed_defect', 'detected_defect'}:
            raise ValueError('calibration_review_sample_invalid')
        # One reference is one sample; conflicting assessments require a new
        # comparison reference instead of silently rewriting historical rates.
        for c in state.get('calibrations', []):
            for r in c.get('reviews', []):
                if r['decision'] == 'assess_sample' and r['reference'] == reference:
                    raise ValueError('calibration_review_sample_duplicate')
    elif classification:
        raise ValueError('calibration_review_sample_invalid')
    if len(reviews) >= 100:
        raise ValueError('calibration_review_limit')
    reviews.append({'request_id': request, 'decision': decision, 'reason': reason,
                    'reviewed_revision': row['revision'], 'reviewed_content_hash': review_hash(row),
                    'reference': reference, 'evidence': evidence, 'expires_at': expires,
                    'classification': classification, 'actor': actor, 'at': now, 'payload': deepcopy(raw)})
    row.update(revision=row['revision'] + 1, updated_at=now)
    return deepcopy(row)



def review_hash(row):
    fields = ('unit', 'source_ref', 'kind', 'scope_hash', 'source_content_hash', 'expected', 'actual',
              'evidence', 'receipt_id', 'mapping', 'dependencies', 'approval_reference', 'expires_at')
    return hashlib.sha256(json.dumps({k: row.get(k) for k in fields}, sort_keys=True,
                          separators=(',', ':')).encode()).hexdigest()
