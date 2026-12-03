"""Published baselines pin document, rule, case, data and script revisions."""
from copy import deepcopy
from sqlalchemy import text
from mino_nexus.contract.quality import bounded, digest, now, QualityError
from mino_nexus.core.database import session_scope
from mino_nexus.core.ids import prefixed
from mino_nexus.models.requirement_revision import RequirementRevision
from mino_nexus.models.requirement_document import RequirementDocument
from mino_nexus.models.document_revision import DocumentRevision
from mino_nexus.models.case import ProjectCase
from mino_nexus.models.case_revision import CaseRevision, capture_case_revision
from mino_nexus.models.baseline_case import BaselineCase
from mino_nexus.models.quality_baseline import QualityBaseline
from mino_nexus.models.knowledge_revision import KnowledgeRevision
from mino_nexus.models.case_source import CaseSource, CaseSourceRow
from mino_nexus.platform.quality_access import project_actor, validate_apps
from mino_nexus.knowledge.quality_memory import effective_rows, applicable
from mino_nexus.knowledge.document_versions import pin_rule_sources
from mino_nexus.resources.requirement_store import get as requirement_get


def public(row, *, manifest=False):
    value = {key: deepcopy(getattr(row, key)) for key in (
        'id', 'feature_id', 'requirement_uid', 'name', 'parent_id', 'content_hash', 'created_at', 'created_by')}
    value.update(kind=row.manifest.get('kind', 'execution'), case_count=row.manifest['case_count'], document_count=len(row.manifest['documents']),
        rule_count=len(row.manifest['rules']), targets=row.manifest['targets'], script_commit=row.manifest['script_commit'])
    if manifest:
        value['manifest'] = deepcopy(row.manifest)
    return value


def get(db, project_id, baseline_id):
    row = db.get(QualityBaseline, baseline_id)
    if row is None or row.project_id != project_id:
        raise ValueError('baseline_missing')
    return row


def _documents(db, req, parent):
    documents = {f"{r['document_id']}:{r['role']}": deepcopy(r)
                 for r in (parent.manifest['documents'] if parent else []) if not r.get('normative_source')}
    for link in db.query(RequirementDocument).filter_by(requirement_uid=req.uid):
        key = f'{link.document_id}:{link.role}'
        if link.state != 'active':
            documents.pop(key, None)
            continue
        row = db.get(DocumentRevision, link.revision_id)
        documents[key] = {'document_id': row.document_id, 'revision_id': row.id,
            'revision': row.revision, 'content_hash': row.content_hash, 'title': row.title,
            'role': link.role, 'app_ids': link.app_ids, 'relation': link.relation,
            'completeness': row.completeness}
    return list(documents.values())


def incomplete_documents(db, documents):
    result = []
    for ref in documents:
        if ref['completeness'] == 'complete':
            continue
        row = db.get(DocumentRevision, ref['revision_id'])
        latest = db.query(DocumentRevision).filter_by(project_id=row.project_id,
            document_id=row.document_id).order_by(DocumentRevision.revision.desc()).first()
        assembly = (row.provenance or {}).get('content_assembly', {})
        result.append({'document_id': row.document_id, 'revision_id': row.id,
            'completeness': row.completeness, 'received_chars': len(row.content),
            'total_chars': assembly.get('total_chars'), 'latest_revision_id': latest.id,
            'stale': latest.id != row.id, 'expected_revision_id': row.id,
            'missing_ranges': ([[len(row.content), assembly['total_chars']]]
                if assembly.get('total_chars', 0) > len(row.content) else []),
            'missing_block_ids': (row.provenance or {}).get('missing_block_ids', []),
            'coverage_known': bool(assembly or (row.provenance or {}).get('missing_block_ids'))})
    return result


