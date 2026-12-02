"""Owner-scoped historical hints from workflow SQL, never transferable verdicts."""
from copy import deepcopy
from datetime import datetime, timezone

from mino_nexus.contract.workflow_calibration import project, scope, update
from mino_nexus.models.agent_workflow import AgentWorkflow


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _refresh(state, owner):
    from mino_nexus.casework import run_store
    from mino_nexus.contract.workflow_receipts import reduce_receipts
    from mino_nexus.platform.identity import execution_user
    state = deepcopy(state)
    with execution_user(owner):
        tasks = {tid: run_store.get(tid) for tid in state.get('task_contexts', {})}
    _, state['execution_receipts'] = reduce_receipts(state, tasks, owner=owner)
    return state


def hints(destination, source, *, unit, target, now, context=None):
    atoms = destination.get('obligation_index', {}).get(unit, [])
    expected = {a['text'] for a in atoms}
    for source_ref in {a['source_ref'] for a in atoms}:
        expected.add('\n'.join(a['text'] for a in atoms if a['source_ref'] == source_ref))
    result = []
    for row in project(source, now):
        if (not row['applicable'] or row['kind'] != 'path_mapping' or row['expected'] not in expected
                or any(row['scope'].get(k) != target.get(k) for k in ('app_id', 'platform', 'environment', 'surface', 'build'))
                or context is not None and row['scope'] != context):
            continue
        result.append({**row, 'classification': 'historical_mapping_requires_current_verification',
                       'applicable': False, 'revalidation_reason': 'different_workflow_current_readback_required',
                       'origin': {'workflow_id': source['workflow_id'], 'calibration_id': row['calibration_id'],
                                  'revision': row['revision'], 'source_content_hash': row['source_content_hash'],
                                  'receipt_id': row['receipt_id']}})
    return result


def candidates(db, state, owner, *, unit, target, context=None, offset=0, limit=20):
    if unit not in state.get('expected_units', []):
        raise ValueError('calibration_reuse_unit_invalid')
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError('calibration_reuse_page_invalid')
    if not any(unit in t['case_ids'] and all(target.get(k) == t.get(k) for k in ('app_id', 'platform', 'environment', 'surface', 'build'))
               for t in state.get('target_matrix', [])):
        raise ValueError('calibration_reuse_target_mismatch')
    if context is not None:
        context = scope(context)
        if any(context[k] != target[k] for k in ('app_id', 'platform', 'environment', 'surface', 'build')):
            raise ValueError('calibration_reuse_target_mismatch')
    from sqlalchemy import text as sql
    query = db.query(AgentWorkflow).filter(AgentWorkflow.owner_user_id == owner,
        AgentWorkflow.workflow_id != state['workflow_id'],
        AgentWorkflow.state['project_id'].as_string() == state['project_id'],
        sql("EXISTS (SELECT 1 FROM json_each(agent_workflows.state, '$.calibrations') c WHERE json_extract(c.value, '$.status') = 'verified' AND json_extract(c.value, '$.kind') = 'path_mapping')"))
    # Workflow ID order is stable across heartbeats. Page by scanned workflows,
    # not the filtered hints; an empty page can still have a continuation.
    rows = query.order_by(AgentWorkflow.workflow_id).offset(offset).limit(limit + 1).all()
    items, now = [], timestamp()
    for row in rows[:limit]:
        preview = hints(state, row.state, unit=unit, target=target, now=now, context=context)
        if not preview:
            continue
        current = _refresh(row.state, owner)
        refresh_dependencies(db, current, owner, now)
        items.extend(hints(state, current, unit=unit, target=target, now=now, context=context))
    import json
    preview = []
    for item in items:
        hint = {k: deepcopy(item[k]) for k in ('calibration_id', 'unit', 'source_ref', 'revision', 'kind', 'status',
                    'expected', 'actual', 'scope', 'mapping', 'origin', 'classification', 'applicable', 'revalidation_reason')}
        hint.update(evidence=item['evidence'][:4], evidence_complete=len(item['evidence']) <= 4,
                    affected_units=[unit], auto_skip=False, business_verified=False)
        if len(preview) >= 50 or len(json.dumps(preview + [hint], ensure_ascii=False).encode()) > 100000:
            break
        preview.append(hint)
    return {'items': preview, 'complete': len(rows) <= limit and len(preview) == len(items),
            'items_truncated': len(preview) != len(items), 'offset': offset,
            'next_offset': offset + min(limit, len(rows)) if len(rows) > limit else None,
            'reuse_policy': 'candidate_only_no_verdict_transfer', 'as_of': now}


