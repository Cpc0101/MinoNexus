from __future__ import annotations

import json
import logging
import os
import re
import shlex
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from mino_nexus.casework import fabric_run_store as store

logger = logging.getLogger(__name__)

FABRIC_PREFIX = "/fabric"
RUN_PATH = f"{FABRIC_PREFIX}/runs"
REVISION_PATTERN = r"^[0-9a-fA-F]{40}$"
CASE_PATTERN = r"^[a-zA-Z0-9_.-]{1,128}$"
ALLOWED_PLATFORMS = frozenset({"web", "ios", "android", "desktop"})
ALLOWED_DESKTOP_DRIVERS = frozenset({"auto", "cua", "electron", "mac2", "windows", "none"})
_DESKTOP_PLATFORMS = ("desktop", "mac", "macos", "windows", "win", "linux")
_DESKTOP_PLATFORM_SET = frozenset(_DESKTOP_PLATFORMS)
TERMINAL = frozenset({"passed", "failed", "timed_out", "cancelled"})


class RunConflict(Exception):
    pass


def redact_text(text: str, secret_values: list[str] | tuple[str, ...] = ()) -> str:
    out = str(text or "")
    for secret in secret_values:
        if secret:
            out = out.replace(secret, "[redacted]")
    return out


def validate_repo_url(value: str) -> str:
    if (not isinstance(value, str) or not value or value.startswith("-")
            or re.search(r"[\s\x00-\x1f\x7f-\x9f]", value)):
        raise ValueError("Invalid repository URL")
    parsed = urlsplit(value)
    if parsed.scheme in {"https", "http"}:
        if not parsed.hostname or parsed.username is not None or "\\" in value:
            raise ValueError("Invalid repository URL")
        _ = parsed.port
    elif not (os.environ.get("MINO_FABRIC_ALLOW_LOCAL_REPOS") == "1"
              and not parsed.scheme and not parsed.netloc and not value.startswith("//")
              and ":" not in value and "\\" not in value):
        raise ValueError("Repository must use HTTP or HTTPS")
    allowed = os.environ.get("MINO_FABRIC_ALLOWED_REPOS")
    if allowed is not None and not any(value.startswith(p.strip()) for p in allowed.split(",") if p.strip()):
        raise ValueError("Repository is not allowed")
    return value


def _parse_platforms(raw: str) -> list[str]:
    items = [part.strip().lower() for part in re.split(r"[,;/\s]+", str(raw or "")) if part.strip()]
    return list(dict.fromkeys(items))


def _resolve_env_base_url(
    env_doc: dict,
    env_name: str,
    *,
    app_id: str = "",
    repo_apps_doc: dict | None = None,
) -> str:
    profiles = env_doc.get("profiles") if isinstance(env_doc.get("profiles"), dict) else {}
    snap = profiles.get(env_name) if isinstance(profiles.get(env_name), dict) else {}
    channels = [c for c in (env_doc.get("channels") or []) if isinstance(c, dict)]

    def _channel_url(ch: dict) -> str:
        field = str(ch.get("field") or "")
        if field != "base_url":
            return ""
        cid = str(ch.get("id") or "")
        block = snap.get(cid)
        if isinstance(block, dict):
            val = str(block.get("base_url") or "").strip()
            if val:
                return val
        return ""

    aid = str(app_id or "").strip()
    if aid:
        for ch in channels:
            if str(ch.get("app_id") or "").strip() == aid:
                val = _channel_url(ch)
                if val:
                    return val
        apps_map = (repo_apps_doc or {}).get("apps") if isinstance(repo_apps_doc, dict) else {}
        if isinstance(apps_map, dict):
            for entry in apps_map.values():
                if not isinstance(entry, dict) or str(entry.get("app_id") or "").strip() != aid:
                    continue
                envs_cfg = entry.get("envs") if isinstance(entry.get("envs"), dict) else {}
                env_block = envs_cfg.get(env_name) if isinstance(envs_cfg.get(env_name), dict) else {}
                val = str(env_block.get("url") or entry.get("url") or "").strip()
                if val:
                    return val
    for preferred in ("web", "api", "server"):
        for ch in channels:
            if str(ch.get("id") or "") == preferred:
                val = _channel_url(ch)
                if val:
                    return val
    for ch in channels:
        val = _channel_url(ch)
        if val:
            return val
    return ""