def publish(project_id, requirement_id, body):
    request_hash = digest({'requirement_id': requirement_id, 'body': {k: v for k, v in body.model_dump().items() if (k != 'case_revision_ids' or v) and (k != 'expected_design_baseline_id' or v is not None)}})
    design = getattr(body, 'kind', '') == 'design'
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        prior_request = db.query(QualityBaseline).filter_by(project_id=project_id, request_id=body.request_id).first()
        if prior_request:
            if prior_request.request_hash != request_hash:
                raise ValueError('baseline_request_conflict')
            return public(prior_request, manifest=True)
        req = requirement_get(db, project_id, requirement_id)
        if req.revision != body.expected_requirement_revision:
            raise ValueError('requirement_revision_conflict')
        if body.expected_design_baseline_id is not None:
            latest = db.query(QualityBaseline).filter_by(project_id=project_id, requirement_uid=req.uid).filter(
                QualityBaseline.manifest['kind'].as_string() == 'design').order_by(
                QualityBaseline.created_at.desc(), QualityBaseline.id.desc()).first()
            if (latest.id if latest else '') != body.expected_design_baseline_id:
                raise ValueError('baseline_design_head_conflict')
        parent = get(db, project_id, body.parent_id) if body.parent_id else None
        if parent and parent.requirement_uid != req.uid and (not req.feature_id or parent.feature_id != req.feature_id):
            raise ValueError('baseline_parent_scope_invalid')
        target_values = [t.model_dump() for t in body.targets]
        validate_apps(db, project_id, [t['app_id'] for t in target_values])
        if req.app_ids and any(t['app_id'] not in req.app_ids for t in target_values):
            raise ValueError('baseline_target_scope_invalid')
        if len({digest(t) for t in target_values}) != len(target_values):
            raise ValueError('baseline_target_duplicate')
        documents = _documents(db, req, parent)
        if not documents:
            raise ValueError('baseline_documents_required')
        if any(d.get('relation') == 'conflicts' for d in documents):
            raise ValueError('baseline_document_conflict')
        if any(d['completeness'] != 'complete' for d in documents):
            raise QualityError('baseline_document_incomplete', documents=incomplete_documents(db, documents),
                required_action='quality_document_save 分块合并完整正文，再用 expected_revision_id 显式重绑。未知覆盖不猜缺失 block。')
        if design:
            urls = {(db.get(DocumentRevision, d['revision_id']).source_url, target['app_id'])
                    for d in documents for target in target_values
                    if not d['app_ids'] or target['app_id'] in d['app_ids']}
            app_ids = {t['app_id'] for t in target_values}
            if any(ref['app_id'] in app_ids and (ref['url'], ref['app_id']) not in urls
                   for ref in ((req.metadata_json or {}).get('legacy_documents') or [])):
                raise ValueError('baseline_legacy_reference_incomplete')
            if any(not any(d['role'] in {'requirement', 'cases'} and
                           (not d['app_ids'] or t['app_id'] in d['app_ids']) for d in documents)
                   for t in target_values):
                raise ValueError('baseline_design_target_source_missing')
        current = {r.case_id: r for r in db.query(ProjectCase).filter_by(project_id=project_id)}
        inherited = {r.case_id: r for r in db.query(BaselineCase).filter_by(baseline_id=parent.id)} if parent else {}
        selected = set(body.case_ids) if body.case_ids is not None else (
            {cid for cid, c in current.items() if c.requirement_id == requirement_id} | set(inherited))
        selected -= set(body.excluded_case_ids)
        pins = body.case_revision_ids
        if set(pins) - selected:
            raise ValueError('baseline_case_revision_not_selected')
        if len(selected) > 10000:
            raise ValueError('baseline_case_limit')
        retired_candidates = {cid for (cid,) in db.query(CaseSourceRow.case_id).join(CaseSource,
            CaseSource.source_id == CaseSourceRow.source_id).filter(CaseSource.project_id == project_id,
                CaseSourceRow.retired_candidate == 1, CaseSourceRow.detached == 0)}
        captured = []
        for cid in sorted(selected):
            if cid in retired_candidates:
                raise ValueError('baseline_source_retirement_unresolved')
            case = current.get(cid)
            if cid in pins:
                revision = db.get(CaseRevision, pins[cid])
                if (revision is None or revision.project_id != project_id or revision.case_id != cid
                        or (revision.snapshot.get('requirement_id') != requirement_id and cid not in inherited)):
                    raise ValueError('baseline_case_revision_scope_invalid')
            elif case:
                revision = capture_case_revision(db, case, state=str((case.extra or {}).get('lifecycle') or 'active'))
            elif cid in inherited:
                revision = db.query(CaseRevision).filter_by(project_id=project_id, case_id=cid).order_by(CaseRevision.revision.desc()).first()
            else:
                raise ValueError('baseline_case_missing')
            if revision is None:
                raise ValueError('baseline_case_missing')
            if revision.state != 'active':
                if body.case_ids is not None or cid in pins:
                    raise ValueError('baseline_case_inactive')
                continue
            if case and case.requirement_id != requirement_id and cid not in inherited:
                raise ValueError('baseline_case_scope_invalid')
            snapshot = revision.snapshot
            if not any((not snapshot.get('platform') or snapshot['platform'] == t['platform']) and
                    (not snapshot.get('app_id') or snapshot['app_id'] == t['app_id']) for t in target_values):
                if body.case_ids is not None or cid in pins:
                    raise ValueError('baseline_case_target_mismatch')
                continue
            captured.append(revision)
        selected = {r.case_id for r in captured}
        rules = []
        for row in effective_rows(db, project_id):
            if row.kind != 'business_rule' or row.status != 'approved':
                continue
            if row.requirement_uid and row.requirement_uid != req.uid:
                continue
            matches = [target for target in target_values if applicable(row, feature_id=req.feature_id,
                requirement_uid=req.uid, app_id=target['app_id'], platform=target['platform'],
                env=target.get('environment', ''), build=target.get('build', ''), baseline_id='')]
            if matches:
                rules.append({'id': row.knowledge_id, 'revision_id': row.id,
                    'content_hash': row.content_hash, 'title': row.snapshot['title'], 'targets': matches})
        pin_rule_sources(db, project_id, documents, rules)
        if any(d['completeness'] != 'complete' for d in documents):
            raise QualityError('baseline_rule_source_incomplete', documents=incomplete_documents(db, documents))
        rule_ids = {row['id'] for row in rules}
        if len({r.case_id for r in body.case_rule_links}) != len(body.case_rule_links):
            raise ValueError('baseline_rule_case_duplicate')
        links = {r.case_id: list(dict.fromkeys(r.rule_ids)) for r in body.case_rule_links}
        if set(links) - selected:
            raise ValueError('baseline_rule_case_missing')
        baseline_id = prefixed('baseline')
        associations = []
        for revision in captured:
            ids = links.get(revision.case_id, list(revision.snapshot.get('business_rule_ids') or []))
            if set(ids) - rule_ids:
                raise ValueError('baseline_rule_missing')
            for rule in rules:
                if rule['id'] in ids and not any((not revision.snapshot.get('platform') or
                        revision.snapshot['platform'] == t['platform']) and (not revision.snapshot.get('app_id') or
                        revision.snapshot['app_id'] == t['app_id']) for t in rule['targets']):
                    raise ValueError('baseline_case_rule_scope_mismatch')
            associations.append(BaselineCase(baseline_id=baseline_id, case_id=revision.case_id,
                revision_id=revision.id, rule_ids=ids))
        requirement_revision = db.query(RequirementRevision).filter_by(requirement_uid=req.uid,
            revision=req.revision).one()
        manifest = bounded({'requirement_revision_id': requirement_revision.id,
            'requirement_id': req.requirement_id, 'requirement_revision': req.revision,
            'feature_id': req.feature_id, 'targets': target_values, 'documents': documents,
            'rules': rules, 'case_count': len(captured), 'script_commit': '' if design else body.script_commit.lower(),
            **({'kind': 'design', 'analysis_summary': body.analysis_summary,
                'test_conclusion': 'not_requested'} if design else {}),
            'sheet': deepcopy(body.sheet), 'notes': body.notes,
            'case_digest': digest([{'case_id': r.case_id, 'revision_id': r.id, 'hash': r.content_hash}
                for r in captured]), 'coverage': {'mapped_rules': sorted({i for r in associations for i in r.rule_ids}),
                    'unmapped_rules': sorted(rule_ids - {i for r in associations for i in r.rule_ids}),
                    'meaning': 'declared_associations_not_verified_coverage'}})
        row = QualityBaseline(id=baseline_id, project_id=project_id, feature_id=req.feature_id,
            requirement_uid=req.uid, name=body.name, parent_id=body.parent_id,
            request_id=body.request_id, request_hash=request_hash, content_hash=digest(manifest),
            manifest=manifest, created_by=actor, created_at=now())
        db.add(row)
        db.add_all(associations)
        return public(row, manifest=True)


