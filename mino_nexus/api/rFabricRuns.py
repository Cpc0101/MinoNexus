from __future__ import annotations

import asyncio
import os
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from mino_nexus.api.deps import current_session, require_project_read, require_project_write
from mino_nexus.casework import fabric_run_store
from mino_nexus.core.http_util import bearer, ok
from mino_nexus.core.url_norm import canonical_origin
from mino_nexus.loop import fabric_dispatch
from mino_nexus.platform import auth_store
from mino_nexus.resources import artifact_store, ccg_fabric, project_store, s3_store

router = APIRouter(prefix=fabric_dispatch.FABRIC_PREFIX, tags=["FabricRuns"])


class FabricWorkflowRef(BaseModel):
    workflow_id: str = Field(min_length=1, max_length=128)
    surface: str | None = Field(default=None, max_length=200)
    build: str | None = Field(default=None, max_length=200)
    inputs_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class FabricRunCreateRequest(BaseModel):
    client_request_id: str
    project_id: str = ""
    app_id: str | None = None
    env_name: str | None = None
    repo_url: str = ""
    revision: str = Field(pattern=fabric_dispatch.REVISION_PATTERN)
    platform: str
    device_id: str
    cases: list[Annotated[str, Field(pattern=fabric_dispatch.CASE_PATTERN)]] = Field(min_length=1, max_length=64)
    base_url: str | None = None
    bundle_id: str | None = None
    app_path: str | None = None
    desktop_driver: str | None = None
    account_id: str | None = None
    parent_run_id: str | None = None
    requirement_uid: str | None = None
    stage_tag: str | None = None
    timeout_seconds: int = Field(default=3600, gt=0)
    notify_lark: bool = True
    workflow: FabricWorkflowRef | None = None

    @field_validator("repo_url")
    @classmethod
    def validate_repo(cls, value: str) -> str:
        if not value:
            return ""
        return fabric_dispatch.validate_repo_url(value)


def _fabric_error(exc: ccg_fabric.FabricError) -> HTTPException:
    status = exc.status_code if 400 <= exc.status_code <= 599 else 502
    return HTTPException(status, detail={"code": exc.code, "message": exc.message})


def _owned_run(run_id: str, sess: dict = Depends(current_session)) -> dict:
    try:
        return fabric_dispatch.owned_run(str(sess["user_id"]), run_id)
    except LookupError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


def _artifact_response(request: Request, artifact: dict) -> dict:
    url = request.url_for("download_fabric_artifact", run_id=artifact["run_id"], artifact_id=artifact["artifact_id"])
    return {**artifact, "url": url.path}


@router.get("/devices")
def list_devices(_sess: dict = Depends(current_session)):
    enabled = ccg_fabric.is_configured()
    try:
        devices = ccg_fabric.list_devices() if enabled else []
    except ccg_fabric.FabricError as exc:
        raise _fabric_error(exc) from exc
    return ok({"enabled": enabled, "devices": devices})


@router.get("/project-defaults")
def get_project_defaults(
    project_id: str = Query(..., min_length=1),
    app_id: str = Query(default=""),
    sess: dict = Depends(current_session),
):
    pid = project_id.strip()
    require_project_read(pid, sess)
    return ok(fabric_dispatch.project_defaults(pid, app_id.strip(), str(sess["user_id"])))


@router.post("/runs")
def create_run(body: FabricRunCreateRequest, request: Request, sess: dict = Depends(current_session)):
    payload = body.model_dump(exclude_none=False)
    if payload.get("workflow") is not None:
        payload["workflow"] = {k: v for k, v in payload["workflow"].items() if v is not None}
    else:
        payload.pop("workflow", None)
    pid = str(payload.get("project_id") or "").strip()
    aid = str(payload.get("app_id") or "").strip()
    if not pid and aid:
        app = project_store.find_app(aid)
        if not app or not str(app.get("project_id") or "").strip():
            raise HTTPException(404, detail="Project not found")
        pid = str(app["project_id"]).strip()
        payload["project_id"] = pid
    if pid:
        require_project_write(pid, sess)
    configured = (os.environ.get("MINO_NEXUS_PUBLIC_URL") or os.environ.get("MINO_PUBLIC_URL") or "").strip()
    origin = canonical_origin(configured or str(request.base_url.replace(path="/")))
    public_base_url = origin + request.scope.get("root_path", "") if origin else ""
    try:
        run = fabric_dispatch.start_run(str(sess["user_id"]), payload, public_base_url)
    except fabric_dispatch.RunConflict as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    except ccg_fabric.FabricError as exc:
        raise _fabric_error(exc) from exc
    return ok({"run": run})


class FabricCaseResultsRequest(BaseModel):
    app_id: str
    case_ids: list[str] = Field(default_factory=list)
    history_limit: int = Field(default=10, ge=1, le=50)


