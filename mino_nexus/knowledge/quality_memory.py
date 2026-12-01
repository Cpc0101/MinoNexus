"""Reviewed, versioned project memory; execution observations are not test oracles."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from sqlalchemy import text, func, and_
from mino_nexus.contract.quality import bounded, digest, now
from mino_nexus.core.database import session_scope
from mino_nexus.core.ids import prefixed
from mino_nexus.models.knowledge import KnowledgeEntry
from mino_nexus.models.knowledge_revision import KnowledgeRevision
from mino_nexus.models.document_revision import DocumentRevision
from mino_nexus.models.product_feature import ProductFeature
from mino_nexus.models.project_requirement import ProjectRequirement
from mino_nexus.models.quality_baseline import QualityBaseline
from mino_nexus.platform.quality_access import project_actor, validate_apps

KINDS = ('business_rule', 'implementation', 'defect_pattern', 'strategy', 'fixture', 'correction', 'observation')
MEMORY_SNAPSHOT_BYTES = 16 * 1024
MEMORY_SOURCE_LIMIT = 12
MEMORY_REVIEW_BYTES = 4 * 1024


def _check_json_size(value, limit, code):
    # Match SQLAlchemy's default SQLite JSON serializer, including Unicode escapes.
    if len(json.dumps(value, allow_nan=False).encode('utf-8')) > limit:
        raise ValueError(code)


def public(row):
    return {**deepcopy(row.snapshot), 'id': row.knowledge_id, 'revision_id': row.id,
        'revision': row.revision, 'status': row.status, 'kind': row.kind,
        'content_hash': row.content_hash, 'created_at': row.created_at, 'created_by': row.created_by}


def current_rows(db, project_id):
    return rows_at(db, project_id)


def rows_at(db, project_id, at='', *, effective=False):
    query = db.query(KnowledgeRevision).filter_by(project_id=project_id)
    if at:
        query = query.filter(KnowledgeRevision.created_at <= at)
    if effective:
        query = query.filter(KnowledgeRevision.status.in_(['approved', 'retired']))
    latest = query.with_entities(KnowledgeRevision.knowledge_id,
        func.max(KnowledgeRevision.revision).label('revision')).group_by(KnowledgeRevision.knowledge_id).subquery()
    return db.query(KnowledgeRevision).join(latest, and_(
        KnowledgeRevision.knowledge_id == latest.c.knowledge_id,
        KnowledgeRevision.revision == latest.c.revision)).filter(KnowledgeRevision.project_id == project_id).all()


def effective_rows(db, project_id):
    return rows_at(db, project_id, effective=True)


def validate_refs(db, project_id, refs):
    for ref in refs:
        kind = ref['kind']
        ref.pop('verification', None)
        ref.pop('index_updated_at', None)
        ref.pop('index_summary_version', None)
        if kind == 'document':
            document = db.get(DocumentRevision, ref.get('revision_id', ''))
            if document is None or document.project_id != project_id:
                raise ValueError('memory_source_missing')
            if ref.get('quote') and ref['quote'] not in document.content:
                raise ValueError('memory_quote_mismatch')
            if not ref.get('anchor', '').strip():
                raise ValueError('memory_anchor_required')
            import re
            anchor = ref['anchor']
            paragraph = re.fullmatch(r'paragraph:(\d+)', anchor)
            cell = re.fullmatch(r'cell:([A-Za-z]+)([1-9]\d*)', anchor)
            if paragraph and not 1 <= int(paragraph[1]) <= len(document.content.splitlines()):
                raise ValueError('memory_anchor_invalid')
            if cell:
                column = 0
                for letter in cell[1].upper():
                    column = column * 26 + ord(letter) - ord('A') + 1
                row_index = int(cell[2]) - 1
                if row_index >= len(document.table_json) or column > len(document.table_json[row_index]):
                    raise ValueError('memory_anchor_invalid')
                if ref.get('quote') and ref['quote'] not in str(document.table_json[row_index][column-1]):
                    raise ValueError('memory_quote_mismatch')
        elif kind == 'execution':
            from mino_nexus.models.scout_record import ScoutRecord
            record = db.get(ScoutRecord, ref.get('session_id', ''))
            if record is None or (record.context or {}).get('project_id', (record.payload or {}).get('project_id')) != project_id:
                raise ValueError('memory_evidence_missing')
            if ref.get('task_id') and ref['task_id'] != record.task_id:
                raise ValueError('memory_evidence_mismatch')
            ref['verification'] = 'index_reference_only'
            ref['index_updated_at'] = _normalize_time(record.updated_at)
            ref['index_summary_version'] = record.summary_version
        elif kind == 'case':
            from mino_nexus.models.case_revision import CaseRevision
            case = db.get(CaseRevision, ref.get('revision_id', ''))
            if case is None or case.project_id != project_id:
                raise ValueError('memory_case_missing')
        elif kind == 'decision':
            if not ref.get('reference') or not ref.get('author') or not ref.get('decided_at'):
                raise ValueError('memory_decision_incomplete')
            ref['decided_at'] = _normalize_time(ref['decided_at'])
            if ref['decided_at'] > now():
                raise ValueError('memory_decision_future')
        elif kind == 'code':
            validate_binding(ref)
        else:
            raise ValueError('memory_source_kind_invalid')
    return refs


def validate_binding(value):
    import re
    from urllib.parse import urlsplit
    from pathlib import PurePosixPath
    repository = str(value.get('repository') or '')
    parsed = urlsplit(repository)
    if not repository or parsed.password or (parsed.username and parsed.scheme in {'http', 'https'}):
        raise ValueError('code_repository_invalid')
    if not re.fullmatch(r'[0-9a-fA-F]{40}|[0-9a-fA-F]{64}', str(value.get('commit') or '')):
        raise ValueError('code_commit_required')
    path = str(value.get('path') or '').replace('\\', '/')
    if not path or path.startswith('/') or '..' in PurePosixPath(path).parts:
        raise ValueError('code_path_invalid')


def applicable(row, *, feature_id='', requirement_uid='', app_id='', platform='', env='',
               build='', baseline_id='', at=None, include_rules=True):
    value = row.snapshot
    if row.status != 'approved' or not include_rules and row.kind == 'business_rule':
        return False
    if row.feature_id and row.feature_id != feature_id:
        return False
    if row.requirement_uid and row.requirement_uid != requirement_uid:
        return False
    scopes = [('app_ids', app_id), ('platforms', platform), ('environments', env),
              ('builds', build), ('baseline_ids', baseline_id)]
    if any(value.get(key) and (not requested or requested not in value[key]) for key, requested in scopes):
        return False
    timestamp = at or now()
    if value.get('valid_from') and timestamp < value['valid_from']:
        return False
    if value.get('valid_until') and timestamp >= value['valid_until']:
        return False
    return True


def _normalize_time(value):
    if not value:
        return ''
    try:
        time = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if time.tzinfo is None:
            raise ValueError()
        return time.astimezone(timezone.utc).isoformat()
    except ValueError as exc:
        raise ValueError('memory_time_invalid') from exc


def _append(db, actor, knowledge_id, value, status, revision):
    row = KnowledgeRevision(id=prefixed('kr'), project_id=value['project_id'],
        knowledge_id=knowledge_id, revision=revision, kind=value['kind'], status=status,
        feature_id=value['feature_id'], requirement_uid=value['requirement_uid'],
        content_hash=digest(value), snapshot=deepcopy(value), created_by=actor, created_at=now())
    db.add(row)
    entry = db.get(KnowledgeEntry, knowledge_id)
    if entry is None:
        entry = KnowledgeEntry(id=knowledge_id)
        db.add(entry)
    entry.title, entry.content, entry.category = value['title'], value['content'], value['kind']
    entry.tags_json = value.get('tags', [])
    entry.app_ids_json = value.get('app_ids') or [value['project_id']]
    entry.source, entry.review_status = 'quality_memory', 'approved' if status == 'approved' else 'pending'
    entry.enabled = status == 'approved'
    entry.extra_json = {'quality_project_id': value['project_id'], 'quality_revision_id': row.id,
        'feature_id': value['feature_id'], 'source_refs': value['source_refs']}
    entry.updated_at = int(__import__('time').time())
    return public(row)


def _replay(db, project_id, request_id, request_hash):
    row = db.query(KnowledgeRevision).filter(KnowledgeRevision.project_id == project_id,
        KnowledgeRevision.snapshot['request_id'].as_string() == request_id).first()
    if row:
        if row.snapshot.get('request_hash') != request_hash:
            raise ValueError('memory_request_conflict')
        return public(row)
    return None


def propose(project_id, body, knowledge_id=''):
    value = bounded(body.model_dump())
    request_hash = digest({'operation': 'propose', 'knowledge_id': knowledge_id, 'body': value})
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        replay = _replay(db, project_id, body.request_id, request_hash)
        if replay:
            return replay
        if len(body.source_refs) > MEMORY_SOURCE_LIMIT:
            raise ValueError('memory_sources_too_many')
        previous = db.query(KnowledgeRevision).filter_by(project_id=project_id, knowledge_id=knowledge_id).order_by(KnowledgeRevision.revision.desc()).first() if knowledge_id else None
        if knowledge_id and previous is None:
            raise ValueError('memory_missing')
        if body.expected_revision != (previous.revision if previous else 0):
            raise ValueError('memory_revision_conflict')
        if body.feature_id:
            feature = db.get(ProductFeature, body.feature_id)
            if feature is None or feature.project_id != project_id:
                raise ValueError('feature_missing')
        req = db.query(ProjectRequirement).filter_by(project_id=project_id,
            requirement_id=body.requirement_id).one_or_none() if body.requirement_id else None
        if body.requirement_id and req is None:
            raise ValueError('requirement_missing')
        if req and body.feature_id and req.feature_id != body.feature_id:
            raise ValueError('memory_scope_conflict')
        value['project_id'], value['requirement_uid'] = project_id, req.uid if req else ''
        value['feature_id'] = body.feature_id or (req.feature_id if req else '')
        value['app_ids'] = validate_apps(db, project_id, body.app_ids)
        if req and req.app_ids and set(value['app_ids']) - set(req.app_ids):
            raise ValueError('memory_scope_conflict')
        for baseline_id in body.baseline_ids:
            baseline = db.get(QualityBaseline, baseline_id)
            if baseline is None or baseline.project_id != project_id:
                raise ValueError('baseline_missing')
        value['valid_from'], value['valid_until'] = _normalize_time(body.valid_from), _normalize_time(body.valid_until)
        if value['valid_from'] and value['valid_until'] and value['valid_from'] >= value['valid_until']:
            raise ValueError('memory_time_invalid')
        value['source_refs'] = validate_refs(db, project_id, [r.model_dump(exclude_none=True) for r in body.source_refs])
        if body.kind == 'implementation':
            validate_binding(body.binding)
            if not body.binding.get('rule_ids') and not body.binding.get('case_ids'):
                raise ValueError('implementation_targets_required')
            for key in ('rule_ids', 'case_ids'):
                targets = body.binding.get(key, [])
                if not isinstance(targets, list) or len(targets) > 1000 or any(not isinstance(t, str) or not t for t in targets):
                    raise ValueError('implementation_targets_invalid')
            from mino_nexus.models.case import ProjectCase
            for case_id in body.binding.get('case_ids', []):
                if not db.query(ProjectCase).filter_by(project_id=project_id, case_id=case_id).count():
                    raise ValueError('implementation_case_missing')
            for rule_id in body.binding.get('rule_ids', []):
                if not any(r.knowledge_id == rule_id and r.kind == 'business_rule' for r in current_rows(db, project_id)):
                    raise ValueError('implementation_rule_missing')
        value.update(request_hash=request_hash, status='pending')
        _check_json_size(value, MEMORY_SNAPSHOT_BYTES, 'memory_snapshot_too_large')
        return _append(db, actor, knowledge_id or prefixed('memory'), value, 'pending',
            (previous.revision if previous else 0)+1)


def decide(project_id, knowledge_id, body):
    request_hash = digest({'operation': 'decide', 'id': knowledge_id, 'body': body.model_dump()})
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        replay = _replay(db, project_id, body.request_id, request_hash)
        if replay:
            return replay
        _check_json_size(body.reason, MEMORY_REVIEW_BYTES, 'memory_review_too_large')
        row = db.query(KnowledgeRevision).filter_by(project_id=project_id, knowledge_id=knowledge_id).order_by(KnowledgeRevision.revision.desc()).first()
        if row is None:
            raise ValueError('memory_missing')
        if row.revision != body.expected_revision:
            raise ValueError('memory_revision_conflict')
        value = deepcopy(row.snapshot)
        if body.action == 'approve':
            validate_refs(db, project_id, value['source_refs'])
            if not value['source_refs']:
                raise ValueError('memory_source_required')
            if row.kind == 'business_rule' and not any(r['kind'] in {'document', 'decision'} for r in value['source_refs']):
                raise ValueError('business_rule_normative_source_required')
            if row.kind == 'business_rule' and any(r['kind'] == 'document' and
                    db.get(DocumentRevision, r['revision_id']).completeness != 'complete' for r in value['source_refs']):
                raise ValueError('business_rule_source_incomplete')
            status = 'approved'
        else:
            status = 'rejected' if body.action == 'reject' else 'retired'
        value.update(request_id=body.request_id, request_hash=request_hash, status=status,
            review={'reason': body.reason, 'actor': actor, 'at': now(), 'action': body.action})
        return _append(db, actor, knowledge_id, value, status, row.revision+1)


def listing(project_id, *, feature_id='', requirement_id='', kind='', status='', query='', limit=50, offset=0):
    with session_scope() as db:
        project_actor(db, project_id)
        req = db.query(ProjectRequirement).filter_by(project_id=project_id, requirement_id=requirement_id).one_or_none() if requirement_id else None
        if requirement_id and req is None:
            raise ValueError('requirement_missing')
        rows = [r for r in current_rows(db, project_id) if
            (not feature_id or r.feature_id == feature_id) and
            (not req or r.requirement_uid == req.uid or not r.requirement_uid and (not r.feature_id or r.feature_id == req.feature_id)) and
            (not kind or r.kind == kind) and (not status or r.status == status)]
        if query:
            q = query.casefold()
            rows = [r for r in rows if q in (r.snapshot['title']+' '+r.snapshot['content']).casefold()]
        rows.sort(key=lambda r: r.created_at, reverse=True)
        effective = {r.knowledge_id: r for r in effective_rows(db, project_id)}
        return {'items': [{**public(r), 'effective_revision': effective[r.knowledge_id].revision if r.knowledge_id in effective else None,
            'effective_revision_id': effective[r.knowledge_id].id if r.knowledge_id in effective else '',
            'effective_status': effective[r.knowledge_id].status if r.knowledge_id in effective else ''}
            for r in rows[offset:offset+limit]], 'total': len(rows), 'limit': limit, 'offset': offset}


def history(project_id, knowledge_id):
    with session_scope() as db:
        project_actor(db, project_id)
        rows = db.query(KnowledgeRevision).filter_by(project_id=project_id, knowledge_id=knowledge_id).order_by(KnowledgeRevision.revision.desc()).all()
        if not rows:
            raise ValueError('memory_missing')
        return {'items': [public(row) for row in rows]}
