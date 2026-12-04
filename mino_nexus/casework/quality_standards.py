"""SQL-backed profile selection and append-only defect lifecycle."""
from copy import deepcopy
from sqlalchemy import text
from mino_nexus.core.database import session_scope
from mino_nexus.core.stable_digest import digest, now
from mino_nexus.core.ids import prefixed
from mino_nexus.contract.quality_standards import presets, normalize_rules, freeze, validate, KINDS
from mino_nexus.models.quality_standard import QualityStandard
from mino_nexus.models.quality_standard_default import QualityStandardDefault
from mino_nexus.models.quality_artifact import QualityArtifact
from mino_nexus.models.native_delivery import NativeDelivery
from mino_nexus.platform.quality_access import project_actor


def resolve(db, project_id, actor, kind, profile_id='', revision=None):
    if kind not in KINDS:
        raise ValueError('standard_kind_invalid')
    if not profile_id:
        default = db.get(QualityStandardDefault, (actor, project_id, kind)) or db.get(QualityStandardDefault, (actor, '', kind))
        profile_id, revision = (default.profile_id, default.revision) if default else (f'{kind}:minimal', 1)
    builtin = next((p for p in presets() if p['profile_id'] == profile_id), None)
    if builtin:
        if revision not in (None, 1) or builtin['kind'] != kind:
            raise ValueError('standard_revision_invalid')
        return freeze(builtin)
    query = db.query(QualityStandard).filter_by(owner_user_id=actor, profile_id=profile_id)
    row = query.filter_by(revision=revision).first() if revision is not None else query.order_by(QualityStandard.revision.desc()).first()
    if not row or row.project_id not in ('', project_id) or row.snapshot['kind'] != kind:
        raise ValueError('standard_missing')
    return deepcopy(row.snapshot)


def listing(project_id):
    with session_scope() as db:
        actor = project_actor(db, project_id)
        rows = db.query(QualityStandard).filter_by(owner_user_id=actor).filter(QualityStandard.project_id.in_(['', project_id])).order_by(QualityStandard.revision.desc()).all()
        latest = {}
        for row in rows:
            latest.setdefault(row.profile_id, deepcopy(row.snapshot))
        return {'presets': [freeze(p) for p in presets()], 'profiles': list(latest.values()),
                'scopes': {row.profile_id: 'personal' if not row.project_id else 'project' for row in rows},
                'personal_defaults': {kind: resolve(db, '', actor, kind) for kind in ('case', 'defect')},
                'effective': {kind: resolve(db, project_id, actor, kind) for kind in ('case', 'defect')}}


def save(project_id, args):
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        request = args['request_id']
        replay = db.query(QualityStandard).filter_by(owner_user_id=actor, request_id=request).first()
        profile_id = args.get('profile_id') or (replay.profile_id if replay else prefixed('standard'))
        kind = args['kind']
        if kind not in KINDS or any(p['profile_id'] == profile_id for p in presets()):
            raise ValueError('standard_kind_or_identity_invalid')
        query = db.query(QualityStandard).filter_by(owner_user_id=actor, profile_id=profile_id)
        latest = query.order_by(QualityStandard.revision.desc()).first()
        value = {'profile_id': profile_id, 'revision': args['expected_revision'] + 1, 'kind': kind,
                 'name': args['name'], 'reference': args.get('reference', ''), 'rules': normalize_rules(args['rules'])}
        snapshot = freeze(value)
        replay = db.query(QualityStandard).filter_by(owner_user_id=actor, request_id=request).first()
        if replay:
            if replay.project_id != ('' if args.get('personal', False) else project_id) or replay.snapshot != snapshot:
                raise ValueError('standard_request_conflict')
            return deepcopy(replay.snapshot)
        if (latest.revision if latest else 0) != args['expected_revision'] or latest and latest.snapshot['kind'] != kind:
            raise ValueError('standard_revision_conflict')
        scope = '' if args.get('personal', False) else project_id
        if latest and latest.project_id != scope:
            raise ValueError('standard_scope_locked')
        db.add(QualityStandard(owner_user_id=actor, profile_id=profile_id, revision=value['revision'], project_id=scope,
                               request_id=request, snapshot=snapshot, updated_at=now()))
        return snapshot