def reuse(db, state, owner, raw, now):
    allowed = {'source_workflow_id', 'source_calibration_id', 'source_revision', 'calibration_id',
               'request_id', 'unit', 'source_ref', 'scope'}
    if not isinstance(raw, dict) or set(raw) != allowed:
        raise ValueError('calibration_reuse_invalid')
    from mino_nexus.contract.agent_workflow import text
    ident = text(raw['source_workflow_id'], 'source_workflow_id', 128)
    request = text(raw['request_id'], 'request_id', 128)
    prior = next((r for r in state.get('calibrations', [])
                  if r['calibration_id'] == raw['calibration_id']), None)
    if prior and (prior.get('reuse_origin') or {}).get('request_id') == request:
        if prior['reuse_origin']['payload'] != raw:
            raise ValueError('calibration_reuse_request_conflict')
        return deepcopy(prior)
    if prior:
        raise ValueError('calibration_reuse_destination_exists')
    source_row = db.get(AgentWorkflow, (owner, ident))
    if not source_row or ident == state['workflow_id'] or source_row.state.get('project_id') != state.get('project_id'):
        raise ValueError('calibration_reuse_source_missing')
    context = scope(raw['scope'])
    current = _refresh(source_row.state, owner)
    refresh_dependencies(db, current, owner, now)
    matches = hints(state, current, unit=raw['unit'], target=context, now=now, context=context)
    source = next((r for r in matches if r['calibration_id'] == raw['source_calibration_id']), None)
    if not source or type(raw['source_revision']) is not int or source['revision'] != raw['source_revision']:
        raise ValueError('calibration_reuse_source_stale')
    data = {k: deepcopy(source[k]) for k in ('scope', 'expected', 'actual', 'mapping')}
    data['dependencies'] = deepcopy(source.get('dependencies', []))
    data.update(calibration_id=raw['calibration_id'], request_id=request, expected_revision=0,
                unit=raw['unit'], source_ref=raw['source_ref'], kind='path_mapping', status='candidate',
                evidence=[source['receipt_id']], affected_units=[raw['unit']])
    update(state, data, now)
    row = state['calibrations'][-1]
    row['reuse_origin'] = {**source['origin'], 'request_id': request, 'payload': deepcopy(raw)}
    return deepcopy(row)



def propagate_change(db, state, owner, result):
    """Invalidate matching dependency hints in the same owner's project transaction."""
    from mino_nexus.contract.workflow_calibration import change, dependency_key
    payload = result['payload']
    key = dependency_key(payload['dependency'])
    workflows = db.query(AgentWorkflow).filter(AgentWorkflow.owner_user_id == owner,
        AgentWorkflow.workflow_id != state['workflow_id'],
        AgentWorkflow.state['project_id'].as_string() == state['project_id']).yield_per(20)
    for row in workflows:
        old_hash = row.state.get('calibration_dependencies', {}).get(key)
        if old_hash is None or old_hash == payload['dependency']['content_hash']:
            continue
        copied = deepcopy(row.state)
        forwarded = {**deepcopy(payload), 'expected_hash': old_hash,
                     'request_id': 'dependency:' + __import__('hashlib').sha256(
                         (state['workflow_id'] + ':' + payload['request_id']).encode()).hexdigest()}
        change(copied, forwarded, result['at'], owner)
        row.state, row.revision, row.updated_at = copied, row.revision + 1, result['at']