@router.post("/case-results")
def case_results(body: FabricCaseResultsRequest, sess: dict = Depends(current_session)):
    app = project_store.find_app(body.app_id)
    if not app or not str(app.get("project_id") or "").strip():
        raise HTTPException(404, detail="App not found")
    require_project_read(str(app["project_id"]).strip(), sess)
    return ok({"items": fabric_run_store.last_case_results(body.app_id, body.case_ids)})


@router.get("/runs")
def list_runs(
    project_id: str | None = None,
    limit: int | None = Query(default=None, ge=1, le=200),
    sess: dict = Depends(current_session),
):
    return ok({"runs": fabric_run_store.list_runs(str(sess["user_id"]), project_id, limit=limit)})


@router.get("/runs/{run_id}")
def get_run(request: Request, run: dict = Depends(_owned_run)):
    artifacts = artifact_store.list_artifacts(run["run_id"])
    return ok({"run": {**run, "artifacts": [_artifact_response(request, artifact) for artifact in artifacts]}})


class FabricJobCallbackRequest(BaseModel):
    job_id: str | None = None
    status: str
    exit_code: int | None = None
    stdout_tail: str | None = None
    stdout: str | None = None
    receipt: dict | None = None
    error_message: str | None = None


_MAX_CALLBACK_BODY_BYTES = 2 * 1024 * 1024


