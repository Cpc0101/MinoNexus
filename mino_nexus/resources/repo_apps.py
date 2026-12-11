"""脚本仓库的应用清单：agent 把 config.yaml 的 apps 同步过来，供 Workbench 只读展示和 case_run 核对。

脚本仓认 key（platform / package / url）；Nexus 认 app_id。同步时若未带 app_id，
按 key 对齐或自动创建项目下的应用，并把映射写进清单。脚本仓只声明应用身份；登录方式、验证码策略、Gmail 收件箱和自动补号序列属于 Nexus 项目环境配置，不得进入同步载荷。
"""
from __future__ import annotations

import re
import time
from typing import Any

_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
_APP_ID = re.compile(r"^[A-Za-z0-9_.:\-]{1,120}$")
_PLATFORMS = frozenset({"android", "ios", "web", "mac", "win", "api"})
_IDENTITY = ("package", "bundle_id", "url")
_SECRET_WORDS = ("password", "passwd", "token", "otp", "secret", "key", "credential")
_MAX_APPS = 32


def validate_apps(apps: Any, *, ignored: dict[str, list[str]] | None = None) -> dict[str, dict[str, Any]]:
    """返回清洗后的 apps；不合法抛 ValueError，message 指明哪个应用哪一项。

    Nexus 只保存应用身份（platform / app_id / package / bundle_id / url）。脚本仓
    config.yaml 里的 fixtures、权限选择器等非身份字段会被投影掉；传入 ``ignored``
    时按应用收集字段名并回报，不因为整项同步而失败。

    app_id 可选：缺省时由 save() 按 key 对齐或创建 Nexus 应用后回填。
    """
    if not isinstance(apps, dict) or not apps:
        raise ValueError("apps 必须是非空对象")
    if len(apps) > _MAX_APPS:
        raise ValueError(f"apps 最多 {_MAX_APPS} 个应用")
    out: dict[str, dict[str, Any]] = {}
    for key, row in apps.items():
        name = str(key)
        if not _KEY.match(name):
            raise ValueError(f"应用 key {name!r} 不合法：要求英文字母开头，只含英文字母、数字、下划线，最长 32")
        if not isinstance(row, dict):
            raise ValueError(f"应用 {name}：内容必须是对象")
        _no_secrets(name, row)
        platform = str(row.get("platform") or "").strip().lower()
        if platform not in _PLATFORMS:
            raise ValueError(f"应用 {name}：platform 必须是 {'/'.join(sorted(_PLATFORMS))}")
        clean: dict[str, Any] = {"platform": platform}
        app_id = row.get("app_id")
        if app_id is not None and str(app_id).strip():
            if not isinstance(app_id, str) or not _APP_ID.match(app_id.strip()):
                raise ValueError(f"应用 {name}：app_id 不合法")
            clean["app_id"] = app_id.strip()
        _identity(name, row, clean, allowed={"platform", "app_id", "envs", *_IDENTITY},
                  ignored=ignored, ignored_prefix="")
        envs = row.get("envs")
        if envs is not None:
            if not isinstance(envs, dict):
                raise ValueError(f"应用 {name}：envs 必须是对象")
            env_out: dict[str, dict[str, Any]] = {}
            for env, block in envs.items():
                label = f"{name}.envs.{env}"
                if not isinstance(block, dict):
                    raise ValueError(f"应用 {label}：内容必须是对象")
                _no_secrets(label, block)
                picked: dict[str, Any] = {}
                _identity(label, block, picked, allowed=set(_IDENTITY),
                          ignored=ignored, ignored_prefix=f"envs.{env}.")
                if picked:
                    env_out[str(env)] = picked
            if env_out:
                clean["envs"] = env_out
        out[name] = clean
    return out


def _no_secrets(label: str, row: dict) -> None:
    for field in row:
        low = str(field).lower()
        if any(word in low for word in _SECRET_WORDS):
            raise ValueError(
                f"应用 {label}：不允许出现敏感字段 {field}（登录方式、验证码策略和自动补号序列由 Nexus 项目环境配置管理；脚本仓只写应用身份）"
            )


def _identity(label: str, row: dict, into: dict, *, allowed: set[str],
              ignored: dict[str, list[str]] | None = None, ignored_prefix: str = "") -> None:
    for field in row:
        if field not in allowed:
            if ignored is None:
                continue
            bucket = ignored.setdefault(label.split(".envs.", 1)[0], [])
            name = f"{ignored_prefix}{field}"
            if name not in bucket:
                bucket.append(name)
    for field in _IDENTITY:
        if field not in row:
            continue
        value = row[field]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"应用 {label}：{field} 必须是非空字符串")
        value = value.strip()
        if field == "url" and not re.match(r"^https?://\S+$", value):
            raise ValueError(f"应用 {label}：url 必须以 http:// 或 https:// 开头")
        into[field] = value


