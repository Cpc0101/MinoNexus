"""Project requirement catalog; App.env contains a compatibility projection."""
from contextlib import nullcontext
from copy import deepcopy
from sqlalchemy import text
from mino_nexus.contract.quality import digest, now
from mino_nexus.core.database import session_scope
from mino_nexus.core.ids import prefixed
from mino_nexus.models.project import App
from mino_nexus.models.product_feature import ProductFeature
from mino_nexus.models.project_requirement import ProjectRequirement
from mino_nexus.models.requirement_revision import RequirementRevision
from mino_nexus.models.requirement_document import RequirementDocument
from mino_nexus.platform.quality_access import project_actor, validate_apps


def public(row):
    return {'id': row.requirement_id, 'uid': row.uid, 'project_id': row.project_id,
        'title': row.title, 'feature_id': row.feature_id, 'app_ids': list(row.app_ids),
        'app_id': row.app_ids[0] if len(row.app_ids) == 1 else '',
        'source_url': row.source_url, 'cases_url': row.cases_url,
        'revision': row.revision, 'created_at': row.created_at, 'updated_at': row.updated_at,
        **deepcopy(row.metadata_json or {})}


def _snapshot(db, row, actor):
    value = public(row)
    db.add(RequirementRevision(id=prefixed('rr'), project_id=row.project_id,
        requirement_uid=row.uid, revision=row.revision, snapshot=value,
        content_hash=digest(value), created_by=actor, created_at=now()))


def materialize(db, project_id):
    """Move legacy groups once, retaining divergent app links as unread references."""
    actor = project_actor(db, project_id)
    existing = {row.requirement_id for row in db.query(ProjectRequirement).filter_by(project_id=project_id)}
    grouped = {}
    apps = list(db.query(App).filter_by(project_id=project_id).order_by(App.id))
    actual_app_ids = {app.id for app in apps}
    for app in apps:
        values = (((app.env or {}).get('automation') or {}).get('qa_process') or {}).get('requirements') or []
        for value in values:
            if not isinstance(value, dict) or not value.get('id') or value['id'] in existing:
                continue
            group = grouped.setdefault(value['id'], {'first': deepcopy(value), 'apps': [], 'documents': [], 'global': False})
            group['global'] = group['global'] or ('app_ids' in value and value['app_ids'] == [])
            declared = value.get('app_ids')
            if isinstance(declared, list):
                group['apps'].extend(aid for aid in declared if aid in actual_app_ids)
            else:
                group['apps'].append(app.id)
            for field, role in [('source_url', 'requirement'), ('cases_url', 'cases')]:
                if value.get(field):
                    group['documents'].append({'url': value[field], 'role': role,
                        'app_id': app.id, 'completeness': 'not_read'})
    for rid, group in grouped.items():
        value = group['first']
        row = ProjectRequirement(uid=prefixed('rq'), project_id=project_id,
            requirement_id=rid, feature_id='', title=str(value.get('title') or value.get('external_id') or rid),
            app_ids=[] if group['global'] else list(dict.fromkeys(group['apps'])), source_url=str(value.get('source_url') or ''),
            cases_url=str(value.get('cases_url') or ''), revision=1,
            metadata_json={'external_id': str(value.get('external_id') or ''), 'legacy_documents': group['documents']},
            created_by=actor, created_at=now(), updated_at=now())
        db.add(row)
        _snapshot(db, row, actor)
    db.flush()


def get(db, project_id, requirement_id):
    row = db.query(ProjectRequirement).filter_by(project_id=project_id, requirement_id=requirement_id).one_or_none()
    if row is None:
        raise ValueError('requirement_missing')
    return row


def listing(project_id, *, db=None):
    with (nullcontext(db) if db is not None else session_scope()) as active:
        if db is None:
            active.execute(text('BEGIN IMMEDIATE'))
        db = active
        materialize(db, project_id)
        result = []
        for row in db.query(ProjectRequirement).filter_by(project_id=project_id).order_by(ProjectRequirement.created_at, ProjectRequirement.requirement_id):
            value = public(row)
            value['document_count'] = db.query(RequirementDocument).filter_by(requirement_uid=row.uid, state='active').count()
            result.append(value)
        return result


def _validate_link(value):
    import re
    value = str(value or '').strip()
    if value and (len(value) > 2000 or not re.fullmatch(r'https?://[^\s\x00-\x1f]+', value)):
        raise ValueError('document_url_invalid')
    return value


def _project_legacy(db, row, old_id=''):
    payload = public(row)
    for app in db.query(App).filter_by(project_id=row.project_id):
        env = deepcopy(app.env or {})
        automation = env.setdefault('automation', {})
        if not isinstance(automation, dict):
            raise ValueError('legacy_requirement_configuration_invalid')
        process = automation.setdefault('qa_process', {})
        if not isinstance(process, dict):
            raise ValueError('legacy_requirement_configuration_invalid')
        groups = process.setdefault('requirements', [])
        if not isinstance(groups, list):
            raise ValueError('legacy_requirement_configuration_invalid')
        process['updated_at'] = row.updated_at
        process['requirements'] = [r for r in groups if not isinstance(r, dict) or r.get('id') not in {row.requirement_id, old_id}]
        if not row.app_ids or app.id in row.app_ids:
            process['requirements'].append(deepcopy(payload))
        app.env, app.updated_at = env, int(__import__('time').time())


