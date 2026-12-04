"""Document revisions retain exact text and structured source rows."""
from copy import deepcopy
from sqlalchemy import text
from mino_nexus.contract.quality import bounded, digest, now, QualityError
from mino_nexus.core.database import session_scope
from mino_nexus.core.ids import prefixed
from mino_nexus.models.doc_library import DocSource, DocChunk
from mino_nexus.models.document_revision import DocumentRevision
from mino_nexus.models.project_requirement import ProjectRequirement
from mino_nexus.models.requirement_document import RequirementDocument
from mino_nexus.platform.quality_access import project_actor, validate_apps
from mino_nexus.knowledge import doc_ingest, doc_store

ROLES = ('requirement', 'technical', 'api', 'design', 'dataset', 'decision', 'reference', 'cases')


def public(row, *, body=False):
    result = {key: deepcopy(getattr(row, key)) for key in (
        'id', 'document_id', 'revision', 'source_id', 'title', 'source_url', 'content_hash',
        'completeness', 'provenance', 'created_by', 'created_at')}
    if body:
        result.update(content=row.content, table=row.table_json)
    return result


def snapshot_legacy(db, source, content):
    existing = db.query(DocumentRevision).filter_by(source_id=source.id).one_or_none()
    if existing:
        return existing
    prior = db.query(DocumentRevision).join(DocSource, DocSource.id == DocumentRevision.source_id).filter(
        DocumentRevision.project_id == (source.project_id or ''),
        DocSource.owner_user_id == source.owner_user_id, DocSource.app_id == source.app_id)
    prior = prior.filter(DocumentRevision.source_url == source.source_url) if source.source_url else prior.filter(
        DocSource.original_filename == source.original_filename)
    previous = prior.order_by(DocumentRevision.revision.desc()).first()
    row = DocumentRevision(id=prefixed('dr'), project_id=source.project_id or '',
        document_id=previous.document_id if previous else prefixed('doc'),
        revision=(previous.revision if previous else 0) + 1, source_id=source.id,
        title=source.title, source_url=source.source_url or '', content_hash=digest(content),
        content=content, table_json=[], completeness='unknown',
        provenance={'kind': source.source_kind, 'original_hash': source.content_hash},
        created_by=source.owner_user_id, created_at=now())
    db.add(row)
    return row


def _requirement(db, project_id, requirement_id):
    row = db.query(ProjectRequirement).filter_by(project_id=project_id, requirement_id=requirement_id).one_or_none()
    if row is None:
        raise ValueError('requirement_missing')
    return row


def register(project_id, body, *, original=None, filename=''):
    import shutil
    source_id = prefixed('srcdoc')
    try:
        return _register(project_id, body, source_id, original=original, filename=filename)
    except Exception:
        shutil.rmtree(doc_store.docs_dir('', source_id), ignore_errors=True)
        raise