def select(project_id, args):
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        profile = resolve(db, project_id, actor, args['kind'], args['profile_id'], args['revision'])
        scope = '' if args.get('personal', False) else project_id
        if not scope:
            resolve(db, '', actor, args['kind'], args['profile_id'], args['revision'])
        key = (actor, scope, args['kind'])
        row = db.get(QualityStandardDefault, key)
        if row is None:
            row = QualityStandardDefault(owner_user_id=actor, project_id=scope, kind=args['kind'])
            db.add(row)
        row.profile_id, row.revision = profile['profile_id'], profile['revision']
        return profile


def bind(db, project_id, actor, selection=None):
    selection = selection or {}
    return {kind: resolve(db, project_id, actor, kind, **selection.get(kind, {})) for kind in ('case', 'defect')}


def artifacts(project_id, artifact_id=''):
    with session_scope() as db:
        project_actor(db, project_id)
        query = db.query(QualityArtifact).filter_by(project_id=project_id)
        if artifact_id:
            query = query.filter_by(artifact_id=artifact_id)
        rows = query.order_by(QualityArtifact.revision.desc()).all()
        if artifact_id:
            return {'history': [deepcopy(r.snapshot) for r in rows]}
        latest = {}
        for row in rows:
            latest.setdefault(row.artifact_id, deepcopy(row.snapshot))
        return {'items': list(latest.values())}


def artifact_save(project_id, args):
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        artifact_id = args.get('artifact_id') or prefixed('defect')
        request = args['request_id']
        request_hash = digest(args)
        replay = db.query(QualityArtifact).filter_by(project_id=project_id, owner_user_id=actor, request_id=request).first()
        if replay:
            if replay.snapshot['request_hash'] != request_hash:
                raise ValueError('artifact_request_conflict')
            return deepcopy(replay.snapshot)
        prior = db.query(QualityArtifact).filter_by(project_id=project_id, artifact_id=artifact_id).order_by(QualityArtifact.revision.desc()).first()
        if (prior.revision if prior else 0) != args['expected_revision']:
            raise ValueError('artifact_revision_conflict')
        op = args['operation']
        previous = prior.snapshot if prior else None
        transitions = {'draft': {'update': 'draft', 'archive': 'archived', 'close': 'closed'},
                       'closed': {'reopen': 'draft', 'archive': 'archived'}, 'archived': {'restore': 'draft'}}
        if previous:
            if op not in transitions[previous['status']]:
                raise ValueError('artifact_transition_invalid')
            status = transitions[previous['status']][op]
            profile = previous['standard']
        else:
            if op != 'create':
                raise ValueError('artifact_create_required')
            status = 'draft'
            profile = resolve(db, project_id, actor, 'defect', args.get('profile_id', ''), args.get('profile_revision'))
        content = deepcopy(args.get('content') if args.get('content') is not None else (previous or {}).get('content', {}))
        result = validate(profile, content, op, args.get('reason', ''))
        if not result['valid']:
            raise ValueError('standard_validation_failed:' + str(result['issues']))
        snapshot = {'artifact_id': artifact_id, 'revision': args['expected_revision'] + 1, 'kind': 'defect',
                    'content': content, 'status': status, 'standard': profile, 'operation': op, 'reason': args.get('reason', ''),
                    'actor': actor, 'updated_at': now(), 'request_hash': request_hash, 'submitted': False,
                    'previous_hash': digest(previous) if previous else '', 'validation': result}
        db.add(QualityArtifact(project_id=project_id, artifact_id=artifact_id, revision=snapshot['revision'],
                              owner_user_id=actor, request_id=request, snapshot=snapshot, updated_at=snapshot['updated_at']))
        return snapshot