def get(project_id: str) -> dict[str, Any]:
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.project_repo_apps import ProjectRepoApps

    pid = str(project_id or "").strip()
    empty = {"project_id": pid, "revision": "", "branch": "", "apps": {}, "synced_by": "", "synced_at": 0}
    with session_scope() as db:
        row = db.get(ProjectRepoApps, pid)
        if row is None:
            return empty
        return {"project_id": pid, "revision": str(row.revision or ""), "branch": str(row.branch or ""),
                "apps": dict(row.apps or {}), "synced_by": str(row.synced_by or ""), "synced_at": int(row.synced_at or 0)}


def save(project_id: str, revision: str, branch: str, apps: Any, synced_by: str,
         remove: Any = None, owner: dict[str, Any] | None = None, *,
         replace_all: bool = False) -> dict[str, Any]:
    """保存脚本仓应用清单。

    默认按差异更新：apps 里的应用按 key 新增或整项替换，remove 里的 key 删除，其余原样保留。
    当 replace_all=True 时，以 apps 作为该提交下完整 config.yaml 快照覆盖清单（同时保留已有 key 的 app_id 绑定）。
    未带 app_id 的项会按 key 对齐项目里已有应用，或自动创建后再写入清单。
    """
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.project_repo_apps import ProjectRepoApps

    pid = str(project_id or "").strip()
    drop = [str(key) for key in (remove or [])] if isinstance(remove, (list, tuple)) else []
    if remove is not None and not isinstance(remove, (list, tuple)):
        raise ValueError("remove 必须是应用 key 的数组")
    ignored_fields: dict[str, list[str]] = {}
    if replace_all:
        if drop:
            raise ValueError("replace_all 模式下不能同时传 remove")
        changed = validate_apps(apps, ignored=ignored_fields)
        previous_all = get(pid)["apps"]
        cleaned = dict(changed)
        previous = {k: v for k, v in previous_all.items() if k in cleaned}
    else:
        changed = validate_apps(apps, ignored=ignored_fields) if apps else {}
        if not changed and not drop:
            raise ValueError("apps 和 remove 不能同时为空")
        overlap = sorted(set(changed) & set(drop))
        if overlap:
            raise ValueError(f"应用 {', '.join(overlap)} 同时出现在 apps 和 remove 里")
        previous = {k: v for k, v in get(pid)["apps"].items() if k not in drop}
        cleaned = dict(previous)
        cleaned.update(changed)
    if not cleaned:
        raise ValueError("同步后项目不能没有任何应用")
    if len(cleaned) > _MAX_APPS:
        raise ValueError(f"apps 最多 {_MAX_APPS} 个应用")
    cleaned = _bind_app_ids(pid, cleaned, previous=previous, owner=owner)
    with session_scope() as db:
        row = db.get(ProjectRepoApps, pid)
        if row is None:
            row = ProjectRepoApps(project_id=pid)
            db.add(row)
        row.revision = str(revision or "").strip()[:120]
        row.branch = str(branch or "").strip()[:200]
        row.apps = cleaned
        row.synced_by = str(synced_by or "")[:120]
        row.synced_at = int(time.time())
        db.flush()
    result = get(pid)
    if ignored_fields:
        result["ignored_fields"] = {key: sorted(value) for key, value in sorted(ignored_fields.items())}
    return result