def _platform_matches(requested: str, candidate: str) -> bool:
    req = str(requested or "").strip().lower()
    cand = str(candidate or "").strip().lower()
    if not req or not cand or req == cand:
        return True
    return req in _DESKTOP_PLATFORM_SET and cand in _DESKTOP_PLATFORM_SET


def _resolve_app_bundle_id(
    app: dict,
    env_doc: dict,
    *,
    env_name: str = "",
    platform: str = "",
    repo_apps_doc: dict | None = None,
) -> str:
    aid = str(app.get("id") or "").strip()
    plat = str(platform or "").strip().lower()
    profile_key = str(env_name or env_doc.get("default_profile") or "test").strip()
    apps_map = (repo_apps_doc or {}).get("apps") if isinstance(repo_apps_doc, dict) else {}
    if isinstance(apps_map, dict) and aid:
        for entry in apps_map.values():
            if not isinstance(entry, dict) or str(entry.get("app_id") or "").strip() != aid:
                continue
            entry_plat = str(entry.get("platform") or "").strip().lower()
            if not _platform_matches(plat, entry_plat):
                continue
            envs_cfg = entry.get("envs") if isinstance(entry.get("envs"), dict) else {}
            env_block = envs_cfg.get(profile_key) if isinstance(envs_cfg.get(profile_key), dict) else {}
            val = str(
                env_block.get("bundle_id") or env_block.get("bundle") or env_block.get("package")
                or entry.get("bundle_id") or entry.get("bundle") or entry.get("package") or ""
            ).strip()
            if val:
                return val

    profiles = env_doc.get("profiles") if isinstance(env_doc.get("profiles"), dict) else {}
    snap = profiles.get(profile_key) if isinstance(profiles.get(profile_key), dict) else {}
    channels = [c for c in (env_doc.get("channels") or []) if isinstance(c, dict)]
    if plat in _DESKTOP_PLATFORM_SET:
        wanted_platforms = [plat, *(p for p in _DESKTOP_PLATFORMS if p != plat)]
    elif plat:
        wanted_platforms = [plat]
    else:
        wanted_platforms = ["ios", "android", *_DESKTOP_PLATFORMS]

    channel_passes = [True, False] if aid else [False]
    for require_aid in channel_passes:
        for target_plat in wanted_platforms:
            for ch in channels:
                ch_aid = str(ch.get("app_id") or "").strip()
                if require_aid:
                    if ch_aid != aid:
                        continue
                elif ch_aid:
                    continue
                if str(ch.get("platform") or "").strip().lower() != target_plat:
                    continue
                field = str(ch.get("field") or "")
                if field not in {"bundle", "package"}:
                    continue
                block = snap.get(str(ch.get("id") or ""))
                if isinstance(block, dict):
                    val = str(block.get(field) or "").strip()
                    if val:
                        return val

    snap_fallbacks = {
        "ios": (("ios", "bundle"),),
        "android": (("android", "package"),),
        "desktop": (("desktop", "bundle"), ("mac", "bundle"), ("macos", "bundle")),
        "mac": (("mac", "bundle"), ("macos", "bundle")),
        "macos": (("macos", "bundle"), ("mac", "bundle")),
    }
    for target_plat in wanted_platforms:
        for cid, field in snap_fallbacks.get(target_plat, ()):
            block = snap.get(cid)
            if isinstance(block, dict):
                val = str(block.get(field) or "").strip()
                if val:
                    return val
    return ""


