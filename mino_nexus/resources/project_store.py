"""项目 / 应用 SQLite 存储；读取不回填归属或迁移环境。"""
from __future__ import annotations

from contextlib import nullcontext
import copy
import time
import uuid
from typing import Any

from mino_nexus.resources.project_env import (
    account_ident as account_ident_of,
    default_project_env,
    env_from_project_row,
    list_test_accounts,
    normalize_stored_project_env,
)



def _now() -> int:
    return int(time.time())


def _owner_from(actor: dict[str, Any] | None) -> dict[str, str]:
    row = actor if isinstance(actor, dict) else {}
    uid = str(row.get("user_id") or "").strip()
    if not uid:
        raise ValueError("project_owner_required")
    return {"created_by": uid, "created_by_name": str(row.get("name") or row.get("username") or "").strip()}









def _project_dict(row) -> dict[str, Any]:
    return {
        "id": row.id,
        "uid": row.uid,
        "name": row.name,
        "description": row.description,
        "env": row.env if isinstance(row.env, dict) else {},
        "created_by": row.created_by,
        "created_by_name": row.created_by_name,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _app_dict(row) -> dict[str, Any]:
    return {
        "id": row.id,
        "uid": row.uid,
        "name": row.name,
        "description": row.description,
        "platforms": row.platforms,
        "env": row.env if isinstance(row.env, dict) else {},
        "project_id": row.project_id,
        "created_by": row.created_by,
        "created_by_name": row.created_by_name,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _root() -> dict[str, Any]:
    from mino_nexus.core.database import SessionLocal, ensure_db
    from mino_nexus.models.project import App, Project

    ensure_db()
    db = SessionLocal()
    try:
        raw = {
            "projects": [_project_dict(p) for p in db.query(Project).all()],
            "apps": [_app_dict(a) for a in db.query(App).all()],
        }
    finally:
        db.close()
    return raw


def _project_row(row: dict) -> Any:
    from mino_nexus.models.project import Project

    return Project(
        id=str(row["id"]),
        uid=str(row.get("uid") or ""),
        name=str(row.get("name") or row["id"]),
        description=str(row.get("description") or ""),
        env=row.get("env") if isinstance(row.get("env"), dict) else {},
        created_by=str(row.get("created_by") or ""),
        created_by_name=str(row.get("created_by_name") or ""),
        created_at=int(row.get("created_at") or 0),
        updated_at=int(row.get("updated_at") or 0),
    )


def _app_row(row: dict) -> Any:
    from mino_nexus.models.project import App

    return App(
        id=str(row["id"]),
        uid=str(row.get("uid") or ""),
        name=str(row.get("name") or row["id"]),
        description=str(row.get("description") or ""),
        platforms=str(row.get("platforms") or ""),
        env=row.get("env") if isinstance(row.get("env"), dict) else {},
        project_id=str(row.get("project_id") or ""),
        created_by=str(row.get("created_by") or ""),
        created_by_name=str(row.get("created_by_name") or ""),
        created_at=int(row.get("created_at") or 0),
        updated_at=int(row.get("updated_at") or 0),
    )


def _save(root: dict[str, Any]) -> None:
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.project import App, Project

    with session_scope() as db:
        keep_p = set()
        for row in root.get("projects") or []:
            if isinstance(row, dict) and row.get("id"):
                db.merge(_project_row(row))
                keep_p.add(str(row["id"]))
        for row in db.query(Project).all():
            if row.id not in keep_p:
                db.delete(row)
        keep_a = set()
        for row in root.get("apps") or []:
            if isinstance(row, dict) and row.get("id"):
                db.merge(_app_row(row))
                keep_a.add(str(row["id"]))
        for row in db.query(App).all():
            if row.id not in keep_a:
                db.delete(row)


def _apps_of(root: dict[str, Any], project_id: str) -> list[dict[str, Any]]:
    return [a for a in root["apps"] if isinstance(a, dict) and a.get("project_id") == project_id]


def _owner_public(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "created_by": str(row.get("created_by") or ""),
        "created_by_name": str(row.get("created_by_name") or ""),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _knowledge_count(app_id: str) -> int:
    from mino_nexus.contract.app_stats import knowledge_count_for as count_for_app

    return count_for_app(app_id)


def _qa_summary(env: dict[str, Any]) -> dict[str, Any]:
    auto = env.get("automation") if isinstance(env.get("automation"), dict) else {}
    qp = auto.get("qa_process") if isinstance(auto.get("qa_process"), dict) else {}
    reqs = qp.get("requirements") if isinstance(qp.get("requirements"), list) else []
    rels = qp.get("releases") if isinstance(qp.get("releases"), list) else []
    return {
        "requirement_count": sum(1 for x in reqs if isinstance(x, dict)),
        "release_count": sum(1 for x in rels if isinstance(x, dict)),
        "updated_at": str(qp.get("updated_at") or auto.get("updated_at") or ""),
        "env_profile": str(auto.get("env_profile") or ""),
    }


def _env_targets(app: dict[str, Any]) -> dict[str, str]:
    from mino_nexus.resources.app_automation import package_for_app

    out = {"package": "", "bundle": "", "web_url": ""}
    try:
        out["package"] = str(package_for_app(app, platform="android") or "")
    except Exception:
        pass
    try:
        out["bundle"] = str(package_for_app(app, platform="ios") or "")
    except Exception:
        pass
    try:
        out["web_url"] = str(package_for_app(app, platform="web") or "")
    except Exception:
        pass
    return out


def _public_app(
    a: dict[str, Any],
    *,
    detail: bool = False,
    project_case_count: int | None = None,
) -> dict[str, Any]:
    from mino_nexus.resources.app_automation import count_qa_process_cases_from_env

    env = a.get("env") if isinstance(a.get("env"), dict) else {}
    aid = str(a.get("id") or "")
    pid = str(a.get("project_id") or "")
    if project_case_count is not None:
        case_n = int(project_case_count)
    else:
        case_n = count_qa_process_cases_from_env(env, project_id=pid)
    stats = {
        "case_count": case_n,
        "feishu_cases": case_n,
        "knowledge_count": _knowledge_count(aid),
    }
    row = {
        "id": a.get("id"),
        "uid": a.get("uid"),
        "name": a.get("name"),
        "description": a.get("description"),
        "platforms": a.get("platforms"),
        "project_id": a.get("project_id"),
        "automation_stats": stats,
        **_owner_public(a),
    }
    if detail:
        row["env"] = env
        row["qa_process"] = _qa_summary(env)
        row.update(_env_targets(a))
    return row


def find_project(project_id: str) -> dict[str, Any] | None:
    pid = str(project_id or "").strip()
    if not pid:
        return None
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.project import Project

    with session_scope() as db:
        row = db.get(Project, pid)
        return _project_dict(row) if row is not None else None


def find_app(app_id: str, *, db=None) -> dict[str, Any] | None:
    aid = str(app_id or "").strip()
    if not aid:
        return None
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.project import App

    with (nullcontext(db) if db is not None else session_scope()) as db:
        row = db.get(App, aid)
        return _app_dict(row) if row is not None else None


def require_project(project_id: str) -> dict[str, Any]:
    row = find_project(project_id)
    if not row:
        raise KeyError("Project not found")
    return row


def require_app(app_id: str, *, db=None) -> dict[str, Any]:
    row = find_app(app_id, db=db)
    if not row:
        raise KeyError("App not found")
    return row


def project_env(project_id: str) -> dict[str, Any]:
    from mino_nexus.resources.project_pool_config_store import (
        load_pool_config,
        merge_pool_config_into_doc,
    )

    pid = str(project_id or "").strip()
    root = _root()
    project = require_project(pid)
    base = env_from_project_row(project, _apps_of(root, pid))
    pool = load_pool_config(pid)
    from mino_nexus.resources.application_channels import application_channels
    return application_channels(merge_pool_config_into_doc(base, pool), _apps_of(root, pid))


def list_apps(project_id: str) -> list[dict[str, Any]]:
    root = _root()
    return [a for a in _apps_of(root, str(project_id or "")) if isinstance(a, dict)]


def _public_repo_url(url: Any) -> str:
    """去掉 URL 里可能带的用户名 / 令牌，只读展示用。"""
    from urllib.parse import urlsplit, urlunsplit

    text = str(url or "").strip()
    parts = urlsplit(text)
    if not parts.username:
        return text
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def list_projects() -> list[dict[str, Any]]:
    """项目首页列表：按项目查库，避免 _root 全表加载与按应用重复 count_cases。"""
    from collections import defaultdict

    from mino_nexus.core.database import session_scope
    from mino_nexus.models.project import App, Project
    from mino_nexus.resources.case_counts import count_cases
    from mino_nexus.resources.project_pool_config_store import project_env_summary
    from mino_nexus.resources.pool_account_store import count_accounts

    with session_scope() as db:
        project_rows = [_project_dict(r) for r in db.query(Project).order_by(Project.updated_at.desc()).all()]
        apps_by_pid: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in db.query(App).all():
            apps_by_pid[str(row.project_id or "")].append(_app_dict(row))
        from mino_nexus.models.project_script_repo import ProjectScriptRepo

        repos = {str(r.project_id): (_public_repo_url(r.url), str(r.branch or "")) for r in db.query(ProjectScriptRepo).all()}

    out: list[dict[str, Any]] = []
    for p in project_rows:
        pid = str(p.get("id") or "")
        if not pid:
            continue
        case_n = count_cases(pid)
        apps_raw = apps_by_pid.get(pid, [])
        apps_out = [_public_app(a, project_case_count=case_n) for a in apps_raw]
        knowledge_count = sum(int((a.get("automation_stats") or {}).get("knowledge_count") or 0) for a in apps_out)
        slim_env = p.get("env") if isinstance(p.get("env"), dict) else {}
        summary = project_env_summary(slim_env)
        summary["pool_account_count"] = count_accounts(pid)
        out.append(
            {
                "id": p.get("id"),
                "uid": p.get("uid"),
                "name": p.get("name"),
                "description": p.get("description"),
                "env_summary": summary,
                "repo_url": repos.get(pid, ("", ""))[0],
                "repo_branch": repos.get(pid, ("", ""))[1],
                "apps": apps_out,
                "app_count": len(apps_out),
                "case_count": case_n,
                "knowledge_count": knowledge_count,
                **_owner_public(p),
            }
        )
    return out


def create_project(name: str, description: str = "", owner: dict[str, Any] | None = None) -> dict[str, Any]:
    from mino_nexus.core.ids import serial

    root = _root()
    now = _now()
    row = {
        "id": serial([str(item.get("id") or "") for item in root["projects"]], "PRJ"),
        "uid": str(uuid.uuid4()),
        "name": str(name or "").strip() or "未命名项目",
        "description": str(description or ""),
        "env": default_project_env(),
        **_owner_from(owner),
        "created_at": now,
        "updated_at": now,
    }
    root["projects"].append(row)
    _save(root)
    return copy.deepcopy(row)


def create_app(
    project_id: str,
    *,
    name: str,
    description: str = "",
    platforms: str = "",
    env: dict | None = None,
    owner: dict[str, Any] | None = None,
) -> dict[str, Any]:
    require_project(project_id)
    from mino_nexus.core.platform_contract import platform_set
    if not isinstance(platforms, str):
        raise ValueError("platform_set_required")
    platforms = ",".join(platform_set(platforms.split(",") if platforms else []))
    from mino_nexus.core.ids import serial

    root = _root()
    now = _now()
    row = {
        "id": serial([str(item.get("id") or "") for item in root["apps"]], "APP"),
        "uid": str(uuid.uuid4()),
        "name": str(name or "").strip() or "未命名应用",
        "description": str(description or ""),
        "platforms": str(platforms or ""),
        "env": env if isinstance(env, dict) else {},
        "project_id": project_id,
        **_owner_from(owner),
        "created_at": now,
        "updated_at": now,
    }
    root["apps"].append(row)
    _save(root)
    return copy.deepcopy(row)


def get_app_detail(app_id: str) -> dict[str, Any]:
    app = require_app(app_id)
    project = find_project(str(app.get("project_id") or ""))
    row = _public_app(app, detail=True)
    row["project_name"] = (project or {}).get("name")
    row["project_uid"] = (project or {}).get("uid")
    if project:
        row["project_created_by"] = project.get("created_by")
        row["project_created_by_name"] = project.get("created_by_name")
    return row


def update_app_env(app_id: str, env: dict) -> dict[str, Any]:
    """旧接口：把内容写进所属项目的 test 环境。"""
    app = require_app(app_id)
    pid = str(app.get("project_id") or "")
    project = require_project(pid)
    from mino_nexus.resources.project_env import validate_environment_write
    doc = normalize_stored_project_env(project.get("env") or default_project_env())
    validate_environment_write(doc)
    # This legacy endpoint edits values only. Channel/platform changes use project env.
    if not isinstance(env, dict) or any(k in env for k in ("channels", "profiles", "environments")):
        raise ValueError("请使用项目环境入口修改渠道或环境结构")
    channels = {ch["id"]: ch for ch in doc["channels"]}
    for cid, block in env.items():
        if cid not in channels or not isinstance(block, dict):
            raise ValueError("应用环境包含未知渠道；请使用项目环境入口")
    test = dict(doc.get("profiles", {}).get("test") or {})
    for cid, block in env.items():
        test[cid] = {**(test.get(cid) or {}), **block}
    doc.setdefault("profiles", {})["test"] = test
    return save_project_env(pid, doc)


def save_project_env(project_id: str, doc: dict[str, Any]) -> dict[str, Any]:
    from mino_nexus.resources.project_pool_config_store import (
        extract_pool_config_from_doc,
        load_pool_config,
        merge_pool_config_into_doc,
        save_pool_config,
        strip_pool_keys_from_doc,
    )

    pid = str(project_id or "").strip()
    require_project(pid)
    src = dict(doc or {})
    from mino_nexus.resources.application_channels import validate_application_channels
    validate_application_channels(src, _apps_of(_root(), pid))
    from mino_nexus.resources.project_env import validate_environment_write
    validate_environment_write(src)
    pool_patch = extract_pool_config_from_doc(src)
    if pool_patch:
        save_pool_config(pid, pool_patch)
    runtime = strip_pool_keys_from_doc(src)
    root = _root()
    for p in root["projects"]:
        if p.get("id") == pid:
            p["env"] = runtime
            p["updated_at"] = _now()
            break
    _save(root)
    return merge_pool_config_into_doc(runtime, load_pool_config(pid))


def update_app_record(app_id: str, **fields: Any) -> dict[str, Any]:
    if "platforms" in fields and fields["platforms"] is not None:
        from mino_nexus.core.platform_contract import platform_set
        value = fields["platforms"]
        if not isinstance(value, str):
            raise ValueError("platform_set_required")
        fields["platforms"] = ",".join(platform_set(value.split(",") if value else []))
    require_app(app_id)
    root = _root()
    for a in root["apps"]:
        if a.get("id") == app_id:
            a.update({k: v for k, v in fields.items() if v is not None})
            a["updated_at"] = _now()
            _save(root)
            return copy.deepcopy(a)
    raise KeyError("App not found")


def delete_app(app_id: str) -> dict[str, Any]:
    app = require_app(app_id)
    name = app.get("name")
    project_id = app.get("project_id")
    root = _root()
    root["apps"] = [a for a in root["apps"] if a.get("id") != app_id]
    _save(root)
    return {"id": app_id, "name": name, "project_id": project_id}


def delete_project(project_id: str) -> dict[str, Any]:
    from mino_nexus.resources.project_pool_config_store import delete_pool_config
    from mino_nexus.resources.pool_account_store import replace_all

    project = require_project(project_id)
    name = project.get("name")
    pid = str(project_id or "").strip()
    replace_all(pid, [])
    delete_pool_config(pid)
    root = _root()
    apps = _apps_of(root, pid)
    app_ids = [str(a.get("id")) for a in apps]
    app_names = [a.get("name") for a in apps]
    root["apps"] = [a for a in root["apps"] if a.get("project_id") != pid]
    root["projects"] = [p for p in root["projects"] if p.get("id") != pid]
    _save(root)
    return {"id": pid, "name": name, "app_ids": app_ids, "app_names": app_names}


def find_test_account(
    *,
    account_id: str = "",
    account_ident: str = "",
    project_id: str = "",
    app_id: str = "",
) -> dict[str, Any] | None:
    """在项目号池里找被测产品的登录账号，不是 Mino 管理员。"""
    want_id = str(account_id or "").strip()
    want_ident = str(account_ident or "").strip()
    if not want_id and not want_ident:
        return None
    pids: list[str] = []
    if str(project_id or "").strip():
        pids.append(str(project_id).strip())
    elif str(app_id or "").strip():
        app = find_app(str(app_id).strip())
        if app and app.get("project_id"):
            pids.append(str(app.get("project_id")))
    else:
        root = _root()
        pids = [str(p.get("id") or "") for p in root["projects"] if isinstance(p, dict) and p.get("id")]
    seen: set[str] = set()
    for pid in pids:
        if not pid or pid in seen:
            continue
        seen.add(pid)
        try:
            doc = project_env(pid)
        except KeyError:
            continue
        for row in list_test_accounts(doc, project_id=pid):
            ident = account_ident_of(row)
            row_aid = str(row.get("account_id") or row.get("id") or "")
            if want_id and row_aid == want_id:
                return {**row, "project_id": pid, "account_ident": ident}
            if want_ident and ident == want_ident:
                return {**row, "project_id": pid, "account_ident": ident}
    return None