def listing(project_id, *, requirement_id='', feature_id='', limit=50, offset=0):
    with session_scope() as db:
        project_actor(db, project_id)
        query = db.query(QualityBaseline).filter_by(project_id=project_id)
        if requirement_id:
            req = requirement_get(db, project_id, requirement_id)
            query = query.filter_by(requirement_uid=req.uid)
        if feature_id:
            query = query.filter_by(feature_id=feature_id)
        return {'items': [public(r) for r in query.order_by(QualityBaseline.created_at.desc()).offset(offset).limit(limit)],
            'total': query.count(), 'limit': limit, 'offset': offset}


def detail(project_id, baseline_id, *, limit=50, offset=0):
    with session_scope() as db:
        project_actor(db, project_id)
        row = get(db, project_id, baseline_id)
        query = db.query(BaselineCase, CaseRevision).join(CaseRevision, CaseRevision.id == BaselineCase.revision_id).filter(
            BaselineCase.baseline_id == baseline_id).order_by(BaselineCase.case_id)
        items = [{'case_id': link.case_id, 'revision_id': rev.id, 'revision': rev.revision,
            'content_hash': rev.content_hash, 'rule_ids': link.rule_ids, 'snapshot': rev.snapshot}
            for link, rev in query.offset(offset).limit(limit)]
        return {**public(row, manifest=True), 'cases': items, 'offset': offset, 'limit': limit, 'total': query.count()}