def _resolve_app_path(
    app: dict,
    env_doc: dict,
    *,
    env_name: str = "",
    platform: str = "",
    repo_apps_doc: dict | None = None,
) -> str:
    plat = str(platform or "").strip().lower()
    if plat and plat not in _DESKTOP_PLATFORM_SET:
        return ""
    aid = str(app.get("id") or "").strip()
    profile_key = str(env_name or env_doc.get("default_profile") or "test").strip()
    apps_map = (repo_apps_doc or {}).get("apps") if isinstance(repo_apps_doc, dict) else {}
    if isinstance(apps_map, dict) and aid:
        for entry in apps_map.values():
            if not isinstance(entry, dict) or str(entry.get("app_id") or "").strip() != aid:
                continue
            entry_plat = str(entry.get("platform") or "").strip().lower()
            if entry_plat and entry_plat not in _DESKTOP_PLATFORM_SET:
                continue
            envs_cfg = entry.get("envs") if isinstance(entry.get("envs"), dict) else {}
            env_block = envs_cfg.get(profile_key) if isinstance(envs_cfg.get(profile_key), dict) else {}
            val = str(
                env_block.get("app_path") or env_block.get("path")
                or entry.get("app_path") or entry.get("path") or ""
            ).strip()
            if val:
                return val

    profiles = env_doc.get("profiles") if isinstance(env_doc.get("profiles"), dict) else {}
    snap = profiles.get(profile_key) if isinstance(profiles.get(profile_key), dict) else {}
    channels = [c for c in (env_doc.get("channels") or []) if isinstance(c, dict)]
    wanted_platforms = [plat, *(p for p in _DESKTOP_PLATFORMS if p != plat)] if plat else list(_DESKTOP_PLATFORMS)

    channel_passes = [True, False] if aid else [False]
    for require_aid in channel_passes:
        for target_plat in wanted_platforms:
            for ch in channels:
                ch_aid = str(ch.get("app_id") or "").strip()
                if require_aid:
                    if ch_aid != aid:
                        continue
                elif ch_aid:
                    continue
                if str(ch.get("platform") or "").strip().lower() != target_plat:
                    continue
                field = str(ch.get("field") or "")
                if field not in {"app_path", "path"}:
                    continue
                block = snap.get(str(ch.get("id") or ""))
                if isinstance(block, dict):
                    val = str(block.get(field) or "").strip()
                    if val:
                        return val

    for cid, field in (
        ("desktop", "app_path"), ("desktop", "path"),
        ("win", "path"), ("windows", "path"),
        ("mac", "app_path"), ("mac", "path"),
        ("macos", "app_path"), ("macos", "path"),
        ("linux", "app_path"), ("linux", "path"),
    ):
        block = snap.get(cid)
        if isinstance(block, dict):
            val = str(block.get(field) or "").strip()
            if val:
                return val
    return ""


