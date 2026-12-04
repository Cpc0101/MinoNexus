"""Authenticated native delivery, standards and defect revisions."""
from typing import Any, Literal
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from mino_nexus.api.deps import current_session
from mino_nexus.core.http_util import ok
from mino_nexus.casework import quality_standards, native_deliveries
from mino_nexus.contract.native_integrations import entries

router = APIRouter(dependencies=[Depends(current_session)])


class StrictBody(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)


class ProfileBody(StrictBody):
    request_id: str = Field(min_length=1, max_length=128)
    profile_id: str = Field(default='', max_length=128)
    expected_revision: int = Field(default=0, ge=0)
    kind: Literal['case', 'defect']
    name: str = Field(min_length=1, max_length=200)
    reference: str = Field(default='', max_length=2000)
    personal: bool = False
    rules: dict[str, Any]


class SelectBody(StrictBody):
    kind: Literal['case', 'defect']
    profile_id: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1)
    personal: bool = False


class ValidateBody(StrictBody):
    kind: Literal['case', 'defect']
    profile_id: str = Field(default='', max_length=128)
    revision: int | None = Field(default=None, ge=1)
    content: dict[str, Any]
    operation: Literal['create', 'update', 'archive', 'restore', 'close', 'reopen'] = 'create'
    reason: str = Field(default='', max_length=4000)


class ArtifactBody(StrictBody):
    request_id: str = Field(min_length=1, max_length=128)
    artifact_id: str = Field(default='', max_length=128)
    expected_revision: int = Field(default=0, ge=0)
    operation: Literal['create', 'update', 'archive', 'restore', 'close', 'reopen'] = 'create'
    content: dict[str, Any] | None = None
    profile_id: str = Field(default='', max_length=128)
    profile_revision: int | None = Field(default=None, ge=1)
    reason: str = Field(default='', max_length=4000)


class NativeSourceBody(StrictBody):
    request_id: str = Field(min_length=1, max_length=128)
    provider: Literal['lark', 'meego', 'figma', 'custom']
    source_ref: str = Field(min_length=1, max_length=2000)
    source_revision: str = Field(min_length=1, max_length=200)
    content_hash: str = Field(pattern='^[a-f0-9]{64}$')
    completeness: Literal['complete', 'partial', 'unknown']
    expected_units: list[str] = Field(max_length=1000)
    table: list[list[Any]] = Field(max_length=10000)
    columns: dict[str, int]
    header_rows: int = Field(default=1, ge=0, le=100)
    requirement_id: str = Field(default='', max_length=128)
    app_id: str = Field(default='', max_length=200)
    platform: str = Field(default='', max_length=20)
    provenance: dict[str, Any] = Field(default_factory=dict)
    source_id: str = Field(default='', max_length=128)
    expected_generation: int = Field(default=0, ge=0)
    confirm_rebind: bool = False


class WriteReceiptBody(StrictBody):
    verdict: Literal['', 'passed', 'failed', 'blocked'] = ''
    workflow_id: str = Field(default='', max_length=128)
    case_id: str = Field(default='', max_length=128)
    receipt_set_hash: str = Field(default='', pattern='^$|^[a-f0-9]{64}$')
    reconciles_request_id: str = Field(default='', max_length=128)
    request_id: str = Field(min_length=1, max_length=128)
    provider: Literal['lark', 'meego', 'figma', 'custom']
    source_ref: str = Field(min_length=1, max_length=2000)
    operation: Literal['create', 'update', 'delete', 'archive']
    status: Literal['verified', 'unknown', 'failed']
    write_reference: str = Field(default='', max_length=2000)
    readback_reference: str = Field(default='', max_length=2000)
    expected_hash: str = Field(default='', pattern='^$|^[a-f0-9]{64}$')
    actual_hash: str = Field(default='', pattern='^$|^[a-f0-9]{64}$')


def invoke(fn, *args):
    try:
        return ok(fn(*args))
    except ValueError as exc:
        code = str(exc)
        raise HTTPException(404 if code.endswith('missing') else 409 if 'conflict' in code else 422, detail=code) from exc


@router.get('/integrations')
def integration_entries(project_id: str):
    def run():
        quality_standards.listing(project_id)
        return entries()
    return invoke(run)


@router.get('/standards')
def list_standards(project_id: str):
    return invoke(quality_standards.listing, project_id)


@router.post('/standards')
def save_standard(project_id: str, body: ProfileBody):
    return invoke(quality_standards.save, project_id, body.model_dump())


@router.post('/standards/select')
def select_standard(project_id: str, body: SelectBody):
    return invoke(quality_standards.select, project_id, body.model_dump())


@router.post('/standards/validate')
def validate_standard(project_id: str, body: ValidateBody):
    from mino_nexus.core.database import session_scope
    from mino_nexus.platform.quality_access import project_actor
    from mino_nexus.contract.quality_standards import validate
    def run():
        with session_scope() as db:
            actor = project_actor(db, project_id)
            profile = quality_standards.resolve(db, project_id, actor, body.kind, body.profile_id, body.revision)
            return validate(profile, body.content, body.operation, body.reason)
    return invoke(run)


@router.get('/defects')
def list_defects(project_id: str):
    return invoke(quality_standards.artifacts, project_id)


@router.get('/defects/{artifact_id}')
def defect_history(project_id: str, artifact_id: str):
    return invoke(quality_standards.artifacts, project_id, artifact_id)


@router.post('/defects')
def save_defect(project_id: str, body: ArtifactBody):
    return invoke(quality_standards.artifact_save, project_id, body.model_dump())


@router.post('/external/sources')
def receive_source(project_id: str, body: NativeSourceBody):
    return invoke(native_deliveries.source, project_id, body.model_dump())


@router.get('/external/receipts/{request_id}')
def delivery_receipt(project_id: str, request_id: str):
    return invoke(native_deliveries.get, project_id, request_id)


@router.post('/external/writes')
def receive_write(project_id: str, body: WriteReceiptBody):
    from mino_nexus.assistant.native_writebacks import receive
    return invoke(receive, project_id, body.model_dump())


class StandardCaseBody(StrictBody):
    request_id: str = Field(min_length=1, max_length=128)
    case_id: str = Field(default='', max_length=128)
    expected_updated_at: str = Field(default='', max_length=80)
    requirement_id: str = Field(default='', max_length=128)
    profile_id: str = Field(default='', max_length=128)
    profile_revision: int | None = Field(default=None, ge=1)
    content: dict[str, Any]
    reason: str = Field(default='', max_length=4000)


class CaseLifecycleBody(StrictBody):
    expected_updated_at: str = Field(min_length=1, max_length=80)
    operation: Literal['archive', 'restore']
    reason: str = Field(min_length=1, max_length=4000)


@router.post('/cases')
def save_standard_case(project_id: str, body: StandardCaseBody):
    return invoke(quality_standards.save_case, project_id, body.model_dump())


@router.post('/cases/{case_id}/lifecycle')
def standard_case_lifecycle(project_id: str, case_id: str, body: CaseLifecycleBody):
    return invoke(quality_standards.case_lifecycle, project_id, case_id, body.model_dump())