def _register(project_id, body, source_id, *, original=None, filename=''):
    doc_store.ensure_fts()
    # New optional assembly fields must not alter legacy idempotency hashes.
    value = body.model_dump(exclude={'content_offset', 'content_total_chars', 'content_sha256'})
    if body.content_offset is not None:
        value.update(content_offset=body.content_offset, content_total_chars=body.content_total_chars,
                     content_sha256=body.content_sha256)
    bounded(value)
    import hashlib
    file_type = doc_ingest.detect_file_type(filename) if original is not None else 'md'
    if original is not None and (not file_type or not original or len(original) > doc_store.MAX_UPLOAD_BYTES):
        raise ValueError('document_file_invalid')
    retained = original if original is not None else (body.content or '\n'.join(
        ' | '.join(str(cell) for cell in row) for row in body.table)).encode('utf-8')
    provenance = {**deepcopy(body.provenance), 'original_hash': hashlib.sha256(retained).hexdigest(),
        'retention': 'uploaded_bytes' if original is not None else 'normalized_utf8'}
    request_hash = digest({'body': value, 'original_hash': provenance['original_hash']})
    content = body.content
    if not content and body.table:
        content = '\n'.join(' | '.join(str(cell) for cell in row) for row in body.table)
    if body.completeness == 'complete' and not content.strip():
        raise ValueError('document_content_empty')
    if body.source_url:
        from mino_nexus.resources.requirement_store import _validate_link
        _validate_link(body.source_url)
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        if body.request_id:
            replay = db.query(DocumentRevision).filter_by(project_id=project_id, request_id=body.request_id).first()
            if replay:
                if replay.request_hash != request_hash:
                    raise ValueError('document_request_conflict')
                return public(replay)
        previous = None
        if body.document_id:
            previous = db.query(DocumentRevision).filter_by(project_id=project_id,
                document_id=body.document_id).order_by(DocumentRevision.revision.desc()).first()
            if previous is None:
                raise ValueError('document_missing')
            if body.expected_revision != previous.revision:
                raise ValueError('document_revision_conflict')
        elif body.expected_revision:
            raise ValueError('document_revision_conflict')
        if body.content_offset is not None:
            offset = body.content_offset
            prior_text = previous.content if previous and offset else ''
            if offset != len(prior_text):
                raise QualityError('document_chunk_offset_conflict', expected_offset=len(previous.content) if previous else 0,
                                   received_offset=offset)
            manifest = {'total_chars': body.content_total_chars, 'sha256': body.content_sha256}
            old = (previous.provenance or {}).get('content_assembly') if previous else None
            if offset and (not old or any(old.get(k) != v for k, v in manifest.items())
                           or previous.source_url != body.source_url):
                raise ValueError('document_chunk_manifest_conflict')
            content = prior_text + body.content
            bounded({'content': content})
            if not body.content or len(content) > body.content_total_chars:
                raise ValueError('document_chunk_size_invalid')
            finished = len(content) == body.content_total_chars
            if finished and hashlib.sha256(content.encode('utf-8')).hexdigest() != body.content_sha256:
                raise ValueError('document_content_hash_mismatch')
            if body.completeness == 'complete' and not finished:
                raise QualityError('document_content_incomplete', total_chars=body.content_total_chars,
                                   received_chars=len(content), missing_ranges=[[len(content), body.content_total_chars]])
            manifest.update(received_chars=len(content), verified=finished)
            retained = content.encode('utf-8')
            provenance.update(content_assembly=manifest, original_hash=hashlib.sha256(retained).hexdigest())
        if body.provenance.get('kind') == 'figma' and body.completeness == 'complete':
            import json
            from mino_nexus.knowledge.product_context import validate_snapshot, requested_scope
            snapshot = validate_snapshot(json.loads(content))
            file_key, roots = requested_scope(body.source_url, snapshot['scope']['root_ids'])
            if file_key != snapshot['file_key'] or roots != snapshot['scope']['root_ids'] or body.provenance.get('version') != snapshot['version']:
                raise ValueError('figma_native_snapshot_identity_mismatch')
        hashed = digest({'title': body.title, 'url': body.source_url, 'content': content,
            'table': body.table, 'completeness': body.completeness, 'provenance': provenance})
        if previous and previous.content_hash == hashed:
            return public(previous)
        folder = doc_store.docs_dir('', source_id)
        folder.mkdir(parents=True, exist_ok=False)
        (folder / ('original.pdf' if file_type == 'pdf' else 'original.md')).write_bytes(retained)
        source = DocSource(id=source_id, project_id=project_id, app_id='', title=body.title,
            file_type=file_type, original_filename=filename or body.title + '.md', content_hash=provenance['original_hash'],
            chunk_count=0, status='ok' if content else 'reference', error_msg='', file_size=len(retained),
            source_kind=str(body.provenance.get('kind') or 'supplied'), source_url=body.source_url,
            owner_user_id=actor, created_at=int(__import__('time').time()), updated_at=int(__import__('time').time()))
        db.add(source)
        chunks = doc_ingest.chunk_document('md', content)
        for index, chunk in enumerate(chunks):
            chunk_id = prefixed('chunk')
            db.add(DocChunk(id=chunk_id, source_id=source_id, chunk_index=index,
                heading=chunk['heading'], text=chunk['text'], char_start=chunk['char_start'], char_end=chunk['char_end']))
            db.execute(text('INSERT INTO doc_chunks_fts(chunk_id,source_id,app_id,title,heading,body) '
                'VALUES(:id,:sid,:app,:title,:heading,:body)'),
                {'id': chunk_id, 'sid': source_id, 'app': '', 'title': body.title,
                 'heading': chunk['heading'], 'body': chunk['text']})
        source.chunk_count = len(chunks)
        row = DocumentRevision(id=prefixed('dr'), project_id=project_id,
            document_id=body.document_id or prefixed('doc'), revision=(previous.revision if previous else 0)+1,
            source_id=source_id, request_id=body.request_id, request_hash=request_hash, title=body.title, source_url=body.source_url, content_hash=hashed,
            content=content, table_json=deepcopy(body.table), completeness=body.completeness,
            provenance=provenance, created_by=actor, created_at=now())
        db.add(row)
        return public(row)


def listing(project_id, *, document_id='', requirement_id='', limit=50, offset=0):
    with session_scope() as db:
        project_actor(db, project_id)
        query = db.query(DocumentRevision).filter_by(project_id=project_id)
        if document_id:
            query = query.filter_by(document_id=document_id)
        if requirement_id:
            req = _requirement(db, project_id, requirement_id)
            links = db.query(RequirementDocument).filter_by(requirement_uid=req.uid, state='active').all()
            ids = {link.revision_id for link in links}
            query = query.filter(DocumentRevision.id.in_(ids))
        total = query.count()
        rows = query.order_by(DocumentRevision.created_at.desc(), DocumentRevision.revision.desc()).offset(offset).limit(limit).all()
        return {'items': [public(row) for row in rows], 'total': total, 'offset': offset, 'limit': limit}


def detail(project_id, revision_id, *, section='content', offset=0, limit=10000):
    with session_scope() as db:
        project_actor(db, project_id)
        row = db.get(DocumentRevision, revision_id)
        if row is None or row.project_id != project_id:
            raise ValueError('document_missing')
        result = public(row)
        value = row.table_json if section == 'table' else row.content
        result.update(section=section, offset=offset, next_offset=min(offset+limit, len(value)),
            total=len(value), complete=offset+limit >= len(value))
        result[section] = value[offset:offset+limit]
        return result