def project_defaults(
    project_id: str,
    app_id: str = "",
    user_id: str = "",
    *,
    lark_configured: bool = False,
) -> dict:
    from mino_nexus.casework import script_workspace
    from mino_nexus.resources import (
        pool_account_store,
        project_case_reader,
        project_env,
        project_store,
        repo_apps,
        resource_pool,
    )

    pid = str(project_id or "").strip()
    aid = str(app_id or "").strip()
    repo = script_workspace.get_repo(pid)
    repo_url = script_workspace.public_url(repo.get("url") or "")
    repo_apps_doc = repo_apps.get(pid)
    default_branch = str(repo.get("branch") or repo_apps_doc.get("branch") or "").strip()
    env_doc = project_store.project_env(pid)
    default_profile = str(env_doc.get("default_profile") or "test").strip()

    apps_out: list[dict] = []
    repo_apps_map = repo_apps_doc.get("apps") if isinstance(repo_apps_doc.get("apps"), dict) else {}
    channels = [c for c in (env_doc.get("channels") or []) if isinstance(c, dict)]
    for app in project_store.list_apps(pid):
        current_id = str(app.get("id") or "").strip()
        platforms = _parse_platforms(str(app.get("platforms") or ""))
        for entry in repo_apps_map.values():
            if isinstance(entry, dict) and str(entry.get("app_id") or "").strip() == current_id:
                p = str(entry.get("platform") or "").strip().lower()
                if p and p not in platforms:
                    platforms.append(p)
        for ch in channels:
            if str(ch.get("app_id") or "").strip() == current_id:
                p = str(ch.get("platform") or "").strip().lower()
                if p and p not in platforms:
                    platforms.append(p)
        bundle_id = _resolve_app_bundle_id(
            app, env_doc, env_name=default_profile, repo_apps_doc=repo_apps_doc,
        )
        app_path = _resolve_app_path(
            app, env_doc, env_name=default_profile, repo_apps_doc=repo_apps_doc,
        )
        apps_out.append({
            "id": current_id,
            "name": str(app.get("name") or current_id),
            "platforms": platforms,
            "repo_url": repo_url,
            "default_branch": default_branch,
            "bundle_id": bundle_id,
            "app_path": app_path,
        })

    envs_out: list[dict] = []
    for env_row in env_doc.get("environments") or []:
        if not isinstance(env_row, dict):
            continue
        name = str(env_row.get("key") or "").strip()
        if not name:
            continue
        envs_out.append({
            "name": name,
            "base_url": _resolve_env_base_url(env_doc, name, app_id=aid, repo_apps_doc=repo_apps_doc),
            "is_default": name == default_profile,
        })

    accounts_out: list[dict] = []
    for acc in pool_account_store.list_accounts(pid):
        if aid:
            acc_apps = [str(x).strip() for x in (acc.get("app_ids") or []) if str(x).strip()]
            if acc_apps and aid not in acc_apps:
                continue
        lease = acc.get("lease") if isinstance(acc.get("lease"), dict) else {}
        leased = bool(lease.get("run_id")) and not resource_pool.lease_expired(lease)
        if acc.get("locked"):
            status = "locked"
        elif leased:
            status = "leased"
        else:
            status = str((acc.get("facets") or {}).get("health") or "available")
        accounts_out.append({
            "id": str(acc.get("id") or acc.get("account_id") or ""),
            "label": project_env.account_ident(acc) or str(acc.get("id") or ""),
            "env": str(acc.get("env") or "test"),
            "status": status,
        })

    cases_out: list[dict] = []
    for case in project_case_reader.list_cases(pid):
        if str(case.get("deleted") or "") not in ("", "0"):
            continue
        case_app = str(case.get("app_id") or "").strip()
        if aid and case_app and case_app != aid:
            continue
        cases_out.append({
            "case_id": str(case.get("case_id") or ""),
            "title": str(case.get("name") or case.get("title") or case.get("case_id") or ""),
            "platform": str(case.get("platform") or ""),
        })

    latest_revision = ""
    uid = str(user_id or "").strip()
    if uid and pid:
        recent_runs = store.list_runs(uid, pid, limit=1)
        if recent_runs:
            rev = str(recent_runs[0].get("revision") or "").strip()
            if re.fullmatch(REVISION_PATTERN, rev):
                latest_revision = rev

    return {
        "project_id": pid,
        "repo_url": repo_url,
        "default_branch": default_branch,
        "latest_revision": latest_revision,
        "apps": apps_out,
        "environments": envs_out,
        "accounts": accounts_out,
        "cases": cases_out,
        "lark_configured": bool(lark_configured),
    }