def save_case(project_id, args):
    from mino_nexus.casework import case_store
    from mino_nexus.models.case import ProjectCase
    from mino_nexus.contract.quality_standards import canonical_content
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        key = (actor, project_id, args['request_id'])
        replay = db.get(NativeDelivery, key)
        request_hash = digest({'kind': 'standard_case_save', 'args': args})
        if replay:
            if replay.request_hash != request_hash:
                raise ValueError('standard_case_request_conflict')
            return deepcopy(replay.receipt)
        obj = db.query(ProjectCase).filter_by(project_id=project_id, case_id=args.get('case_id', '')).one_or_none()
        previous = case_store._public(obj) if obj else None
        if args.get('case_id') and not previous:
            raise ValueError('case_missing')
        if previous and args.get('expected_updated_at') != previous.get('updated_at'):
            raise ValueError('case_revision_conflict')
        if previous and previous.get('source_binding'):
            raise ValueError('source_bound_fields_readonly')
        if previous and previous.get('lifecycle') == 'deprecated':
            raise ValueError('standard_case_restore_required')
        profile = (previous or {}).get('standard') or resolve(db, project_id, actor, 'case', args.get('profile_id', ''), args.get('profile_revision'))
        result = validate(profile, args['content'], 'update' if previous else 'create', args.get('reason', ''))
        if not result['valid']:
            raise ValueError('standard_validation_failed:' + str(result['issues']))
        content = canonical_content(profile, args['content'])
        if not isinstance(content.get('title'), str) or not content.get('title', '').strip() or not isinstance(content.get('steps'), (str, list)) or not isinstance(content.get('expected'), (str, list)):
            raise ValueError('standard_case_canonical_mapping_required')
        steps, expected = content['steps'], content['expected']
        case_id = args.get('case_id') or 'TC-' + digest([actor, project_id, args['request_id']])[:16]
        raw = {**(previous or {}), 'case_id': case_id, 'name': content['title'],
               'precondition': '\n'.join(content['preconditions']) if isinstance(content.get('preconditions'), list) else content.get('preconditions', ''),
               'steps': steps if isinstance(steps, list) else [], 'expected': expected if isinstance(expected, list) else [],
               'steps_raw': steps if isinstance(steps, str) else '', 'expected_raw': expected if isinstance(expected, str) else '',
               'standard_fields': deepcopy(args['content']), 'standard_profile_id': profile['profile_id'],
               'standard_profile_revision': profile['revision'], 'standard_reason': args.get('reason', ''),
               'source': 'standardized', 'standard': profile,
               'requirement_id': args.get('requirement_id') or (previous or {}).get('requirement_id', '')}
        fields = case_store._row_fields(raw, project_id=project_id, requirement_id=raw['requirement_id'],
                    sort_index=obj.sort_index if obj else 0,
                    force_recompile_resource_key=bool(previous and previous.get('precondition') != raw['precondition']))
        saved = case_store._public(case_store._persist_fields(db, fields, obj, expected_updated_at=args.get('expected_updated_at')))
        db.add(NativeDelivery(owner_user_id=actor, project_id=project_id, request_id=args['request_id'],
                             request_hash=request_hash, status='saved', receipt=saved, updated_at=now()))
        return saved


def case_lifecycle(project_id, case_id, args):
    from mino_nexus.models.case import ProjectCase
    from mino_nexus.contract.quality_standards import case_content
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        row = db.query(ProjectCase).filter_by(project_id=project_id, case_id=case_id).first()
        if not row:
            raise ValueError('case_missing')
        if row.updated_at != args['expected_updated_at']:
            raise ValueError('case_revision_conflict')
        if (row.extra or {}).get('source_binding'):
            raise ValueError('source_bound_fields_readonly')
        profile = (row.extra or {}).get('standard') or resolve(db, project_id, actor, 'case')
        op = args['operation']
        current = (row.extra or {}).get('lifecycle', 'active')
        if op not in {'archive', 'restore'} or (op == 'archive' and current != 'active') or (op == 'restore' and current != 'deprecated'):
            raise ValueError('case_lifecycle_transition_invalid')
        from mino_nexus.casework.case_store import _public
        result = validate(profile, case_content(_public(row), profile), op, args['reason'])
        if not result['valid']:
            raise ValueError('standard_validation_failed:' + str(result['issues']))
        row.extra = {**(row.extra or {}), 'standard': profile, 'lifecycle': 'deprecated' if op == 'archive' else 'active',
                     'standard_reason': args['reason'], 'standard_operation': op, 'standard_actor': actor}
        row.updated_at = now()
        db.flush()
        return _public(row)
