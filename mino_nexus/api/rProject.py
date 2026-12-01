"""项目 / 应用 / 号池。契约对齐上游 `rProject`，存储走 JSON。"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from mino_nexus.core.http_util import ok
from mino_nexus.resources.project_env import (
    ENV_PROFILE_LABELS,
    adapt_stored_project_env,
    list_test_accounts,
    normalize_project_env,
    normalize_stored_project_env,
    pick_test_accounts,
    public_test_accounts,
    save_test_accounts,
)
from mino_nexus.resources import project_store as ps
from mino_nexus.api.deps import app_maintainer, current_session, project_maintainer, require_project_write

router = APIRouter(prefix="/project", tags=["Project"])


class ProjectCreate(BaseModel):
    name: str
    description: Optional[str] = None


class AppCreate(BaseModel):
    project_id: str
    name: str
    description: Optional[str] = None
    platforms: str = ""
    env: dict[str, Any] = {}


class AppEnvUpdate(BaseModel):
    env: dict[str, Any] = {}


class ProjectEnvUpdate(BaseModel):
    default_profile: Optional[str] = "test"
    profiles: dict[str, Any] = {}
    environments: Optional[list] = None
    channels: Optional[list] = None
    pipeline: Optional[list] = None
    gmail_inbox: Optional[dict[str, Any]] = None
    channel_secrets: Optional[dict[str, Any]] = None
    channel_gmail_alias: Optional[dict[str, Any]] = None
    channel_phone_seq: Optional[dict[str, Any]] = None
    login_policies: Optional[list] = None


class TestAccountSaveBody(BaseModel):
    accounts: list[dict[str, Any]] = []


class TestAccountPatchBody(BaseModel):
    app_ids: Optional[list[str]] = None
    envs: Optional[list[str]] = None
    env: Optional[str] = None
    display_name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    otp: Optional[str] = None
    kind: Optional[str] = None
    profile_id: Optional[str] = None
    note: Optional[str] = None
    locked: Optional[bool] = None
    facets: Optional[dict[str, Any]] = None


class TestAccountCreateBody(TestAccountPatchBody):
    app_ids: list[str] = Field(..., min_length=1, max_length=100)


class AccountTemplateStateBody(BaseModel):
    """执行任务或 Console 写回号池模板状态（facets + 参数字段）。"""

    facets: Optional[dict[str, Any]] = None
    env: Optional[str] = None
    display_name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    otp: Optional[str] = None
    note: Optional[str] = None
    run_id: str = ""
    case_id: str = ""
    sn: str = ""
    package_id: str = ""
    source: str = "run_task"
    message: str = ""


class TestAccountPickBody(BaseModel):
    app_id: str = Field(..., min_length=1, max_length=80)
    prompt: str = ""
    env: str = ""
    surface: str = ""
    requirements: dict[str, Any] = {}


class AccountImportBody(BaseModel):
    text: str = ""
    rows: list[dict[str, Any]] = []
    default_env: str = "test"
    on_duplicate: str = "merge"  # skip | merge | overwrite_credentials


class ResourceTrialBody(BaseModel):
    prompt: str = ""
    env: str = "test"
    sn: str = ""
    package_id: str = ""
    app_id: str = ""


class DeviceAppSessionPatchBody(BaseModel):
    session: str = ""
    bound_account_id: str = ""
    identity_hint: str = ""
    app_version: str = ""


@router.get("/{project_id}/resource-allocation-logs")
def list_project_resource_allocation_logs(
    project_id: str,
    page: int = 1,
    page_size: int = 20,
    run_id: str = "",
    case_id: str = "",
    action: str = "",
    account_ident: str = "",
    sn: str = "",
    env: str = "",
    latest: int = 0,
    _sess: dict = Depends(current_session),
):
    try:
        ps.require_project(project_id)
    except KeyError as exc:
        _missing(exc)
    from mino_nexus.resources.resource_allocation_log import list_allocation_logs

    payload = list_allocation_logs(
        project_id,
        page=page,
        page_size=page_size,
        run_id=run_id,
        case_id=case_id,
        action=action,
        account_ident=account_ident,
        sn=sn,
        env=env,
        latest=bool(latest),
    )
    return ok(payload)


@router.post("/{project_id}/resource-allocation-logs/{log_id}/restore", dependencies=[Depends(project_maintainer)])
def restore_project_account_from_log(
    project_id: str,
    log_id: int,
    _sess: dict = Depends(current_session),
):
    try:
        ps.require_project(project_id)
    except KeyError as exc:
        _missing(exc)
    from mino_nexus.resources.account_facet_sync import restore_account_from_allocation_log

    saved, err = restore_account_from_allocation_log(project_id, log_id)
    if not saved:
        raise HTTPException(status_code=400, detail=err or "恢复失败")
    doc = ps.project_env(project_id)
    public = _public_accounts([saved], doc)[0]
    return ok({"account": public, "log_id": log_id}, msg="已从资源日志恢复账号模板状态")


@router.patch("/{project_id}/accounts/{account_id}/template-state", dependencies=[Depends(project_maintainer)])
def patch_account_template_state(
    project_id: str,
    account_id: str,
    body: AccountTemplateStateBody,
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.account_facet_sync import FacetLogContext, apply_account_template_state

    try:
        ps.require_project(project_id)
    except KeyError as exc:
        _missing(exc)
    raw = body.model_dump(exclude_unset=True)
    facets = raw.pop("facets", None)
    meta_keys = ("run_id", "case_id", "sn", "package_id", "source", "message")
    meta = {k: raw.pop(k) for k in list(raw.keys()) if k in meta_keys}
    row_patch = raw
    log_ctx = FacetLogContext(
        source=str(meta.get("source") or "run_task")[:32],
        run_id=str(meta.get("run_id") or "")[:80],
        case_id=str(meta.get("case_id") or "")[:80],
        sn=str(meta.get("sn") or "")[:64],
        package_id=str(meta.get("package_id") or "")[:120],
        env=str(row_patch.get("env") or "")[:32],
        message=str(meta.get("message") or "")[:2000],
    )
    if facets is not None:
        from mino_nexus.resources.account_facet_schema import facets_for_storage
        from mino_nexus.resources.accounts.pool_templates import merged_pool_field_defs

        doc = ps.project_env(project_id)
        stored = facets_for_storage(facets, merged_pool_field_defs(doc))
        saved, errors = apply_account_template_state(
            project_id,
            account_id,
            stored_facets=stored,
            row_patch=row_patch or None,
            log_ctx=log_ctx,
        )
    else:
        saved, errors = apply_account_template_state(
            project_id,
            account_id,
            row_patch=row_patch or None,
            log_ctx=log_ctx,
        )
    if not saved:
        raise HTTPException(status_code=400, detail=errors[0] if errors else "保存失败")
    doc = ps.project_env(project_id)
    public = _public_accounts([saved], doc)[0]
    return ok({"account": public, "warnings": errors}, msg="模板状态已同步到号池")


class FacetExtensionsBody(BaseModel):
    extensions: list[dict[str, Any]] = []


class FacetAiExpandBody(BaseModel):
    hint: str = ""
    apply: bool = True


class AccountTemplateIdsBody(BaseModel):
    template_ids: list[str] = []


class ProjectAccountPoolLocalBody(BaseModel):
    templates: list[dict[str, Any]] = []
    extension_addons: dict[str, list[dict[str, Any]]] = {}


class AccountAllocateBody(BaseModel):
    template_id: str
    env: str = ""
    run_id: str = ""
    app_id: str = ""
    requirements: dict[str, Any] = {}
    lease: bool = False


def _facet_extensions(doc: dict) -> list:
    from mino_nexus.resources.account_facet_schema import extensions_from_env

    return extensions_from_env(doc)


def _public_accounts(rows: list, doc: dict) -> list:
    from mino_nexus.resources.accounts.pool_templates import merged_pool_field_defs

    pool_defs = merged_pool_field_defs(doc)
    return public_test_accounts(rows, pool_field_defs=pool_defs)


def _missing(exc: KeyError) -> None:
    raise HTTPException(status_code=404, detail=str(exc) or "not found") from exc


def _resolve_project_id(project_or_app_id: str) -> str:
    """Console 有时把 app_id 填进 project 段；按 project 优先，否则反查所属项目。"""
    raw = str(project_or_app_id or "").strip()
    if not raw:
        raise HTTPException(status_code=404, detail="project_id required")
    try:
        ps.require_project(raw)
        return raw
    except KeyError:
        pass
    try:
        app = ps.require_app(raw)
    except KeyError as exc:
        _missing(exc)
    pid = str(app.get("project_id") or "").strip()
    if not pid:
        raise HTTPException(status_code=404, detail="App has no project_id")
    return pid


@router.post("/create")
def create_project(item: ProjectCreate, sess: dict = Depends(current_session)):
    return ps.create_project(item.name, item.description or "", owner=sess)


@router.post("/app/create")
def create_app(item: AppCreate, sess: dict = Depends(current_session)):
    require_project_write(item.project_id, sess)
    try:
        return ps.create_app(
            item.project_id,
            name=item.name,
            description=item.description or "",
            platforms=item.platforms,
            env=item.env or {},
            owner=sess,
        )
    except KeyError as exc:
        _missing(exc)

    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

@router.get("/list")
def list_projects(_sess: dict = Depends(current_session)):
    from mino_nexus.resources.project_members import visible_project_ids
    visible = visible_project_ids(_sess)
    return [{**row, "role": "owner" if row.get("created_by") == _sess.get("user_id") else "member"} for row in ps.list_projects() if row["id"] in visible]


@router.delete("/app/{app_id}", dependencies=[Depends(app_maintainer)])
def delete_app(app_id: str, _sess: dict = Depends(current_session)):
    try:
        data = ps.delete_app(app_id)
    except KeyError as exc:
        _missing(exc)
    return ok(data, msg="deleted")


@router.get("/app/{app_id}", dependencies=[Depends(app_maintainer)])
def get_app(app_id: str, _sess: dict = Depends(current_session)):
    try:
        return ok(ps.get_app_detail(app_id))
    except KeyError as exc:
        _missing(exc)


@router.put("/app/{app_id}/env", dependencies=[Depends(app_maintainer)])
def update_app_env(app_id: str, item: AppEnvUpdate, _sess: dict = Depends(current_session)):
    try:
        doc = ps.update_app_env(app_id, item.env or {})
    except KeyError as exc:
        _missing(exc)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ok(doc, msg="已保存到项目环境(测试)")


class RepoAppsSync(BaseModel):
    revision: str = ""
    branch: str = ""
    apps: dict[str, Any] = {}
    remove: list[str] = []


@router.get("/{project_id}/repo-apps")
def get_repo_apps(project_id: str, _sess: dict = Depends(current_session)):
    from mino_nexus.resources import repo_apps

    try:
        ps.require_project(project_id)
    except KeyError as exc:
        _missing(exc)
    return ok(repo_apps.get(project_id))


@router.put("/{project_id}/repo-apps", dependencies=[Depends(project_maintainer)])
def put_repo_apps(project_id: str, item: RepoAppsSync, sess: dict = Depends(current_session)):
    from mino_nexus.resources import repo_apps

    try:
        project = ps.require_project(project_id)
    except KeyError as exc:
        _missing(exc)
    try:
        doc = repo_apps.save(
            project["id"], item.revision, item.branch, item.apps,
            str(sess.get("user_id") or sess.get("username") or ""), item.remove,
            owner=sess,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"reason_code": "repo_apps_invalid", "message": str(exc)}) from exc
    return ok(doc, msg="已同步仓库应用清单")


@router.get("/{project_id}/env")
def get_project_env(project_id: str, _sess: dict = Depends(current_session)):
    try:
        project = ps.require_project(project_id)
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    safe = dict(doc)
    safe.pop("test_accounts", None)
    return ok({
        "project_id": project["id"],
        "project_name": project.get("name"),
        "env": safe,
        "profile_labels": ENV_PROFILE_LABELS,
    })


@router.put("/{project_id}/env", dependencies=[Depends(project_maintainer)])
def update_project_env(project_id: str, item: ProjectEnvUpdate, _sess: dict = Depends(current_session)):
    try:
        project = ps.require_project(project_id)
    except KeyError as exc:
        _missing(exc)
    raw_prev = project.get("env") if isinstance(project.get("env"), dict) else {}
    try:
        # 仅在合并已保存值时适配旧 phone/login_kind；保留其他字段，避免丢号池配置。
        prev = adapt_stored_project_env(raw_prev) if raw_prev else {}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    incoming_envs = item.environments if item.environments is not None else prev.get("environments")
    if isinstance(incoming_envs, list) and isinstance(prev.get("environments"), list):
        prev_by_key = {
            str(e.get("key") or ""): e
            for e in prev.get("environments") or []
            if isinstance(e, dict) and e.get("key")
        }
        merged_envs = []
        for row in incoming_envs:
            if not isinstance(row, dict):
                continue
            old = prev_by_key.get(str(row.get("key") or "")) or {}
            if "secrets" not in row and old.get("secrets"):
                row = {**row, "secrets": old.get("secrets")}
            merged_envs.append(row)
        incoming_envs = merged_envs
    body: dict[str, Any] = {
        **prev,
        "default_profile": item.default_profile if "default_profile" in item.model_fields_set else prev.get("default_profile"),
        "profiles": item.profiles if "profiles" in item.model_fields_set else prev.get("profiles"),
        "environments": incoming_envs,
        "channels": item.channels if item.channels is not None else prev.get("channels"),
        "pipeline": item.pipeline if item.pipeline is not None else prev.get("pipeline"),
    }
    if item.channel_secrets is not None:
        body["channel_secrets"] = item.channel_secrets
    elif prev.get("channel_secrets"):
        body["channel_secrets"] = prev.get("channel_secrets")
    if item.channel_gmail_alias is not None:
        body["channel_gmail_alias"] = item.channel_gmail_alias
    elif prev.get("channel_gmail_alias"):
        body["channel_gmail_alias"] = prev.get("channel_gmail_alias")
    if item.channel_phone_seq is not None:
        body["channel_phone_seq"] = item.channel_phone_seq
    elif prev.get("channel_phone_seq"):
        body["channel_phone_seq"] = prev.get("channel_phone_seq")
    if item.login_policies is not None:
        body["login_policies"] = item.login_policies
    elif prev.get("login_policies") is not None:
        body["login_policies"] = prev.get("login_policies")
    from mino_nexus.resources.project_env import validate_environment_write
    try:
        validate_environment_write(body)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        doc = normalize_project_env(body)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    selected_app_ids = {
        str(app_id)
        for policy in doc.get("login_policies") or []
        if isinstance(policy, dict) and policy.get("apply") == "selected"
        for app_id in policy.get("app_ids") or []
    }
    if selected_app_ids:
        from mino_nexus.resources.accounts.app_scope import validate_project_apps

        try:
            validate_project_apps(project["id"], sorted(selected_app_ids))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    env_keys = {e["key"] for e in doc.get("environments") or []}
    try:
        # 旧项目可能仍存有 phone/login_kind；只在合并“已保存值”时适配，
        # 新写入仍由 validate_environment_write 严格拒绝废弃字段。
        prev_norm = normalize_stored_project_env(prev) if isinstance(prev, dict) else {}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if item.channel_gmail_alias is not None:
        from mino_nexus.resources.gmail_alias_lease import normalize_channel_gmail_alias

        doc["channel_gmail_alias"] = normalize_channel_gmail_alias(
            doc.get("channel_gmail_alias"),
            doc.get("channels") or [],
            env_keys,
            prev=prev_norm.get("channel_gmail_alias"),
        )
    if item.channel_phone_seq is not None:
        from mino_nexus.resources.phone_pool_lease import normalize_channel_phone_seq

        doc["channel_phone_seq"] = normalize_channel_phone_seq(
            doc.get("channel_phone_seq"),
            doc.get("channels") or [],
            env_keys,
            prev=prev_norm.get("channel_phone_seq"),
        )
    if not doc.get("environments"):
        raise HTTPException(status_code=400, detail="至少保留一个环境")
    if doc["default_profile"] not in {e["key"] for e in doc["environments"]}:
        raise HTTPException(status_code=400, detail="默认环境不在环境列表里")
    try:
        saved = ps.save_project_env(project_id, doc)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    safe = dict(saved)
    safe.pop("test_accounts", None)
    return ok({"env": safe}, msg="Project env updated")


@router.get("/{project_id}/account-pool-schema")
def get_project_account_pool_schema(project_id: str, _sess: dict = Depends(current_session)):
    project_id = _resolve_project_id(project_id)
    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    from mino_nexus.resources.accounts.pool_templates import merged_pool_field_defs

    return ok({"pool_field_defs": merged_pool_field_defs(doc)})


@router.get("/app/{app_id}/accounts")
def list_app_accounts(app_id: str, env: str = "", _sess: dict = Depends(current_session)):
    try:
        app = ps.require_app(app_id)
    except KeyError as exc:
        _missing(exc)
    pid = str(app.get("project_id") or "").strip()
    if not pid:
        raise HTTPException(status_code=404, detail="App has no project_id")
    return list_project_accounts(pid, env=env, app_id=app_id, _sess=_sess)


@router.get("/{project_id}/accounts")
def list_project_accounts(
    project_id: str,
    env: str = "",
    app_id: str = Query("", max_length=80),
    _sess: dict = Depends(current_session),
):
    project_id = _resolve_project_id(project_id)
    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    rows = list_test_accounts(doc, project_id=project_id)
    if app_id:
        from mino_nexus.resources.accounts.app_scope import account_matches_app, validate_project_apps
        try:
            validate_project_apps(project_id, [app_id])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        rows = [row for row in rows if account_matches_app(row, app_id)]
    if env:
        from mino_nexus.resources.accounts.env_scope import account_matches_env
        rows = [x for x in rows if account_matches_env(x, env)]
    from mino_nexus.resources.accounts.pool_templates import merged_pool_field_defs

    pool_defs = merged_pool_field_defs(doc)
    from mino_nexus.resources.web_auth_snapshots import statuses
    public = _public_accounts(rows, doc)
    snapshots = statuses(project_id, app_id, [str(row.get("account_id") or row.get("id") or "") for row in public])
    for row in public:
        row["web_auth"] = snapshots.get(str(row.get("account_id") or row.get("id") or ""), [])
    return ok({
        "accounts": public,
        "pool_field_defs": pool_defs,
        "account_facet_extensions": _facet_extensions(doc),
        "environments": doc.get("environments") or [],
        "default_profile": doc.get("default_profile") or "test",
        "channels": doc.get("channels") or [],
    })


@router.put("/{project_id}/accounts", dependencies=[Depends(project_maintainer)])
def save_project_accounts(project_id: str, body: TestAccountSaveBody, _sess: dict = Depends(current_session)):
    project_id = _resolve_project_id(project_id)

    try:
        base = ps.project_env(project_id)
        doc = save_test_accounts(base, body.accounts, project_id=project_id)
    except KeyError as exc:
        _missing(exc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ok(
        {
            "accounts": _public_accounts(
                list_test_accounts(doc, project_id=project_id), doc
            ),
        },
        msg="已保存",
    )


@router.patch("/{project_id}/accounts/{account_id}", dependencies=[Depends(project_maintainer)])
def patch_project_account(
    project_id: str,
    account_id: str,
    body: TestAccountPatchBody,
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.account_facet_schema import facets_for_storage
    from mino_nexus.resources.account_facet_sync import FacetLogContext, apply_account_template_state
    from mino_nexus.resources.accounts.pool_templates import merged_pool_field_defs
    from mino_nexus.resources.project_env import save_one_test_account


    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    row = body.model_dump(exclude_unset=True)
    locked = row.pop("locked", None)
    facets = row.pop("facets", None)
    template_patch = bool(facets is not None or row)
    saved = None
    errors: list[str] = []
    if template_patch:
        log_ctx = FacetLogContext(source="manual_console", message="Console 编辑账号")
        if facets is not None:
            stored = facets_for_storage(facets, merged_pool_field_defs(doc))
            saved, errors = apply_account_template_state(
                project_id,
                account_id,
                stored_facets=stored,
                row_patch=row or None,
                log_ctx=log_ctx,
            )
        else:
            saved, errors = apply_account_template_state(
                project_id,
                account_id,
                row_patch=row or None,
                log_ctx=log_ctx,
            )
        if not saved:
            raise HTTPException(status_code=400, detail=errors[0] if errors else "保存失败")
        doc = ps.project_env(project_id)
    if locked is not None:
        try:
            saved = save_one_test_account(
                doc,
                {"locked": locked},
                project_id=project_id,
                account_id=account_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    elif not template_patch:
        try:
            saved = save_one_test_account(doc, row, project_id=project_id, account_id=account_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if saved is None:
        raise HTTPException(status_code=400, detail="无变更")
    doc = ps.project_env(project_id)
    public = _public_accounts([saved], doc)[0]
    return ok({"account": public, "warnings": errors}, msg="已保存")


@router.post("/{project_id}/accounts", dependencies=[Depends(project_maintainer)])
def create_project_account(
    project_id: str,
    body: TestAccountCreateBody,
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.accounts.pool_templates import new_account_id
    from mino_nexus.resources.project_env import save_one_test_account


    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    aid = new_account_id()
    row = body.model_dump(exclude_unset=True)
    try:
        saved = save_one_test_account(doc, row, project_id=project_id, account_id=aid)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    public = _public_accounts([saved], doc)[0]
    return ok({"account": public}, msg="已保存")


_IMPORT_MODES = frozenset({"skip", "merge", "overwrite_credentials"})
_IMPORT_MAX_BYTES = 5 * 1024 * 1024


def _parse_import_mode(raw: str) -> str:
    mode = str(raw or "merge").strip().lower()
    if mode not in _IMPORT_MODES:
        raise HTTPException(status_code=400, detail="on_duplicate 无效")
    return mode


@router.get("/{project_id}/accounts/import/template")
def download_accounts_import_template(
    project_id: str,
    _sess: dict = Depends(current_session),
):
    """CSV 表头模板（含项目扩展字段 label）。"""
    project_id = _resolve_project_id(project_id)
    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    from mino_nexus.resources.accounts.pool_templates import merged_pool_field_defs

    cols = [
        "生效应用ID",
        "手机号",
        "展示名",
        "邮箱",
        "用户名",
        "密码",
        "登录态",
        "健康",
        "备注",
        "环境",
    ]
    for d in merged_pool_field_defs(doc):
        lab = str(d.get("label") or d.get("key") or "").strip()
        if lab and lab not in cols:
            cols.append(lab)
    line = ",".join(cols) + "\n"
    body = (
        line
        + "app_demo,13800000001,示例账号A,,,,logged_out,available,批量导入,test\n"
    ).encode("utf-8-sig")
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="account-import-template.csv"'},
    )


@router.post("/{project_id}/accounts/import/preview")
def preview_project_accounts_import(
    project_id: str,
    body: AccountImportBody,
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.account_pool_import import preview_import

    project_id = _resolve_project_id(project_id)
    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    mode = _parse_import_mode(body.on_duplicate)
    if not str(body.text or "").strip() and not body.rows:
        raise HTTPException(status_code=400, detail="请提供 text 或 rows")
    out = preview_import(
        env_doc=doc,
        project_id=project_id,
        text=str(body.text or ""),
        rows=body.rows or None,
        default_env=str(body.default_env or "test"),
        on_duplicate=mode,
    )
    if not out.get("ok"):
        raise HTTPException(status_code=400, detail=str(out.get("error") or "preview failed"))
    return ok(out)


@router.post("/{project_id}/accounts/import/preview-file")
def preview_project_accounts_import_file(
    project_id: str,
    file: UploadFile = File(...),
    default_env: str = Form("test"),
    on_duplicate: str = Form("merge"),
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.account_pool_import import preview_import

    project_id = _resolve_project_id(project_id)
    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    mode = _parse_import_mode(on_duplicate)
    data = file.file.read()
    if len(data) > _IMPORT_MAX_BYTES:
        raise HTTPException(status_code=400, detail="文件过大（上限 5MB）")
    fname = str(file.filename or "import.csv")
    low = fname.lower()
    if not (low.endswith(".csv") or low.endswith(".txt") or low.endswith(".xlsx")):
        raise HTTPException(status_code=400, detail="仅支持 .csv / .txt / .xlsx")
    out = preview_import(
        env_doc=doc,
        project_id=project_id,
        filename=fname,
        file_data=data,
        default_env=str(default_env or "test"),
        on_duplicate=mode,
    )
    if not out.get("ok"):
        raise HTTPException(status_code=400, detail=str(out.get("error") or "preview failed"))
    return ok(out)


@router.post("/{project_id}/accounts/import/commit", dependencies=[Depends(project_maintainer)])
def commit_project_accounts_import(
    project_id: str,
    body: AccountImportBody,
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.account_pool_import import commit_import

    project_id = _resolve_project_id(project_id)
    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    mode = _parse_import_mode(body.on_duplicate)
    if not str(body.text or "").strip() and not body.rows:
        raise HTTPException(status_code=400, detail="请提供 text 或 rows")
    out = commit_import(
        env_doc=doc,
        project_id=project_id,
        text=str(body.text or ""),
        rows=body.rows or None,
        default_env=str(body.default_env or "test"),
        on_duplicate=mode,
    )
    if not out.get("ok"):
        raise HTTPException(status_code=400, detail=str(out.get("error") or "import failed"))
    return ok(out, msg="导入完成")


@router.post("/{project_id}/accounts/import/commit-file", dependencies=[Depends(project_maintainer)])
def commit_project_accounts_import_file(
    project_id: str,
    file: UploadFile = File(...),
    default_env: str = Form("test"),
    on_duplicate: str = Form("merge"),
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.account_pool_import import commit_import

    project_id = _resolve_project_id(project_id)
    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    mode = _parse_import_mode(on_duplicate)
    data = file.file.read()
    if len(data) > _IMPORT_MAX_BYTES:
        raise HTTPException(status_code=400, detail="文件过大（上限 5MB）")
    fname = str(file.filename or "import.csv")
    low = fname.lower()
    if not (low.endswith(".csv") or low.endswith(".txt") or low.endswith(".xlsx")):
        raise HTTPException(status_code=400, detail="仅支持 .csv / .txt / .xlsx")
    out = commit_import(
        env_doc=doc,
        project_id=project_id,
        filename=fname,
        file_data=data,
        default_env=str(default_env or "test"),
        on_duplicate=mode,
    )
    if not out.get("ok"):
        raise HTTPException(status_code=400, detail=str(out.get("error") or "import failed"))
    return ok(out, msg="导入完成")


@router.delete("/{project_id}/accounts/{account_id}", dependencies=[Depends(project_maintainer)])
def delete_project_account(
    project_id: str,
    account_id: str,
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.pool_account_store import delete_one

    try:
        ps.require_project(project_id)
    except KeyError as exc:
        _missing(exc)
    if not delete_one(project_id, account_id):
        raise HTTPException(status_code=404, detail="account not found")
    return ok(msg="已删除")


@router.get("/{project_id}/account-pool-templates")
def list_project_account_pool_templates(project_id: str, _sess: dict = Depends(current_session)):
    from mino_nexus.resources.project_account_pool import project_pool_payload

    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    return ok(project_pool_payload(doc))


@router.get("/{project_id}/account-pool-local")
def get_project_account_pool_local(project_id: str, _sess: dict = Depends(current_session)):
    from mino_nexus.resources.project_account_pool import project_pool_payload

    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    return ok(project_pool_payload(doc))


@router.put("/{project_id}/account-pool-local", dependencies=[Depends(project_maintainer)])
def put_project_account_pool_local(
    project_id: str,
    body: ProjectAccountPoolLocalBody,
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.project_account_pool import project_pool_payload, save_project_pool_local

    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    merged = save_project_pool_local(
        doc,
        {"templates": body.templates, "extension_addons": body.extension_addons},
    )
    saved = ps.save_project_env(project_id, merged)
    return ok(project_pool_payload(saved), msg="已保存项目模板与字段")


class ProjectPoolCustomTemplateBody(BaseModel):
    template: dict[str, Any] = {}


class ProjectPoolExtensionFieldsBody(BaseModel):
    fields: list[dict[str, Any]] = []


@router.put("/{project_id}/account-pool-local/templates/{template_id}", dependencies=[Depends(project_maintainer)])
def put_project_pool_local_template(
    project_id: str,
    template_id: str,
    body: ProjectPoolCustomTemplateBody,
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.project_account_pool import project_pool_payload, upsert_project_local_template

    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    row = dict(body.template or {})
    row["id"] = str(template_id or row.get("id") or "").strip()
    try:
        merged = upsert_project_local_template(doc, row)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    saved = ps.save_project_env(project_id, merged)
    return ok(project_pool_payload(saved), msg="已保存项目模板")


@router.put("/{project_id}/account-pool-local/builtin/{template_id}/fields", dependencies=[Depends(project_maintainer)])
def put_project_pool_builtin_fields(
    project_id: str,
    template_id: str,
    body: ProjectPoolExtensionFieldsBody,
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.project_account_pool import project_pool_payload, upsert_project_extension_addon

    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    try:
        merged = upsert_project_extension_addon(doc, template_id, body.fields)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    saved = ps.save_project_env(project_id, merged)
    return ok(project_pool_payload(saved), msg="已保存该模板字段")


@router.delete("/{project_id}/account-pool-local/templates/{template_id}", dependencies=[Depends(project_maintainer)])
def delete_project_pool_local_template(
    project_id: str,
    template_id: str,
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.project_account_pool import delete_project_local_template, project_pool_payload

    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    merged = delete_project_local_template(doc, template_id)
    saved = ps.save_project_env(project_id, merged)
    return ok(project_pool_payload(saved), msg="已删除项目模板")


@router.put("/{project_id}/account-template-ids", dependencies=[Depends(project_maintainer)])
def put_project_account_template_ids(
    project_id: str,
    body: AccountTemplateIdsBody,
    _sess: dict = Depends(current_session),
):
    from mino_nexus.resources.account_facet_schema import normalize_extensions
    from mino_nexus.resources.project_env import _norm_template_ids

    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    doc = dict(doc)
    doc["account_template_ids"] = _norm_template_ids(body.template_ids)
    doc["account_facet_extensions"] = normalize_extensions(doc.get("account_facet_extensions"))
    saved = ps.save_project_env(project_id, doc)
    return ok({"enabled_template_ids": saved.get("account_template_ids") or []}, msg="已保存项目启用模板")


@router.post("/{project_id}/accounts/allocate")
def allocate_project_account(project_id: str, body: AccountAllocateBody, _sess: dict = Depends(current_session)):
    from types import SimpleNamespace

    from mino_nexus.resources.account_allocate import allocate_by_template

    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    ctx = None
    if body.lease:
        if not str(body.app_id or "").strip():
            raise HTTPException(status_code=400, detail="lease 为 true 时需 app_id")
        ctx = SimpleNamespace(
            run_id=str(body.run_id or "").strip(),
            app_id=str(body.app_id or "").strip(),
            env_profile=str(body.env or "test").strip() or "test",
            platform="android",
            target_package="",
        )
    grant, err = allocate_by_template(
        ctx,
        project_id=project_id,
        env_doc=doc,
        template_id=body.template_id,
        env_profile=str(body.env or "test").strip() or "test",
        run_id=str(body.run_id or "").strip(),
        requirements=body.requirements or None,
    )
    if not grant:
        raise HTTPException(status_code=404, detail=err or "分配失败")
    return ok({"grant": grant}, msg="已分配账号凭证")


@router.get("/{project_id}/device-app-sessions")
def list_project_device_app_sessions(
    project_id: str,
    sn: str = "",
    package_id: str = "",
    app_id: str = "",
    limit: int = 500,
    _sess: dict = Depends(current_session),
):
    try:
        ps.require_project(project_id)
    except KeyError as exc:
        _missing(exc)
    from mino_nexus.resources.device_app_session_catalog import list_project_device_app_matrix

    payload = list_project_device_app_matrix(
        project_id,
        app_id=app_id,
        sn=sn,
        package_id=package_id,
        limit=limit,
    )
    return ok(payload)


@router.patch("/{project_id}/device-app-sessions/{sn}/{package_id}", dependencies=[Depends(project_maintainer)])
def patch_project_device_app_session(
    project_id: str,
    sn: str,
    package_id: str,
    body: DeviceAppSessionPatchBody,
    _sess: dict = Depends(current_session),
):
    try:
        ps.require_project(project_id)
    except KeyError as exc:
        _missing(exc)
    from mino_nexus.resources.device_app_session_store import upsert_session

    patch = body.model_dump(exclude_unset=True)
    row = upsert_session(
        sn,
        package_id,
        session=patch.get("session"),
        bound_account_id=patch.get("bound_account_id"),
        identity_hint=patch.get("identity_hint"),
        app_version=patch.get("app_version"),
        source="manual",
    )
    return ok({"session": row}, msg="已更新机态")


@router.post("/{project_id}/resource-trial")
def project_resource_trial(project_id: str, body: ResourceTrialBody, _sess: dict = Depends(current_session)):
    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    from mino_nexus.resources.project_resource_trial import run_resource_trial

    data = run_resource_trial(
        project_id,
        prompt=body.prompt,
        env=body.env,
        sn=body.sn,
        package_id=body.package_id,
        app_id=body.app_id,
        env_doc=doc,
    )
    return ok(data)


@router.post("/{project_id}/accounts/pick")
def pick_project_accounts(project_id: str, body: TestAccountPickBody, _sess: dict = Depends(current_session)):
    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    from mino_nexus.resources.project_env import pick_test_accounts, resolve_pick_requirements

    rows = list_test_accounts(doc, project_id=project_id)
    req = resolve_pick_requirements(
        prompt=body.prompt,
        env=body.env,
        env_doc=doc,
        requirements=body.requirements or None,
    )
    ranked = pick_test_accounts(
        rows,
        app_id=body.app_id,
        project_id=project_id,
        prompt=body.prompt,
        env=body.env,
        surface=body.surface,
        channels=doc.get("channels") or [],
        env_doc=doc,
        requirements=req,
    )
    return ok({
        "accounts": _public_accounts(ranked, doc),
        "requirements": req,
    })


@router.get("/{project_id}/resource-profiles")
def list_resource_profiles(project_id: str, _sess: dict = Depends(current_session)):
    try:
        ps.require_project(project_id)
    except KeyError as exc:
        _missing(exc)
    from mino_nexus.resources.resource_pool import list_pool_profiles

    return ok({"profiles": list_pool_profiles()})


@router.get("/{project_id}/account-facet-extensions")
def get_account_facet_extensions(project_id: str, _sess: dict = Depends(current_session)):
    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    return ok({"extensions": _facet_extensions(doc)})


@router.put("/{project_id}/account-facet-extensions", dependencies=[Depends(project_maintainer)])
def put_account_facet_extensions(project_id: str, body: FacetExtensionsBody, _sess: dict = Depends(current_session)):
    from mino_nexus.resources.account_facet_schema import normalize_extensions, save_extensions_to_env

    try:
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    merged = save_extensions_to_env(doc, normalize_extensions(body.extensions))
    saved = ps.save_project_env(project_id, merged)
    return ok({"extensions": _facet_extensions(saved)}, msg="已保存扩展字段")


@router.post("/{project_id}/account-facet-extensions/ai-expand", dependencies=[Depends(project_maintainer)])
def ai_expand_account_facet_extensions(
    project_id: str,
    body: FacetAiExpandBody,
    _sess: dict = Depends(current_session),
):
    from mino_nexus.ai.facet_expand import ai_expand_facet_extensions
    from mino_nexus.resources.account_facet_schema import save_extensions_to_env

    try:
        ps.require_project(project_id)
        doc = ps.project_env(project_id)
    except KeyError as exc:
        _missing(exc)
    existing = _facet_extensions(doc)
    merged, err = ai_expand_facet_extensions(
        project_id,
        hint=body.hint,
        existing=existing,
    )
    if err and not merged:
        raise HTTPException(status_code=400, detail=err)
    if body.apply and merged:
        saved = ps.save_project_env(project_id, save_extensions_to_env(doc, merged))
        return ok({
            "extensions": _facet_extensions(saved),
            "message": err or "已合并 AI 建议字段",
        })
    return ok({"extensions": merged, "message": err or "仅预览，未写入"})


@router.delete("/{project_id}", dependencies=[Depends(project_maintainer)])
def delete_project(project_id: str, _sess: dict = Depends(current_session)):
    try:
        data = ps.delete_project(project_id)
    except KeyError as exc:
        _missing(exc)
    return ok(data, msg="deleted")


class ProjectMemberBody(BaseModel):
    email: str


def _member_result(operation, *args):
    try:
        return ok(operation(*args))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0])) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="只有项目所有者可以管理成员") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/{project_id}/members")
def get_project_members(project_id: str, sess: dict = Depends(current_session)):
    from mino_nexus.resources.project_members import list_members
    return _member_result(list_members, project_id, sess)


@router.post("/{project_id}/members")
def post_project_member(project_id: str, body: ProjectMemberBody, sess: dict = Depends(current_session)):
    from mino_nexus.resources.project_members import add_member
    return _member_result(add_member, project_id, sess, body.email)


@router.delete("/{project_id}/members/{user_id}")
def delete_project_member(project_id: str, user_id: str, sess: dict = Depends(current_session)):
    from mino_nexus.resources.project_members import remove_member
    return _member_result(remove_member, project_id, sess, user_id)