def _apply_project_defaults(payload: dict) -> dict:
    resolved = dict(payload)
    pid = str(resolved.get("project_id") or "").strip()
    if not pid:
        return resolved
    aid = str(resolved.get("app_id") or "").strip()
    env_name = str(resolved.get("env_name") or "").strip()
    plat = str(resolved.get("platform") or "").strip().lower()

    if not str(resolved.get("repo_url") or "").strip():
        from mino_nexus.casework import script_workspace

        bound_url = str(script_workspace.get_repo(pid).get("url") or "").strip()
        if bound_url:
            resolved["repo_url"] = bound_url

    need_base = not str(resolved.get("base_url") or "").strip()
    need_bundle = (bool(aid) or plat == "desktop") and not str(resolved.get("bundle_id") or "").strip()
    need_app_path = plat == "desktop" and not str(resolved.get("app_path") or "").strip()
    if need_base or need_bundle or need_app_path:
        from mino_nexus.resources import project_store, repo_apps

        try:
            env_doc = project_store.project_env(pid)
        except KeyError:
            env_doc = None
        if env_doc is not None:
            repo_apps_doc = repo_apps.get(pid)
            selected_env = env_name or str(env_doc.get("default_profile") or "test").strip()
            if need_base and selected_env:
                base_url = _resolve_env_base_url(
                    env_doc, selected_env, app_id=aid, repo_apps_doc=repo_apps_doc,
                )
                if base_url:
                    resolved["base_url"] = base_url
            if need_bundle or need_app_path:
                app: dict | None = None
                if aid:
                    found_app = project_store.find_app(aid)
                    if found_app and str(found_app.get("project_id") or "") == pid:
                        app = found_app
                elif plat == "desktop":
                    app = {}
                if app is not None:
                    if need_bundle:
                        bundle_id = _resolve_app_bundle_id(
                            app,
                            env_doc,
                            env_name=selected_env,
                            platform=plat,
                            repo_apps_doc=repo_apps_doc,
                        )
                        if bundle_id:
                            resolved["bundle_id"] = bundle_id
                    if need_app_path:
                        app_path = _resolve_app_path(
                            app,
                            env_doc,
                            env_name=selected_env,
                            platform=plat,
                            repo_apps_doc=repo_apps_doc,
                        )
                        if app_path:
                            resolved["app_path"] = app_path
    return resolved


def normalize_run_payload(payload: dict) -> dict:
    payload = _apply_project_defaults(payload)
    validate_repo_url(payload.get("repo_url"))
    revision = payload.get("revision")
    if not isinstance(revision, str) or not re.fullmatch(REVISION_PATTERN, revision):
        raise ValueError("Revision must be a 40-character hexadecimal SHA")
    cases = payload.get("cases")
    if (not isinstance(cases, list) or not 1 <= len(cases) <= 64
            or any(not isinstance(case, str) or not re.fullmatch(CASE_PATTERN, case) for case in cases)):
        raise ValueError("Expected 1 to 64 valid case IDs")
    required = ("client_request_id", "repo_url", "revision", "platform", "device_id")
    optional = (
        "app_id", "env_name", "base_url", "bundle_id", "app_path", "desktop_driver",
        "account_id", "parent_run_id", "requirement_uid", "stage_tag",
    )
    normalized = {key: payload[key].strip() for key in required}
    if not all(normalized.values()):
        raise ValueError("Required run fields must be non-empty")
    normalized["project_id"] = (payload.get("project_id") or "").strip()
    normalized.update({key: (payload.get(key) or "").strip() or None for key in optional})
    if normalized["account_id"] and not normalized["project_id"]:
        raise ValueError("project_id is required when account_id is specified")
    normalized["cases"] = list(cases)
    normalized["platform"] = normalized["platform"].lower()
    if normalized["platform"] not in ALLOWED_PLATFORMS:
        raise ValueError(
            f"Unsupported platform: {normalized['platform']}. Allowed: {', '.join(sorted(ALLOWED_PLATFORMS))}"
        )
    if normalized["desktop_driver"] is not None:
        normalized["desktop_driver"] = normalized["desktop_driver"].lower()
        if normalized["desktop_driver"] not in ALLOWED_DESKTOP_DRIVERS:
            raise ValueError(
                f"Unsupported desktop_driver: {normalized['desktop_driver']}. "
                f"Allowed: {', '.join(sorted(ALLOWED_DESKTOP_DRIVERS))}"
            )
    normalized["timeout_seconds"] = payload.get("timeout_seconds", 3600)
    normalized["notify_lark"] = bool(payload.get("notify_lark", True))
    workflow = _normalize_workflow_ref(payload.get("workflow"))
    if workflow is not None:
        if not normalized["project_id"]:
            raise ValueError("project_id is required when workflow is specified")
        normalized["workflow"] = workflow
    return normalized


_WORKFLOW_REF_FIELDS = ("workflow_id", "surface", "build", "inputs_hash")


