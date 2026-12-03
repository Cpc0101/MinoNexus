"""Versioned quality assets shared through project membership."""
from typing import Any, Annotated, Literal
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from mino_nexus.api.deps import current_session, project_maintainer
from mino_nexus.core.http_util import ok
from mino_nexus.resources import requirement_store
from mino_nexus.knowledge import document_versions, quality_memory
from mino_nexus.casework import quality_baselines, quality_context, quality_evaluation

router = APIRouter(prefix='/project/{project_id}/quality', tags=['Quality assets'],
                   dependencies=[Depends(current_session)])
Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Commit = Annotated[str, StringConstraints(pattern=r'^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$')]


class StrictBody(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


class FeatureBody(StrictBody):
    name: Short
    description: str = Field(default='', max_length=4000)
    expected_revision: int = Field(default=0, ge=0)


class DocumentBody(StrictBody):
    request_id: str = Field(default='', max_length=200)
    title: Short
    document_id: str = Field(default='', max_length=128)
    expected_revision: int = Field(default=0, ge=0)
    source_url: str = Field(default='', max_length=2000)
    content: str = Field(default='', max_length=2_000_000)
    table: list[list[Any]] = Field(default_factory=list, max_length=10000)
    completeness: Literal['complete', 'partial', 'unknown', 'not_read', 'failed'] = 'unknown'
    provenance: dict[str, Any] = Field(default_factory=dict)
    content_offset: int | None = Field(default=None, ge=0, le=2_000_000)
    content_total_chars: int | None = Field(default=None, ge=1, le=2_000_000)
    content_sha256: str = Field(default='', pattern=r'^$|^[a-f0-9]{64}$')

    @model_validator(mode='after')
    def assembly_fields(self):
        if self.content_offset is not None:
            if not self.request_id or self.content_total_chars is None or not self.content_sha256 or self.table:
                raise ValueError('document_chunk_manifest_required')
        elif self.content_total_chars is not None or self.content_sha256:
            raise ValueError('document_chunk_offset_required')
        return self


class FigmaDocumentBody(StrictBody):
    request_id: Short
    title: Short
    url: str = Field(min_length=1, max_length=2000)
    version: str = Field(min_length=1, max_length=128)
    node_ids: list[Short] = Field(default_factory=list, max_length=20)
    node_id: str = Field(default='', max_length=128)
    document_id: str = Field(default='', max_length=128)
    expected_revision: int = Field(default=0, ge=0)


class DocumentLinkBody(StrictBody):
    revision_id: Short
    expected_revision_id: str = Field(default='', max_length=200)
    role: Literal['requirement', 'technical', 'api', 'design', 'dataset', 'decision', 'reference', 'cases']
    app_ids: list[Short] = Field(default_factory=list, max_length=100)
    relation: Literal['supplements', 'refines', 'depends_on', 'supersedes', 'conflicts'] = 'supplements'


class UnlinkBody(StrictBody):
    expected_revision_id: Short


class ImportDocumentBody(StrictBody):
    request_id: str = Field(default='', max_length=200)
    source_id: Short
    completeness: Literal['complete', 'partial', 'unknown'] = 'unknown'


class SourceRef(StrictBody):
    kind: Literal['document', 'execution', 'decision', 'code', 'case']
    verification: Literal['index_reference_only'] | None = None
    index_updated_at: str = Field(default='', max_length=80)
    index_summary_version: int | None = Field(default=None, ge=0)
    revision_id: str = Field(default='', max_length=200)
    anchor: str = Field(default='', max_length=1000)
    quote: str = Field(default='', max_length=8000)
    session_id: str = Field(default='', max_length=200)
    task_id: str = Field(default='', max_length=200)
    seq: int | None = Field(default=None, ge=0)
    reference: str = Field(default='', max_length=2000)
    author: str = Field(default='', max_length=200)
    decided_at: str = Field(default='', max_length=80)
    repository: str = Field(default='', max_length=2000)
    commit: str = Field(default='', max_length=64)
    path: str = Field(default='', max_length=2000)
    symbol: str = Field(default='', max_length=1000)


class MemoryBody(StrictBody):
    request_id: Short
    expected_revision: int = Field(default=0, ge=0)
    kind: Literal['business_rule', 'implementation', 'defect_pattern', 'strategy', 'fixture', 'correction', 'observation']
    title: Short
    content: str = Field(min_length=1, max_length=32000)
    feature_id: str = Field(default='', max_length=200)
    requirement_id: str = Field(default='', max_length=200)
    app_ids: list[Short] = Field(default_factory=list, max_length=100)
    platforms: list[Short] = Field(default_factory=list, max_length=10)
    environments: list[Short] = Field(default_factory=list, max_length=100)
    builds: list[Short] = Field(default_factory=list, max_length=100)
    baseline_ids: list[Short] = Field(default_factory=list, max_length=100)
    valid_from: str = Field(default='', max_length=80)
    valid_until: str = Field(default='', max_length=80)
    source_refs: list[SourceRef] = Field(default_factory=list, max_length=100)
    binding: dict[str, Any] = Field(default_factory=dict)
    tags: list[Short] = Field(default_factory=list, max_length=100)
    rationale: str = Field(default='', max_length=8000)


class MemoryDecision(StrictBody):
    request_id: Short
    expected_revision: int = Field(ge=1)
    action: Literal['approve', 'reject', 'retire']
    reason: str = Field(min_length=1, max_length=4000)


class DesignTarget(StrictBody):
    app_id: Short
    platform: Literal['web', 'android', 'ios', 'mac', 'win', 'pc', 'api']
    surface: str = Field(default='', max_length=200)


class Target(DesignTarget):
    environment: Short
    build: Short
    product_commit: str = Field(default='', max_length=64, pattern=r'^(?:|[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$')
    configuration_revision: str = Field(default='', max_length=200)


class CaseRuleLink(StrictBody):
    case_id: Short
    rule_ids: list[Short] = Field(default_factory=list, max_length=1000)


class BaselineFields(StrictBody):
    request_id: Short
    name: Short
    expected_requirement_revision: int = Field(ge=1)
    parent_id: str = Field(default='', max_length=200)
    case_ids: list[Short] | None = Field(default=None, max_length=10000)
    expected_design_baseline_id: str | None = Field(default=None, max_length=200)
    case_revision_ids: dict[Short, Short] = Field(default_factory=dict, max_length=10000)
    excluded_case_ids: list[Short] = Field(default_factory=list, max_length=10000)
    case_rule_links: list[CaseRuleLink] = Field(default_factory=list, max_length=10000)
    sheet: dict[str, str] = Field(default_factory=dict)
    notes: str = Field(default='', max_length=8000)


class BaselineBody(BaselineFields):
    script_commit: Commit
    targets: list[Target] = Field(min_length=1, max_length=100)


class DesignBaselineBody(BaselineFields):
    kind: Literal['design']
    targets: list[DesignTarget] = Field(min_length=1, max_length=100)
    analysis_summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]