def case_history(project_id, case_id, *, limit=50, offset=0):
    with session_scope() as db:
        project_actor(db, project_id)
        case = db.query(ProjectCase).filter_by(project_id=project_id, case_id=case_id).first()
        if case:
            capture_case_revision(db, case)
            db.flush()
        query = db.query(CaseRevision).filter_by(project_id=project_id, case_id=case_id)
        return {'items': [{'id': r.id, 'revision': r.revision, 'state': r.state, 'content_hash': r.content_hash,
            'snapshot': r.snapshot, 'created_at': r.created_at} for r in query.order_by(CaseRevision.revision.desc()).offset(offset).limit(limit)],
            'total': query.count(), 'limit': limit, 'offset': offset}


def sheet_plan(project_id, baseline_id):
    import re
    with session_scope() as db:
        project_actor(db, project_id)
        row = get(db, project_id, baseline_id)
        name = re.sub(r'[\[\]:*?/\\]', '_', row.name)[:20] + '-' + row.id[-10:]
        cells = [['用例 ID', '修订 ID', '名称', '前置', '操作', '预期', '业务规则', '基线 ID']]
        for link, revision in db.query(BaselineCase, CaseRevision).join(CaseRevision,
                CaseRevision.id == BaselineCase.revision_id).filter(BaselineCase.baseline_id == baseline_id).order_by(BaselineCase.case_id):
            case = revision.snapshot
            cells.append([link.case_id, revision.id, case.get('name', ''), case.get('precondition', ''),
                case.get('steps_raw') or '\n'.join(str(v) for v in case.get('steps') or []),
                case.get('expected_raw') or '\n'.join(str(v) for v in case.get('expected') or []),
                ', '.join(link.rule_ids), row.id])
        return {'baseline_id': row.id, 'baseline_hash': row.content_hash, 'sheet_title': name,
            'cells': cells, 'external_write_performed': False, 'sheet_binding': row.manifest.get('sheet') or {}}