def _normalize_workflow_ref(value) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - set(_WORKFLOW_REF_FIELDS):
        raise ValueError("workflow must be an object with workflow_id and optional surface/build/inputs_hash")
    ref = {}
    for key in _WORKFLOW_REF_FIELDS:
        raw = value.get(key)
        if raw is None:
            continue
        if not isinstance(raw, str) or len(raw) > 200:
            raise ValueError(f"workflow.{key} must be a string of at most 200 characters")
        ref[key] = raw.strip()
    if not ref.get("workflow_id"):
        raise ValueError("workflow.workflow_id is required")
    if ref.get("inputs_hash") and not re.fullmatch(r"[0-9a-f]{64}", ref["inputs_hash"]):
        raise ValueError("workflow.inputs_hash must be a 64-character lowercase hex digest")
    return ref


def job_mode() -> str:
    mode = (os.environ.get("CCG_FABRIC_JOB_MODE") or "template").strip().lower()
    if mode not in {"template", "legacy", "both"}:
        raise ValueError("CCG_FABRIC_JOB_MODE must be template, legacy, or both")
    return mode


RUNNER_TEMPLATE = "mino-runner"


def build_runner_params(run_id: str, payload: dict) -> dict[str, str]:
    params = {
        "run_id": run_id, "repo": payload["repo_url"], "sha": payload["revision"],
        "platform": payload["platform"], "cases": ",".join(payload["cases"]),
        "timeout": str(max(10, payload["timeout_seconds"] - 10)),
    }
    for option in ("base_url", "bundle_id", "app_path"):
        if payload.get(option):
            params[option] = payload[option]
    if payload["platform"] == "desktop" and payload.get("desktop_driver"):
        params["desktop_driver"] = payload["desktop_driver"]
    return params


def build_job_spec(run_id: str, payload: dict, device_sn: str) -> dict:
    mode = job_mode()
    spec: dict = {}
    if mode in {"template", "both"}:
        spec.update(template=RUNNER_TEMPLATE, params=build_runner_params(run_id, payload))
    if mode in {"legacy", "both"}:
        spec["argv"] = [*build_runner_argv(run_id, payload), "--device-sn", device_sn]
    return spec


def build_job_env(base_url: str, run_id: str, token: str, payload: dict) -> dict[str, str]:
    base = base_url.rstrip("/")
    env = {
        "MINO_UPLOAD_URL": f"{base}{RUN_PATH}/{run_id}/artifacts",
        "MINO_UPLOAD_TOKEN": token,
        "MINO_CALLBACK_URL": f"{base}{RUN_PATH}/{run_id}/callback",
        "MINO_RUNTIME_URL": f"{base}{RUN_PATH}/{run_id}/runtime",
    }
    if payload.get("account_id"):
        env["MINO_SECRETS_URL"] = f"{base}{RUN_PATH}/{run_id}/secrets"
    return env


def build_runner_argv(run_id: str, payload: dict) -> list[str]:
    command = os.environ.get("MINO_RUNNER_CMD", "").strip()
    if not command:
        argv = ["python3", "-m", "mino_runner"]
    else:
        try:
            argv = json.loads(command) if command.startswith("[") else shlex.split(command)
        except ValueError:
            argv = None
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) and arg for arg in argv):
            raise ValueError("MINO_RUNNER_CMD must specify a command")
    argv.extend([
        "run", "--run-id", run_id, "--repo", payload["repo_url"], "--sha", payload["revision"],
        "--platform", payload["platform"],
    ])
    argv.extend(["--cases", ",".join(payload["cases"]), "--timeout", str(max(10, payload["timeout_seconds"] - 10))])
    for option in ("base_url", "bundle_id", "app_path"):
        if payload.get(option):
            argv.extend(["--" + option.replace("_", "-"), payload[option]])
    if payload["platform"] == "desktop" and payload.get("desktop_driver"):
        argv.extend(["--desktop-driver", payload["desktop_driver"]])
    return argv


def _account_scope(account: dict, payload: dict) -> tuple[str, str]:
    app_ids = [str(x).strip() for x in (account.get("app_ids") or []) if str(x).strip()]
    scope_app_id = str(payload.get("app_id") or "").strip() or (app_ids[0] if app_ids else "")
    scope_env = str(payload.get("env_name") or "").strip() or str(account.get("env") or "test").strip() or "test"
    return scope_app_id, scope_env