class ContextBody(StrictBody):
    request_id: Short
    baseline_id: str = Field(default='', max_length=200)
    mode: Literal['design', 'convert_existing'] = 'design'
    app_id: str = Field(default='', max_length=200)
    platform: str = Field(default='', max_length=40)
    environment: str = Field(default='', max_length=200)
    surface: str = Field(default='', max_length=200)
    build: str = Field(default='', max_length=200)
    query: str = Field(default='', max_length=4000)
    memory_limit: int = Field(default=30, ge=1, le=200)


class CodeChange(StrictBody):
    repository: Short
    base_commit: Commit
    head_commit: Commit
    paths: list[Short] = Field(min_length=1, max_length=1000)


class ImpactBody(StrictBody):
    before_id: Short
    after_id: Short | None = None
    after_context_id: Short | None = None
    code_changes: list[CodeChange] = Field(default_factory=list, max_length=100)

    @model_validator(mode='after')
    def destination(self):
        if bool(self.after_id) == bool(self.after_context_id):
            raise ValueError('provide exactly one of after_id and after_context_id')
        return self


class DesignRouteBody(ImpactBody):
    task_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]

    @model_validator(mode='after')
    def context_only(self):
        if not self.after_context_id:
            raise ValueError('provide a frozen current design context')
        return self


class WorkbookBody(StrictBody):
    baseline_ids: list[Short] = Field(min_length=1, max_length=50)


class Assessment(StrictBody):
    case_id: Short
    accepted_without_edit: bool
    source_traceable: bool
    wrong_historical_logic: bool = False
    regression_selected: bool = False
    covered_rule_ids: list[Short] = Field(default_factory=list, max_length=1000)


class EvaluationBody(StrictBody):
    request_id: Short
    context_id: Short
    model_before: Short
    model_after: Short
    configuration_before: dict[str, Any]
    configuration_after: dict[str, Any]
    knowledge_cutoff: str = Field(default='', max_length=80)
    critical_rule_ids: list[Short] = Field(default_factory=list, max_length=1000)
    expected_impact_case_ids: list[Short] = Field(default_factory=list, max_length=10000)
    without_memory: list[Assessment] = Field(min_length=1, max_length=10000)
    with_memory: list[Assessment] = Field(min_length=1, max_length=10000)