def save(project_id, *, requirement_id='', title=None, app_ids=None, source_url=None,
         cases_url=None, feature_id=None, new_requirement_id=None, expected_revision=None, create=False):
    import re
    rid = str(requirement_id or '').strip()
    if rid and not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,63}', rid):
        raise ValueError('requirement_id_invalid')
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        materialize(db, project_id)
        row = db.query(ProjectRequirement).filter_by(project_id=project_id, requirement_id=rid).one_or_none() if rid else None
        if create and not rid:
            matches = db.query(ProjectRequirement).filter_by(project_id=project_id, title=str(title or '').strip()).all()
            if feature_id:
                matches = [r for r in matches if r.feature_id == feature_id]
            if len(matches) > 1:
                raise ValueError('requirement_title_ambiguous')
            row = matches[0] if matches else None
        if row is None and not create:
            raise ValueError('requirement_missing')
        if row is not None and expected_revision is not None and expected_revision != row.revision:
            raise ValueError('requirement_revision_conflict')
        creating = row is None
        if creating:
            row = ProjectRequirement(uid=prefixed('rq'), project_id=project_id,
                requirement_id=rid or prefixed('req', 16), title='', feature_id='', app_ids=[],
                source_url='', cases_url='', revision=0, metadata_json={}, created_by=actor,
                created_at=now(), updated_at=now())
            db.add(row)
        old_id = row.requirement_id
        before = public(row)
        if new_requirement_id is not None:
            if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,63}', new_requirement_id):
                raise ValueError('requirement_id_invalid')
            if new_requirement_id != old_id and db.query(ProjectRequirement).filter_by(project_id=project_id, requirement_id=new_requirement_id).count():
                raise ValueError('requirement_id_conflict')
            row.requirement_id = new_requirement_id
        if title is not None:
            title = title.strip()
            if not title or len(title) > 200 or any(ord(c) < 32 for c in title):
                raise ValueError('requirement_title_invalid')
            row.title = title
        if not row.title:
            raise ValueError('requirement_title_invalid')
        if app_ids is not None:
            row.app_ids = validate_apps(db, project_id, app_ids)
        if source_url is not None:
            row.source_url = _validate_link(source_url)
        if cases_url is not None:
            row.cases_url = _validate_link(cases_url)
        if feature_id is not None:
            feature = db.get(ProductFeature, feature_id) if feature_id else None
            if feature_id and (feature is None or feature.project_id != project_id):
                raise ValueError('feature_missing')
            row.feature_id = feature_id
        if creating or public(row) != before:
            row.revision += 1
            row.updated_at = now()
            _snapshot(db, row, actor)
            if old_id != row.requirement_id:
                from mino_nexus.models.case import ProjectCase
                for case in db.query(ProjectCase).filter_by(project_id=project_id, requirement_id=old_id):
                    case.requirement_id = row.requirement_id
                    case.extra = {**(case.extra or {}), 'requirement_id': row.requirement_id}
            _project_legacy(db, row, old_id)
        db.flush()
        return public(row)


def history(project_id, requirement_id):
    with session_scope() as db:
        project_actor(db, project_id)
        row = get(db, project_id, requirement_id)
        revisions = db.query(RequirementRevision).filter_by(requirement_uid=row.uid).order_by(RequirementRevision.revision.desc())
        return {'items': [{'id': r.id, 'revision': r.revision, 'content_hash': r.content_hash,
            'snapshot': r.snapshot, 'created_at': r.created_at} for r in revisions]}


def features(project_id):
    with session_scope() as db:
        project_actor(db, project_id)
        return {'items': [{'id': row.id, 'name': row.name, 'description': row.description,
            'revision': row.revision} for row in db.query(ProductFeature).filter_by(project_id=project_id).order_by(ProductFeature.name)]}


def save_feature(project_id, body, feature_id=''):
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        row = db.get(ProductFeature, feature_id) if feature_id else None
        if feature_id and (row is None or row.project_id != project_id):
            raise ValueError('feature_missing')
        if row and body.expected_revision != row.revision:
            raise ValueError('feature_revision_conflict')
        duplicate = db.query(ProductFeature).filter_by(project_id=project_id, name=body.name).first()
        if duplicate is not None and (row is None or duplicate.id != row.id):
            raise ValueError('feature_name_conflict')
        if row is None:
            row = ProductFeature(id=prefixed('feature'), project_id=project_id, name=body.name,
                description=body.description, revision=1, created_by=actor, created_at=now(), updated_at=now())
            db.add(row)
        else:
            row.name, row.description = body.name, body.description
            row.revision += 1
            row.updated_at = now()
        return {'id': row.id, 'name': row.name, 'description': row.description, 'revision': row.revision}