def attach(project_id, requirement_id, body):
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        req = _requirement(db, project_id, requirement_id)
        revision = db.get(DocumentRevision, body.revision_id)
        if revision is None or revision.project_id != project_id:
            raise ValueError('document_missing')
        apps = validate_apps(db, project_id, body.app_ids)
        if req.app_ids and set(apps) - set(req.app_ids):
            raise ValueError('document_app_scope_invalid')
        existing = db.query(RequirementDocument).filter_by(requirement_uid=req.uid,
            document_id=revision.document_id, role=body.role).one_or_none()
        if existing and existing.state == 'active' and existing.revision_id == revision.id and existing.app_ids == apps and existing.relation == body.relation:
            return binding_public(db, existing, revision)
        if existing and body.expected_revision_id != existing.revision_id:
            raise QualityError('document_binding_conflict', expected_revision_id=existing.revision_id,
                received_expected_revision_id=body.expected_revision_id, requested_revision_id=revision.id,
                hint='读取当前绑定，传 expected_revision_id 后显式重绑；已发布基线不变。')
        if existing is None and body.expected_revision_id:
            raise ValueError('document_binding_conflict')
        if existing is None:
            existing = RequirementDocument(id=prefixed('rdl'), project_id=project_id,
                requirement_uid=req.uid, document_id=revision.document_id, revision_id=revision.id,
                role=body.role, app_ids=apps, relation=body.relation, state='active', created_by=actor, created_at=now())
            db.add(existing)
        else:
            existing.revision_id, existing.app_ids = revision.id, apps
            existing.relation, existing.state = body.relation, 'active'
        return binding_public(db, existing, revision)


def binding_public(db, link, revision):
    latest = db.query(DocumentRevision).filter_by(project_id=revision.project_id,
        document_id=revision.document_id).order_by(DocumentRevision.revision.desc()).first()
    return {'id': link.id, 'revision_id': revision.id, 'role': link.role, 'app_ids': link.app_ids,
        'stale': latest.id != revision.id, 'latest_revision_id': latest.id,
        'latest_revision': latest.revision, 'expected_revision_id': revision.id,
        'rebind_required': latest.id != revision.id, 'binding_policy': 'explicit_revision_pin'}


def links(project_id, requirement_id):
    with session_scope() as db:
        project_actor(db, project_id)
        req = _requirement(db, project_id, requirement_id)
        values = []
        for link in db.query(RequirementDocument).filter_by(requirement_uid=req.uid, state='active'):
            revision = db.get(DocumentRevision, link.revision_id)
            values.append({**public(revision), 'link_id': link.id, 'role': link.role,
                'app_ids': link.app_ids, 'relation': link.relation,
                **{k: v for k, v in binding_public(db, link, revision).items() if k not in {'id'}}})
        return {'items': values, 'legacy_documents': deepcopy((req.metadata_json or {}).get('legacy_documents') or [])}


def unlink(project_id, requirement_id, link_id, revision_id):
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        project_actor(db, project_id)
        req = _requirement(db, project_id, requirement_id)
        link = db.get(RequirementDocument, link_id)
        if link is None or link.requirement_uid != req.uid:
            raise ValueError('document_binding_missing')
        if link.revision_id != revision_id:
            raise ValueError('document_binding_conflict')
        link.state = 'inactive'
        return {'id': link.id, 'state': 'inactive'}


def original_file(project_id, revision_id):
    import hashlib
    with session_scope() as db:
        project_actor(db, project_id)
        row = db.get(DocumentRevision, revision_id)
        if row is None or row.project_id != project_id:
            raise ValueError('document_missing')
        source = db.get(DocSource, row.source_id)
        if source is None:
            raise ValueError('document_original_missing')
        path = doc_store.docs_dir(source.app_id, source.id) / (
            'original.pdf' if source.file_type == 'pdf' else 'original.md')
        if not path.is_file():
            raise ValueError('document_original_missing')
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != source.content_hash:
            raise ValueError('document_original_hash_mismatch')
        return data, source.original_filename, source.file_type


def pin_rule_sources(db, project_id, documents, rules):
    from mino_nexus.models.knowledge_revision import KnowledgeRevision
    for rule in rules:
        revision = db.get(KnowledgeRevision, rule['revision_id'])
        for ref in revision.snapshot.get('source_refs', []):
            if ref['kind'] != 'document':
                continue
            source = db.get(DocumentRevision, ref['revision_id'])
            if source is None or source.project_id != project_id:
                raise ValueError('memory_source_missing')
            if not any(d['revision_id'] == source.id for d in documents):
                documents.append({'document_id': source.document_id, 'revision_id': source.id,
                    'revision': source.revision, 'content_hash': source.content_hash, 'title': source.title,
                    'role': 'reference', 'app_ids': sorted({t['app_id'] for t in rule['targets'] if t['app_id']}),
                    'relation': 'depends_on', 'completeness': source.completeness, 'normative_source': True})
    return documents