def propagate_review(db, state, owner, reviewed, now):
    if not reviewed.get('reviews') or reviewed['reviews'][-1]['decision'] not in {'reject', 'revoke'}:
        return
    rows = db.query(AgentWorkflow).filter(AgentWorkflow.owner_user_id == owner,
        AgentWorkflow.workflow_id != state['workflow_id'],
        AgentWorkflow.state['project_id'].as_string() == state['project_id']).yield_per(20)
    for row in rows:
        copied = deepcopy(row.state)
        touched = False
        for item in copied.get('calibrations', []):
            origin = item.get('reuse_origin') or {}
            if (origin.get('workflow_id') == state['workflow_id']
                    and origin.get('calibration_id') == reviewed['calibration_id']
                    and not item.get('origin_invalidated_at')):
                item['origin_invalidated_at'] = now
                touched = True
        if touched:
            row.state, row.revision, row.updated_at = copied, row.revision + 1, now


def refresh_dependencies(db, state, owner, now):
    """Project new registered document revisions and declared script commits as impacts."""
    from mino_nexus.models.document_revision import DocumentRevision
    from mino_nexus.contract.workflow_calibration import change, dependency_key
    originals, latest_rows, changed_rows = {}, {}, {}
    for item in state.get('calibrations', []):
        for dependency in item.get('dependencies', []):
            reference = dependency['reference']
            current_hash, evidence = None, None
            if dependency['kind'] in {'design', 'product'} and reference.startswith('document:'):
                document_id = reference[len('document:'):]
                query = db.query(DocumentRevision).filter_by(project_id=state['project_id'], document_id=document_id)
                revisions = item.setdefault('document_dependency_revisions', {})
                baseline = revisions.get(reference)
                if baseline is None:
                    original_key = (reference, dependency['content_hash'])
                    if original_key not in originals:
                        originals[original_key] = query.filter(DocumentRevision.content_hash == dependency['content_hash']).order_by(DocumentRevision.revision.desc()).first()
                    original = originals[original_key]
                    if original:
                        baseline = revisions[reference] = original.revision
                if reference not in latest_rows:
                    latest_rows[reference] = query.order_by(DocumentRevision.revision.desc()).first()
                latest = latest_rows[reference]
                # Include intervening different revisions: restoring old bytes does
                # not resurrect a previously invalidated mapping.
                changed_key = (reference, baseline, dependency['content_hash'])
                if changed_key not in changed_rows:
                    changed_rows[changed_key] = query.filter(DocumentRevision.revision > baseline,
                        DocumentRevision.content_hash != dependency['content_hash']).order_by(DocumentRevision.revision.desc()).first() if baseline is not None else None
                changed = changed_rows[changed_key]
                observed = changed or (latest if latest and latest.content_hash != dependency['content_hash'] else None)
                if observed:
                    current_hash, evidence = observed.content_hash, 'document_revision:' + observed.id
            elif dependency['kind'] == 'code' and reference.startswith('workflow_script:'):
                environment = reference[len('workflow_script:'):]
                revision = ((state.get('reuse_plan') or {}).get('envs', {}).get(environment) or {}).get('script_revision')
                if revision:
                    import re
                    if re.fullmatch(r'[a-f0-9]{40}', revision):
                        import hashlib
                        current_hash = hashlib.sha256(revision.encode()).hexdigest()
                        evidence = 'declared_script_commit:' + revision
            if not current_hash:
                continue
            key = dependency_key(dependency)
            previous = state.get('calibration_dependencies', {}).get(key, dependency['content_hash'])
            if current_hash == previous:
                continue
            request_id = 'observed:' + __import__('hashlib').sha256((key + ':' + current_hash + ':' + str(len(state.get('calibration_changes', [])))).encode()).hexdigest()
            payload = {'request_id': request_id, 'dependency': {**dependency, 'content_hash': current_hash},
                       'expected_hash': previous, 'evidence': [evidence]}
            if len(state.get('calibration_changes', [])) >= 1000:
                # Reads still expose invalidation after audit storage is saturated;
                # existing audit entries are retained and truncation is explicit.
                state['calibration_dependency_audit_truncated'] = True
                state.setdefault('calibration_dependencies', {})[key] = current_hash
                for row in state.get('calibrations', []):
                    if any(dependency_key(d) == key and d['content_hash'] != current_hash for d in row.get('dependencies', [])):
                        row['dependency_invalidated_at'] = now
            else:
                change(state, payload, now, owner)