def _bind_app_ids(
    project_id: str,
    apps: dict[str, dict[str, Any]],
    *,
    previous: dict[str, dict[str, Any]],
    owner: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    from mino_nexus.resources import project_store as ps

    project_apps = [a for a in ps.list_apps(project_id) if isinstance(a, dict)]
    by_id = {str(a.get("id") or ""): a for a in project_apps if a.get("id")}
    by_name = {}
    for a in project_apps:
        name = str(a.get("name") or "").strip()
        if name and name not in by_name:
            by_name[name] = a
    out: dict[str, dict[str, Any]] = {}
    for key, row in apps.items():
        item = dict(row)
        app_id = str(item.get("app_id") or "").strip()
        if not app_id:
            app_id = str((previous.get(key) or {}).get("app_id") or "").strip()
        if app_id and app_id not in by_id:
            raise ValueError(f"应用 {key}：app_id={app_id} 不在本项目")
        if not app_id:
            existing = by_name.get(key)
            if existing is not None:
                app_id = str(existing.get("id") or "")
            else:
                created = ps.create_app(
                    project_id,
                    name=key,
                    description=f"由脚本仓 key={key} 同步创建",
                    platforms=str(item.get("platform") or ""),
                    owner=owner,
                )
                app_id = str(created.get("id") or "")
                by_id[app_id] = created
                by_name[key] = created
        if not app_id:
            raise ValueError(f"应用 {key}：无法对齐或创建 Nexus 应用")
        item["app_id"] = app_id
        out[key] = item
    return out


def has_app(project_id: str, app_id: str) -> bool | None:
    """项目没有清单返回 None（不校验）；有清单时看 app_id 是否等于其中某个应用的 app_id。"""
    doc = get(project_id)
    if not doc["apps"]:
        return None
    wanted = str(app_id or "").strip()
    return any(str((row or {}).get("app_id") or "") == wanted for row in doc["apps"].values())


def key_for_app(project_id: str, app_id: str) -> str:
    """清单里与 Nexus app_id 对应的脚本仓 key；没有则空串。"""
    wanted = str(app_id or "").strip()
    if not wanted:
        return ""
    for key, row in (get(project_id).get("apps") or {}).items():
        if str((row or {}).get("app_id") or "") == wanted:
            return str(key)
    return ""


_SCP_GIT_URL = re.compile(r"^(?:[^@/\s]+@)?([^:/\s]+):(.+)$")
_SAFE_REVISION = re.compile(r"^[0-9a-fA-F]{7,64}$")


def normalize_repo_url(url: Any) -> str:
    """把 HTTPS/SSH Git 地址归一化成可比较的 `host/path`（剥离凭据、协议与尾部 .git）。"""
    from urllib.parse import urlsplit

    text = str(url or "").strip()
    if not text:
        return ""
    if "://" in text:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
        if parts.port and not ((parts.scheme == "https" and parts.port == 443)
                               or (parts.scheme == "http" and parts.port == 80)
                               or (parts.scheme == "ssh" and parts.port == 22)):
            host = f"{host}:{parts.port}"
        path = parts.path.strip("/")
    else:
        matched = _SCP_GIT_URL.match(text)
        if not matched:
            return text.rstrip("/").lower()
        host = matched.group(1).lower()
        path = matched.group(2).strip("/")
    if path.lower().endswith(".git"):
        path = path[:-4]
    path = path.strip("/")
    if not host or not path:
        return ""
    return f"{host}/{path}".lower()


def sync_from_node(
    node_id: str,
    owner_user_id: str,
    *,
    project_id: str = "",
    repo_url: str = "",
    revision: str = "",
    branch: str = "",
    apps: Any = None,
    replace_all: bool = True,
) -> dict[str, Any]:
    """由已认证 Scout 节点代表其归属账号同步已提交的 config.yaml 应用清单。"""
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.auth import User
    from mino_nexus.models.project_script_repo import ProjectScriptRepo
    from mino_nexus.resources.project_members import require_project_access, visible_project_ids

    uid = str(owner_user_id or "").strip()
    nid = str(node_id or "").strip()
    if not uid or not nid:
        raise PermissionError("node_owner_required")
    rev = str(revision or "").strip()
    if not rev or not _SAFE_REVISION.fullmatch(rev):
        raise ValueError("revision 必须是已提交的 Git commit SHA（7-64 位十六进制）")
    br = str(branch or "").strip()
    if br and (br.startswith("-") or any(c.isspace() for c in br)):
        raise ValueError("branch 不合法")
    with session_scope() as db:
        user = db.get(User, uid)
        if user is None:
            raise PermissionError("node_owner_account_missing")
        owner_sess = {
            "user_id": str(user.user_id),
            "username": str(user.username or user.email or user.user_id),
            "name": str(user.name or user.username or user.email or user.user_id),
        }
    norm_url = normalize_repo_url(repo_url)
    pid = str(project_id or "").strip()
    if pid:
        require_project_access(pid, owner_sess)
        with session_scope() as db:
            bound = db.get(ProjectScriptRepo, pid)
            bound_norm = normalize_repo_url(bound.url) if bound and bound.url else ""
        if norm_url and bound_norm and norm_url != bound_norm:
            raise ValueError("repo_url_mismatch: 仓库地址与该项目绑定的脚本仓库不一致")
    else:
        if not norm_url:
            raise ValueError("未指定 project_id 时必须提供 repo_url")
        visible = visible_project_ids(owner_sess)
        with session_scope() as db:
            matches = [
                str(row.project_id)
                for row in db.query(ProjectScriptRepo).all()
                if row.project_id in visible and normalize_repo_url(row.url) == norm_url
            ]
        if not matches:
            raise KeyError("project_repo_not_bound")
        if len(matches) > 1:
            raise ValueError(f"project_repo_ambiguous: 多个项目绑定了同一脚本仓库，请显式传入 project_id（{', '.join(sorted(matches))}）")
        pid = matches[0]
    return save(
        pid,
        rev,
        br,
        apps,
        synced_by=f"scout:{nid}:{uid}",
        owner=owner_sess,
        replace_all=bool(replace_all),
    )