@router.post("/runs/{run_id}/callback", name="fabric_run_callback")
async def job_callback(
    run_id: str,
    request: Request,
    authorization: str = Header(default=""),
    x_fabric_signature: str = Header(default=""),
    x_fabric_timestamp: str = Header(default=""),
):
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > _MAX_CALLBACK_BODY_BYTES:
                raise HTTPException(413, detail="Callback payload exceeds 2 MiB limit")
        except ValueError:
            pass
    raw_body = await request.body()
    if len(raw_body) > _MAX_CALLBACK_BODY_BYTES:
        raise HTTPException(413, detail="Callback payload exceeds 2 MiB limit")
    authed = False
    if authorization.strip().lower().startswith("bearer "):
        authed = await asyncio.to_thread(
            fabric_run_store.verify_callback_token, run_id, bearer(authorization),
        )
    if not authed and x_fabric_signature:
        authed = fabric_dispatch.verify_callback_signature(raw_body, x_fabric_signature, x_fabric_timestamp)
    if not authed:
        raise HTTPException(
            401,
            detail="Invalid Fabric callback credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        body = FabricJobCallbackRequest.model_validate_json(raw_body)
    except Exception as exc:
        raise HTTPException(400, detail=f"Invalid callback payload: {exc}") from exc
    try:
        result = await asyncio.to_thread(fabric_dispatch.handle_job_callback, run_id, body.model_dump())
    except LookupError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except fabric_dispatch.RunConflict as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    return ok(result)


@router.post("/runs/{run_id}/cancel")
def cancel_run(run_id: str, sess: dict = Depends(current_session)):
    try:
        run = fabric_dispatch.cancel_run(str(sess["user_id"]), run_id)
    except LookupError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ccg_fabric.FabricError as exc:
        raise _fabric_error(exc) from exc
    return ok({"run": run})


@router.post("/runs/{run_id}/secrets")
def fetch_run_secrets(run_id: str, response: Response, authorization: str = Header(default="")):
    if not authorization.strip().lower().startswith("bearer "):
        raise HTTPException(401, detail="Invalid Fabric upload token", headers={"WWW-Authenticate": "Bearer"})
    response.headers["Cache-Control"] = "no-store"
    try:
        return ok(fabric_dispatch.fetch_run_secrets(run_id, bearer(authorization)))
    except PermissionError as exc:
        raise HTTPException(401, detail=str(exc), headers={"WWW-Authenticate": "Bearer"}) from exc
    except fabric_dispatch.RunConflict as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(409, detail=str(exc)) from exc


class RuntimeAccountLeaseRequest(BaseModel):
    account_id: str | None = None
    role: str | None = None
    template_id: str | None = None
    env: str | None = None
    app_id: str | None = None
    facets: dict[str, Any] | None = None
    lifecycle: str | None = None
    slot: str = "default"
    ttl_seconds: int = Field(default=900, ge=60, le=7200)


class RuntimeAccountReleaseRequest(BaseModel):
    account_id: str | None = None
    slot: str = "default"
    tainted: bool = False
    reason: str = ""


class RuntimeAccountOtpRequest(BaseModel):
    account_id: str | None = None
    slot: str = "default"
    env_profile: str | None = None
    env_surface: str = ""
    since_ts: float | None = None
    lookback_seconds: int = Field(default=600, ge=10, le=86400)
    timeout_ms: int = Field(default=15000, ge=1000, le=45000)
    poll_interval_ms: int = Field(default=2000, ge=500, le=10000)
    subject_contains: str = ""
    from_allowlist: list[str] = Field(default_factory=list)


class RuntimeAuthGetRequest(BaseModel):
    account_id: str | None = None
    slot: str = "default"
    origin: str
    surface: str = ""


class RuntimeAuthSaveRequest(BaseModel):
    account_id: str | None = None
    slot: str = "default"
    origin: str
    surface: str = ""
    ttl_seconds: int = Field(default=3600, ge=60, le=604800)
    storage_state: dict[str, Any]
    session_storage: dict[str, dict[str, str]] = Field(default_factory=dict)
    identity_field: str | None = None
    identity_value: str | None = None


class RuntimeAuthInvalidateRequest(BaseModel):
    account_id: str | None = None
    slot: str = "default"
    origin: str
    surface: str = ""
    revision: str


def _require_bearer_token(authorization: str) -> str:
    if not authorization.strip().lower().startswith("bearer "):
        raise HTTPException(401, detail="Invalid Fabric upload token", headers={"WWW-Authenticate": "Bearer"})
    token = bearer(authorization)
    if not token:
        raise HTTPException(401, detail="Invalid Fabric upload token", headers={"WWW-Authenticate": "Bearer"})
    return token


def _call_runtime(response: Response, fn, *args, **kwargs):
    response.headers["Cache-Control"] = "no-store"
    try:
        return ok(fn(*args, **kwargs))
    except PermissionError as exc:
        raise HTTPException(401, detail=str(exc), headers={"WWW-Authenticate": "Bearer"}) from exc
    except LookupError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except fabric_dispatch.RunConflict as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@router.post("/runs/{run_id}/runtime/account/lease")
def runtime_account_lease(
    run_id: str,
    body: RuntimeAccountLeaseRequest,
    response: Response,
    authorization: str = Header(default=""),
):
    token = _require_bearer_token(authorization)
    return _call_runtime(
        response,
        fabric_dispatch.lease_runtime_account,
        run_id,
        token,
        **body.model_dump(),
    )


@router.post("/runs/{run_id}/runtime/account/release")
def runtime_account_release(
    run_id: str,
    body: RuntimeAccountReleaseRequest,
    response: Response,
    authorization: str = Header(default=""),
):
    token = _require_bearer_token(authorization)
    return _call_runtime(
        response,
        fabric_dispatch.release_runtime_account,
        run_id,
        token,
        **body.model_dump(),
    )


@router.post("/runs/{run_id}/runtime/account/otp")
def runtime_account_otp(
    run_id: str,
    body: RuntimeAccountOtpRequest,
    response: Response,
    authorization: str = Header(default=""),
):
    token = _require_bearer_token(authorization)
    return _call_runtime(
        response,
        fabric_dispatch.resolve_runtime_account_otp,
        run_id,
        token,
        **body.model_dump(),
    )


@router.post("/runs/{run_id}/runtime/auth/get")
def runtime_auth_get(
    run_id: str,
    body: RuntimeAuthGetRequest,
    response: Response,
    authorization: str = Header(default=""),
):
    token = _require_bearer_token(authorization)
    return _call_runtime(
        response,
        fabric_dispatch.get_runtime_auth_snapshot,
        run_id,
        token,
        **body.model_dump(),
    )


@router.post("/runs/{run_id}/runtime/auth/save")
def runtime_auth_save(
    run_id: str,
    body: RuntimeAuthSaveRequest,
    response: Response,
    authorization: str = Header(default=""),
):
    token = _require_bearer_token(authorization)
    return _call_runtime(
        response,
        fabric_dispatch.save_runtime_auth_snapshot,
        run_id,
        token,
        **body.model_dump(),
    )


@router.post("/runs/{run_id}/runtime/auth/invalidate")
def runtime_auth_invalidate(
    run_id: str,
    body: RuntimeAuthInvalidateRequest,
    response: Response,
    authorization: str = Header(default=""),
):
    token = _require_bearer_token(authorization)
    return _call_runtime(
        response,
        fabric_dispatch.invalidate_runtime_auth_snapshot,
        run_id,
        token,
        **body.model_dump(),
    )


class FabricArtifactPresignRequest(BaseModel):
    case_id: str
    name: str
    mime: str
    sha256: str
    size: int = Field(ge=0)


def _require_upload_token(run_id: str, authorization: str):
    if (not authorization.strip().lower().startswith("bearer ")
            or not fabric_run_store.verify_upload_token(run_id, bearer(authorization))):
        raise HTTPException(401, detail="Invalid Fabric upload token", headers={"WWW-Authenticate": "Bearer"})


def _storage_admin(sess: dict = Depends(current_session)):
    if not auth_store.is_admin_role(str(sess.get("role") or "")):
        raise HTTPException(403, detail="Admin role required")


@router.get("/storage/status")
def storage_status(_admin=Depends(_storage_admin)):
    return ok(artifact_store.storage_status())


@router.post("/storage/verify")
def verify_storage(_admin=Depends(_storage_admin)):
    if not s3_store.is_configured():
        return ok({"verified": True, **artifact_store.storage_status()})
    try:
        return ok({"verified": True, **s3_store.verify_connectivity()})
    except (RuntimeError, ValueError, OSError) as exc:
        raise HTTPException(502, detail=str(exc)) from exc


@router.post("/runs/{run_id}/artifacts/presign")
def presign_artifact(run_id: str, body: FabricArtifactPresignRequest, request: Request,
                     authorization: str = Header(default="")):
    _require_upload_token(run_id, authorization)
    try:
        if not s3_store.is_configured() or not s3_store.allow_direct_client_access():
            artifact_store.validate_upload(run_id, body.name, body.mime, body.sha256, body.size)
            url = request.url_for("upload_fabric_artifact", run_id=run_id)
            return ok({"mode": "multipart", "upload_url": url.path})
        result = artifact_store.create_presigned_upload(run_id, **body.model_dump())
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    artifact_id = result["artifact"]["artifact_id"]
    commit = request.url_for("commit_fabric_artifact", run_id=run_id, artifact_id=artifact_id)
    return ok({"mode": "presigned_put", "artifact_id": artifact_id,
               "upload_url": result["upload"]["url"], "headers": result["upload"]["headers"],
               "commit_url": commit.path})


@router.post("/runs/{run_id}/artifacts/{artifact_id}/commit", name="commit_fabric_artifact")
def commit_artifact(run_id: str, artifact_id: str, request: Request, authorization: str = Header(default="")):
    _require_upload_token(run_id, authorization)
    try:
        artifact = artifact_store.commit_presigned_upload(run_id, artifact_id)
    except LookupError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    except (RuntimeError, OSError) as exc:
        raise HTTPException(502, detail="Artifact storage unavailable") from exc
    return ok(_artifact_response(request, artifact))


@router.post("/runs/{run_id}/artifacts", name="upload_fabric_artifact")
def upload_artifact(
    run_id: str, request: Request, case_id: str = Form(...), name: str = Form(...),
    mime: str = Form(...), sha256: str = Form(...), file: UploadFile = File(...),
    authorization: str = Header(default=""),
):
    _require_upload_token(run_id, authorization)
    try:
        if file.size is not None and file.size > artifact_store.MAX_ARTIFACT_SIZE:
            raise ValueError("Artifact exceeds 64 MiB")
        artifact = artifact_store.save_artifact(run_id, case_id, name, mime, sha256, file.file)
    except RuntimeError as exc:
        raise HTTPException(502, detail="Artifact storage unavailable") from exc
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    return ok(_artifact_response(request, artifact))


@router.get("/runs/{run_id}/artifacts/{artifact_id}", name="download_fabric_artifact")
def download_artifact(artifact_id: str, inline: int = Query(0, ge=0, le=1),
                      redirect: int = Query(0, ge=0, le=1), run: dict = Depends(_owned_run)):
    missing = HTTPException(404, detail="Fabric artifact not found")
    try:
        artifact = artifact_store.get_artifact(run["run_id"], artifact_id)
    except ValueError as exc:
        raise missing from exc
    if artifact and artifact["status"] == "evicted":
        raise HTTPException(410, detail="Artifact expired or evicted by retention quota")
    if not artifact or artifact["status"] != "ready":
        raise missing

    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'",
        "Cache-Control": "private, no-store",
    }
    if artifact["storage_backend"] == "s3":
        key = artifact["storage_key"]
        try:
            if redirect and s3_store.allow_direct_client_access():
                url = s3_store.presign_get(key, artifact["name"], inline=bool(inline))
                return RedirectResponse(url, status_code=307, headers={"Cache-Control": "private, no-store"})
            stream = s3_store.open_object(key)
        except FileNotFoundError as exc:
            raise missing from exc
        except (RuntimeError, OSError) as exc:
            raise HTTPException(502, detail="Artifact storage unavailable") from exc

        headers["Content-Disposition"] = s3_store.content_disposition(artifact["name"], bool(inline))
        return _ArtifactStream(stream, media_type=artifact["mime"], headers=headers)

    try:
        path = artifact_store.resolve_artifact_path(artifact)
    except ValueError as exc:
        raise missing from exc
    if not path.is_file():
        raise missing
    return FileResponse(path, media_type=artifact["mime"], filename=artifact["name"],
                        content_disposition_type="inline" if inline else "attachment", headers=headers)


class _ArtifactStream(StreamingResponse):
    def __init__(self, stream, **kwargs):
        self.stream = stream
        super().__init__(iter(lambda: stream.read(64 * 1024), b""), **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.stream.close()