def export_workbook(project_id, baseline_ids):
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    import re
    def literal(value):
        if isinstance(value, str):
            if len(value) > 32767:
                raise ValueError('export_cell_too_long')
            if re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', value):
                raise ValueError('export_cell_invalid_character')
            return "'" + value if value.startswith(('=', '+', '-', '@')) else value
        return value
    workbook = Workbook()
    workbook.remove(workbook.active)
    index = workbook.create_sheet('版本索引')
    index.append(['基线 ID', '名称', '内容哈希', '脚本 commit', '创建时间'])
    for baseline_id in baseline_ids:
        plan = sheet_plan(project_id, baseline_id)
        with session_scope() as db:
            project_actor(db, project_id)
            row = get(db, project_id, baseline_id)
            index.append([literal(v) for v in [row.id, row.name, row.content_hash, row.manifest['script_commit'], row.created_at]])
        if plan['sheet_title'] in workbook.sheetnames:
            raise ValueError('export_sheet_title_conflict')
        sheet = workbook.create_sheet(plan['sheet_title'])
        for cells in plan['cells']:
            sheet.append([literal(c) for c in cells])
    for sheet in workbook:
        sheet.freeze_panes = 'A2'
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='2459A6')
        for column in sheet.columns:
            sheet.column_dimensions[column[0].column_letter].width = min(72, max(18, max(len(str(c.value or '')) for c in column[:30])+2))
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(wrap_text=True, vertical='top')
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


def execution_binding(project_id, baseline_id, context_id, *, app_id, platform, environment, surface, script_commit):
    with session_scope() as db:
        project_actor(db, project_id)
        row = get(db, project_id, baseline_id)
        if row.manifest.get('kind') == 'design':
            raise ValueError('quality_design_baseline_not_executable')
        matching = [t for t in row.manifest['targets'] if t['app_id'] == app_id and t['platform'] == platform
            and t['environment'] == environment and t.get('surface', '') == surface]
        if len(matching) != 1:
            raise ValueError('quality_target_scope_mismatch')
        if row.manifest['script_commit'] != script_commit.lower():
            raise ValueError('quality_script_revision_mismatch')
        pack_hash = ''
        if context_id:
            from mino_nexus.models.quality_context import QualityContext
            pack = db.get(QualityContext, context_id)
            if pack is None or pack.project_id != project_id or pack.baseline_id != baseline_id:
                raise ValueError('quality_context_scope_mismatch')
            pack_hash = pack.content_hash
        cases = []
        for link, revision in db.query(BaselineCase, CaseRevision).join(CaseRevision,
            CaseRevision.id == BaselineCase.revision_id).filter(BaselineCase.baseline_id == baseline_id):
            cases.append({'case_id': link.case_id, 'revision_id': revision.id,
                'content_hash': revision.content_hash,
                'external_case_no': (revision.snapshot.get('source_binding') or {}).get('external_case_no', '')})
        return {'baseline_id': row.id, 'baseline_hash': row.content_hash, 'context_id': context_id,
            'context_hash': pack_hash, 'expected_target': matching[0],
            'build_verification': 'not_verified', 'case_revisions': cases}


def validate_run_cases(project_id, binding, cases):
    from mino_nexus.models.case_revision import case_snapshot
    by_id = {ref['case_id']: ref for ref in binding['case_revisions']}
    for ref in binding['case_revisions']:
        if ref['external_case_no']:
            if ref['external_case_no'] in by_id and by_id[ref['external_case_no']]['case_id'] != ref['case_id']:
                raise ValueError('quality_case_identity_ambiguous')
            by_id[ref['external_case_no']] = ref
    with session_scope() as db:
        project_actor(db, project_id)
        for case in cases:
            ref = by_id.get(str(case.get('case_id') or ''))
            if ref is None:
                raise ValueError('quality_case_not_in_baseline')
            source = db.query(ProjectCase).filter_by(project_id=project_id, case_id=ref['case_id']).first()
            if source is None or digest(case_snapshot(source)) != ref['content_hash']:
                raise ValueError('quality_case_revision_mismatch')
            case['quality_case_revision'] = deepcopy(ref)