def call(fn, *args, **kwargs):
    try:
        return ok(fn(*args, **kwargs))
    except ValueError as exc:
        code = str(exc)
        status = 404 if code.endswith('missing') else 409 if any(v in code for v in ('conflict', 'mismatch', 'immutable')) else 400
        raise HTTPException(status_code=status, detail=getattr(exc, 'detail', {'reason_code': code})) from exc


@router.get('/features')
def features(project_id: str):
    return call(requirement_store.features, project_id)


@router.post('/features', dependencies=[Depends(project_maintainer)])
def create_feature(project_id: str, body: FeatureBody):
    return call(requirement_store.save_feature, project_id, body)


@router.put('/features/{feature_id}', dependencies=[Depends(project_maintainer)])
def update_feature(project_id: str, feature_id: str, body: FeatureBody):
    return call(requirement_store.save_feature, project_id, body, feature_id)


@router.get('/requirements/{requirement_id}/history')
def requirement_history(project_id: str, requirement_id: str):
    return call(requirement_store.history, project_id, requirement_id)


@router.get('/documents')
def documents(project_id: str, document_id: str = '', requirement_id: str = '',
              limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    return call(document_versions.listing, project_id, document_id=document_id,
                requirement_id=requirement_id, limit=limit, offset=offset)


@router.post('/documents', dependencies=[Depends(project_maintainer)])
def create_document(project_id: str, body: DocumentBody):
    return call(document_versions.register, project_id, body)


@router.post('/documents/figma', dependencies=[Depends(project_maintainer)])
def import_figma(project_id: str, body: FigmaDocumentBody, sess: dict = Depends(current_session)):
    import json
    import re
    from mino_nexus.api.rRuntime import _read_plugin
    from mino_nexus.core.database import session_scope
    from mino_nexus.platform.quality_access import project_actor
    from mino_nexus.models.document_revision import DocumentRevision
    from mino_nexus.knowledge.product_context import validate_snapshot, requested_scope
    from mino_nexus.contract.quality import digest
    request_hash = digest(body.model_dump())
    with session_scope() as db:
        project_actor(db, project_id)
        previous = db.query(DocumentRevision).filter_by(project_id=project_id, request_id=body.request_id).first()
        if previous:
            if (previous.provenance or {}).get('import_request_hash') != request_hash:
                raise HTTPException(409, detail={'reason_code': 'document_request_conflict'})
            return ok(document_versions.public(previous))
    try:
        file_key, roots = requested_scope(body.url, body.node_ids)
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', body.version):
            raise ValueError('figma_version_invalid')
    except ValueError as exc:
        raise HTTPException(422, detail={'reason_code': str(exc)}) from exc
    data = _read_plugin('mcp', 'figma', 'plugin.mcp.figma',
        {'action': 'document_snapshot', 'operation': 'snapshot', 'url': body.url,
         'version': body.version, 'node_ids': body.node_ids}, body.node_id, sess)
    try:
        snapshot = validate_snapshot(data.get('snapshot'))
        if snapshot['file_key'] != file_key or set(snapshot['scope']['root_ids']) != set(roots):
            raise ValueError('figma_snapshot_source_mismatch')
        if snapshot['version'] != body.version:
            raise ValueError('figma_version_mismatch')
        value = DocumentBody(request_id=body.request_id, title=body.title, source_url=body.url,
            document_id=body.document_id, expected_revision=body.expected_revision,
            content=json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
            completeness='complete', provenance={'kind': 'figma', 'version': snapshot['version'],
                'file_key': snapshot['file_key'], 'scope': snapshot['scope'],
                'snapshot_hash': snapshot['content_hash'], 'import_request_hash': request_hash,
                'test_result': 'not_executed'})
    except ValueError as exc:
        raise HTTPException(422, detail={'reason_code': str(exc)}) from exc
    return call(document_versions.register, project_id, value)


@router.post('/documents/import', dependencies=[Depends(project_maintainer)])
def import_document(project_id: str, body: ImportDocumentBody):
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.doc_library import DocSource
    from mino_nexus.models.project import App
    from mino_nexus.platform.quality_access import project_actor
    from mino_nexus.knowledge import doc_store, doc_ingest
    try:
        with session_scope() as db:
            actor = project_actor(db, project_id)
            source = db.get(DocSource, body.source_id)
            app = db.get(App, source.app_id) if source else None
            if source is None or source.owner_user_id != actor or not (
                    source.project_id == project_id or app and app.project_id == project_id):
                raise ValueError('document_missing')
            path = doc_store.docs_dir(source.app_id, source.id) / ('original.pdf' if source.file_type == 'pdf' else 'original.md')
            if not path.is_file():
                raise ValueError('document_original_missing')
            original = path.read_bytes()
            filename = source.original_filename
            content = doc_ingest.extract_text(source.file_type, original)
            value = DocumentBody(request_id=body.request_id, title=source.title, content=content, source_url=source.source_url,
                completeness=body.completeness, provenance={'kind': 'library', 'source_id': source.id,
                    'original_hash': source.content_hash})
        return call(document_versions.register, project_id, value, original=original, filename=filename)
    except ValueError as exc:
        raise HTTPException(404 if str(exc).endswith('missing') else 400, detail={'reason_code': str(exc)}) from exc


@router.post('/documents/upload', dependencies=[Depends(project_maintainer)])
def upload_document(project_id: str, file: UploadFile = File(...), title: str = Form(''),
                    completeness: str = Form('unknown'), source_url: str = Form(''), request_id: str = Form('')):
    from mino_nexus.knowledge.doc_ingest import detect_file_type, extract_text
    data = file.file.read(32*1024*1024+1)
    if len(data) > 32*1024*1024:
        raise HTTPException(400, detail={'reason_code': 'document_file_too_large'})
    kind = detect_file_type(file.filename or '')
    if not kind:
        raise HTTPException(400, detail={'reason_code': 'document_file_type_invalid'})
    try:
        value = DocumentBody(request_id=request_id, title=title or file.filename or '文档', content=extract_text(kind, data),
            source_url=source_url, completeness=completeness,
            provenance={'kind': 'upload', 'filename': file.filename, 'original_hash': __import__('hashlib').sha256(data).hexdigest()})
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    return call(document_versions.register, project_id, value, original=data, filename=file.filename or '')


@router.get('/documents/{revision_id}/original')
def original_document(project_id: str, revision_id: str):
    from urllib.parse import quote
    try:
        data, filename, kind = document_versions.original_file(project_id, revision_id)
    except ValueError as exc:
        raise HTTPException(404 if str(exc).endswith('missing') else 409, detail={'reason_code': str(exc)}) from exc
    return Response(data, media_type='application/pdf' if kind == 'pdf' else 'text/markdown; charset=utf-8',
        headers={'Content-Disposition': "attachment; filename*=UTF-8''" + quote(filename, safe='')})


@router.get('/documents/{revision_id}')
def document(project_id: str, revision_id: str, section: Literal['content', 'table'] = 'content',
             offset: int = Query(0, ge=0), limit: int = Query(10000, ge=1, le=20000)):
    return call(document_versions.detail, project_id, revision_id, section=section,
                offset=offset, limit=min(limit, 100) if section == 'table' else limit)


@router.get('/requirements/{requirement_id}/documents')
def document_links(project_id: str, requirement_id: str):
    return call(document_versions.links, project_id, requirement_id)


@router.post('/requirements/{requirement_id}/documents', dependencies=[Depends(project_maintainer)])
def attach_document(project_id: str, requirement_id: str, body: DocumentLinkBody):
    return call(document_versions.attach, project_id, requirement_id, body)


@router.post('/requirements/{requirement_id}/documents/{link_id}/unlink', dependencies=[Depends(project_maintainer)])
def unlink_document(project_id: str, requirement_id: str, link_id: str, body: UnlinkBody):
    return call(document_versions.unlink, project_id, requirement_id, link_id, body.expected_revision_id)


@router.get('/memories')
def memories(project_id: str, feature_id: str = '', requirement_id: str = '', kind: str = '',
             status: str = '', q: str = '', limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    return call(quality_memory.listing, project_id, feature_id=feature_id, requirement_id=requirement_id,
                kind=kind, status=status, query=q, limit=limit, offset=offset)


@router.post('/memories', dependencies=[Depends(project_maintainer)])
def propose_memory(project_id: str, body: MemoryBody):
    return call(quality_memory.propose, project_id, body)


@router.put('/memories/{memory_id}', dependencies=[Depends(project_maintainer)])
def revise_memory(project_id: str, memory_id: str, body: MemoryBody):
    return call(quality_memory.propose, project_id, body, memory_id)


@router.post('/memories/{memory_id}/decision', dependencies=[Depends(project_maintainer)])
def decide_memory(project_id: str, memory_id: str, body: MemoryDecision):
    return call(quality_memory.decide, project_id, memory_id, body)


@router.get('/memories/{memory_id}/history')
def memory_history(project_id: str, memory_id: str):
    return call(quality_memory.history, project_id, memory_id)


@router.post('/requirements/{requirement_id}/baselines', dependencies=[Depends(project_maintainer)])
def publish_baseline(project_id: str, requirement_id: str, body: BaselineBody | DesignBaselineBody):
    return call(quality_baselines.publish, project_id, requirement_id, body)


@router.get('/baselines')
def baselines(project_id: str, requirement_id: str = '', feature_id: str = '',
              limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    return call(quality_baselines.listing, project_id, requirement_id=requirement_id,
                feature_id=feature_id, limit=limit, offset=offset)


@router.get('/baselines/{baseline_id}')
def baseline(project_id: str, baseline_id: str, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    return call(quality_baselines.detail, project_id, baseline_id, limit=limit, offset=offset)


@router.get('/baselines/{baseline_id}/sheet-plan')
def baseline_sheet(project_id: str, baseline_id: str):
    return call(quality_baselines.sheet_plan, project_id, baseline_id)


@router.post('/baselines/export')
def export_baselines(project_id: str, body: WorkbookBody):
    try:
        data = quality_baselines.export_workbook(project_id, list(dict.fromkeys(body.baseline_ids)))
    except ValueError as exc:
        raise HTTPException(404 if str(exc).endswith('missing') else 400, detail=str(exc)) from exc
    return Response(data, media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': 'attachment; filename="quality-baselines.xlsx"'})


@router.get('/cases/{case_id}/history')
def case_history(project_id: str, case_id: str, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    return call(quality_baselines.case_history, project_id, case_id, limit=limit, offset=offset)


@router.get('/source-snapshots/{read_id}')
def source_snapshot(project_id: str, read_id: str, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
    from mino_nexus.platform.quality_access import project_actor
    def read():
        with session_scope() as db:
            project_actor(db, project_id)
            row = db.get(CaseSourceSnapshot, read_id)
            if row is None or row.project_id != project_id:
                raise ValueError('source_snapshot_missing')
            return {'read_id': row.read_id, 'source_id': row.source_id, 'generation': row.generation,
                'content_hash': row.content_hash, 'configuration': row.configuration, 'created_at': row.created_at,
                'items': row.rows[offset:offset+limit], 'total': len(row.rows),
                'offset': offset, 'limit': limit, 'complete': offset+limit >= len(row.rows)}
    return call(read)


@router.post('/requirements/{requirement_id}/context', dependencies=[Depends(project_maintainer)])
def build_context(project_id: str, requirement_id: str, body: ContextBody):
    return call(quality_context.build, project_id, requirement_id, body)


@router.get('/contexts/{context_id}')
def context(project_id: str, context_id: str, section: str = '', offset: int = Query(0, ge=0),
            limit: int = Query(20, ge=1, le=100)):
    return call(quality_context.detail, project_id, context_id, section=section, offset=offset, limit=limit)


@router.post('/impact')
def impact(project_id: str, body: ImpactBody):
    return call(quality_context.impact, project_id, body)


@router.post('/design-route', dependencies=[Depends(project_maintainer)])
def design_route(project_id: str, body: DesignRouteBody):
    from mino_nexus.assistant import agent_tasks
    from mino_nexus.contract.ownership import current_user_id
    from mino_nexus.contract.quality import digest

    def resolve():
        result = quality_context.impact(project_id, body)
        decision = result['design_decision']
        if decision is None:
            raise ValueError('design_route_requires_design_baseline')
        if decision == 'reuse_design':
            return {**result, 'baseline_id': result['before_id'], 'task': None}
        scope = ' | '.join((result['requirement_id'], result['before_id'], result['after_context_id'],
                            digest([entry.model_dump() for entry in body.code_changes])))
        task = agent_tasks.create(current_user_id(), body.task_id, '需求变更：' + result['requirement_id'],
                                  project_id, scope=scope,
                                  activity_plan=['impact_analysis', 'analysis', 'case_design'])
        if (task.get('presentation') or {}).get('scope') != scope:
            raise ValueError('design_route_task_scope_conflict')
        return {**result, 'task': task}

    return call(resolve)


@router.post('/evaluations', dependencies=[Depends(project_maintainer)])
def evaluate(project_id: str, body: EvaluationBody):
    return call(quality_evaluation.record, project_id, body)


@router.get('/evaluations')
def evaluations(project_id: str, limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0)):
    return call(quality_evaluation.listing, project_id, limit=limit, offset=offset)