def _leased_credentials(project_id: str, account: dict, account_id: str, run_id: str, payload: dict) -> dict:
    from mino_nexus.resources import pool_account_store

    scope_app_id, scope_env = _account_scope(account, payload)
    return pool_account_store.read_leased_account_credentials(
        project_id,
        account_id,
        run_id=run_id,
        sn=payload["device_id"],
        app_id=scope_app_id,
        env=scope_env,
    ) or {}


def _secret_values(creds: dict) -> list[str]:
    return [str(creds[key]) for key in ("password", "otp") if str(creds.get(key) or "")]


def acquire_account_lease(
    project_id: str,
    account_id: str,
    run_id: str,
    payload: dict,
    timeout: int,
) -> list[str]:
    """Lease the pool account for this run. Credentials are never placed in the job environment;
    the runner fetches them once via the run secrets endpoint. Returns values to redact."""
    from mino_nexus.resources import pool_account_store
    from mino_nexus.resources.resource_claim_tx import claim_failure_code

    account = pool_account_store.get_account(project_id, account_id)
    if account is None:
        raise ValueError(f"Account not found in project: {account_id}")
    scope_app_id, scope_env = _account_scope(account, payload)

    now_utc = datetime.now(UTC)
    lease_payload = {
        "run_id": run_id,
        "sn": payload["device_id"],
        "app_id": scope_app_id,
        "env": scope_env,
        "platform": payload["platform"],
        "leased_at": now_utc.isoformat(),
        "expires_at": (now_utc + timedelta(seconds=max(60, timeout + 60))).isoformat(),
        "slot": "fabric",
    }
    claimed = pool_account_store.try_claim_account_lease(
        project_id, account_id, lease_payload, app_id=scope_app_id,
    )
    if not claimed:
        code = claim_failure_code()
        if code in {
            "resource_account_lease_held", "account_queue_ahead",
            "write_safety_isolated", "resource_isolated", "resource_busy",
        }:
            raise RunConflict(f"Account {account_id} is currently unavailable ({code})")
        raise ValueError(f"Account {account_id} cannot be leased ({code or 'unavailable'})")

    return _secret_values(_leased_credentials(project_id, account, account_id, run_id, payload))


def read_run_account(run: dict) -> dict | None:
    """Resolve the leased account for a run (only while this run still holds the lease)."""
    project_id = str(run.get("project_id") or "").strip()
    account_id = str(run.get("account_id") or "").strip()
    if not project_id or not account_id:
        return None
    from mino_nexus.resources import pool_account_store, resource_pool

    account = pool_account_store.get_account(project_id, account_id)
    if account is None:
        raise LookupError("Leased account no longer exists")
    lease = account.get("lease") if isinstance(account.get("lease"), dict) else {}
    if str(lease.get("run_id") or "").strip() != str(run["run_id"]):
        raise LookupError("Account lease is not held by this run")
    if resource_pool.lease_expired(lease):
        raise LookupError("Account lease has expired")
    creds = _leased_credentials(project_id, account, account_id, run["run_id"], run)
    username = str(account.get("username") or account.get("email") or account.get("phone") or "").strip()
    values = {"id": account_id, "username": username,
              "email": str(account.get("email") or "").strip(),
              "phone": str(account.get("phone") or "").strip(),
              "password": str(creds.get("password") or ""), "otp": str(creds.get("otp") or "")}
    return {key: value for key, value in values.items() if value}


def run_secret_values(run: dict | None) -> list[str]:
    """Recover redaction values for a run after a restart (in-memory secrets are lost)."""
    if not run or not run.get("account_id"):
        return []
    try:
        account = read_run_account(run) or {}
    except Exception:
        return []
    return [account[key] for key in ("password", "otp") if account.get(key)]


def release_account_lease(project_id: str, run_id: str) -> None:
    if not project_id or not run_id:
        return
    try:
        from mino_nexus.resources import pool_account_store

        pool_account_store.clear_leases_for_run(project_id, run_id)
    except Exception:
        logger.warning("Account lease release failed for Fabric run %s", run_id, exc_info=True)
