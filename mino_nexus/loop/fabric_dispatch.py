"""Delegate runner jobs to Fabric and settle Nexus runs from remote receipts."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import shlex
import threading
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from mino_nexus.casework import fabric_run_store as store
from mino_nexus.core.tls import ssl_context as _ssl_context
from mino_nexus.resources import artifact_store, ccg_fabric as fabric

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
_RESULT_MARKER = "MINO_RUNNER_RESULT_JSON:"
_JOB_STATES = {
    "succeeded": "passed", "success": "passed", "passed": "passed", "completed": "passed",
    "failed": "failed", "error": "failed", "timed_out": "timed_out", "timeout": "timed_out",
    "cancelled": "cancelled", "canceled": "cancelled",
}
_FRAMEWORK_STATES = {
    "completed": "completed",
    "pass": "passed", "passed": "passed", "success": "passed", "succeeded": "passed",
    "fail": "failed", "failed": "failed", "failure": "failed", "error": "error",
    "timed_out": "timed_out", "timeout": "timed_out",
    "cancelled": "cancelled", "canceled": "cancelled",
}


class RunConflict(Exception):
    pass


def validate_repo_url(value: str) -> str:
    if (not isinstance(value, str) or not value or value.startswith("-")
            or re.search(r"[\s\x00-\x1f\x7f-\x9f]", value)):
        raise ValueError("Invalid repository URL")
    parsed = urlsplit(value)
    if parsed.scheme in {"https", "http"}:
        if not parsed.hostname or parsed.username is not None or "\\" in value:
            raise ValueError("Invalid repository URL")
        _ = parsed.port  # Reject malformed ports before submitting a job.
    elif not (os.environ.get("MINO_FABRIC_ALLOW_LOCAL_REPOS") == "1"
              and not parsed.scheme and not parsed.netloc and not value.startswith("//")
              and ":" not in value and "\\" not in value):
        raise ValueError("Repository must use HTTP or HTTPS")
    allowed = os.environ.get("MINO_FABRIC_ALLOWED_REPOS")
    if allowed is not None and not any(value.startswith(p.strip()) for p in allowed.split(",") if p.strip()):
        raise ValueError("Repository is not allowed")
    return value


def _redact_text(text: str, secret_values: list[str] | tuple[str, ...] = ()) -> str:
    out = str(text or "")
    for secret in secret_values:
        if secret:
            out = out.replace(secret, "[redacted]")
    return out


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


def resolve_lark_webhook_config(user_id: str = "") -> tuple[str, str]:
    env_url = (os.environ.get("MINO_LARK_WEBHOOK_URL") or "").strip()
    env_secret = (os.environ.get("MINO_LARK_WEBHOOK_SECRET") or "").strip()
    if env_url:
        return env_url, env_secret
    try:
        from mino_nexus.assistant.connectors import plugins_store

        creds = plugins_store.resolve_lark_credentials(user_id=user_id)
        if not creds and user_id:
            creds = plugins_store.resolve_lark_credentials()
        webhook = str((creds or {}).get("webhook_url") or "").strip()
        if webhook:
            secret = str(
                (creds or {}).get("webhook_secret")
                or (creds or {}).get("secret")
                or env_secret
            ).strip()
            return webhook, secret
        cfg = plugins_store._merged_plugin_config("feishu", "")
        notify = cfg.get("notify") if isinstance(cfg.get("notify"), dict) else {}
        notify_secret = str(notify.get("webhook_secret") or notify.get("secret") or "").strip()
        bot_id = str(notify.get("bot_id") or "").strip()
        if bot_id:
            bot_creds = plugins_store.resolve_lark_credentials(bot_id=bot_id)
            webhook = str((bot_creds or {}).get("webhook_url") or "").strip()
            if webhook:
                secret = str(
                    (bot_creds or {}).get("webhook_secret")
                    or (bot_creds or {}).get("secret")
                    or notify_secret
                    or env_secret
                ).strip()
                return webhook, secret
        webhook = str(notify.get("webhook_url") or "").strip()
        if webhook:
            return webhook, notify_secret or env_secret
    except Exception:
        logger.debug("Could not resolve Feishu webhook config", exc_info=True)
    return "", ""


def resolve_lark_webhook_url(user_id: str = "") -> str:
    webhook_url, _ = resolve_lark_webhook_config(user_id)
    return webhook_url


def is_lark_configured(user_id: str = "") -> bool:
    return bool(resolve_lark_webhook_url(user_id))


def project_defaults(project_id: str, app_id: str = "", user_id: str = "") -> dict:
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
        "lark_configured": is_lark_configured(user_id),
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


def _normalize(payload: dict) -> dict:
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
    optional = ("app_id", "env_name", "base_url", "bundle_id", "app_path", "desktop_driver", "account_id", "parent_run_id")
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
    return normalized


def _runner_argv(run_id: str, payload: dict) -> list[str]:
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


def _settings() -> tuple[int, float]:
    ttl = int(os.environ.get("CCG_FABRIC_LEASE_TTL", "90"))
    poll = float(os.environ.get("CCG_FABRIC_POLL_INTERVAL", "2"))
    if ttl <= 0 or not math.isfinite(poll) or poll <= 0:
        raise ValueError("Fabric lease TTL and poll interval must be positive")
    return ttl, poll


def _remote_id(response, key: str) -> str:
    if isinstance(response, dict):
        nested = response.get(key.removesuffix("_id"))
        if isinstance(nested, dict):
            response = nested
        value = response.get(key) or response.get("id")
        if isinstance(value, str) and value.strip():
            return value
    raise fabric.FabricError(502, "fabric_invalid_response", f"Fabric response is missing {key}")


def _release(lease_id: str | None):
    if not lease_id:
        return
    try:
        fabric.release_lease(lease_id)
    except fabric.FabricError as exc:
        if exc.status_code not in {404, 410}:
            logger.warning("Fabric lease release failed for %s (HTTP %s)", lease_id, exc.status_code)
    except Exception:
        logger.warning("Fabric lease release failed for %s", lease_id)


def _job(response) -> dict:
    job = response.get("job", response) if isinstance(response, dict) else None
    return job if isinstance(job, dict) else {}


def _job_state(job: dict) -> str | None:
    return _JOB_STATES.get(_state(job.get("status") or job.get("state")))


def _request_stop(job_id: str) -> bool:
    job = _job(fabric.cancel_job(job_id))
    if job.get("status") or job.get("state"):
        return bool(_job_state(job))
    # A 204 acknowledges the request without confirming that the job stopped.
    try:
        return bool(_job_state(_job(fabric.get_job(job_id))))
    except fabric.FabricError:
        logger.warning("Fabric cancellation pending for %s", job_id)
        return False


def _cancel_remote(job_id: str) -> bool:
    try:
        return _request_stop(job_id)
    except Exception:
        logger.warning("Fabric job cleanup could not cancel %s", job_id)
        return False


def _check_replay(run: dict, request_digest: str) -> dict:
    if run["request_digest"] != request_digest:
        raise RunConflict("client_request_id already belongs to a different request")
    return run


_STATUS_BADGES = {
    "passed": ("通过", "green"),
    "failed": ("失败", "red"),
    "timed_out": ("超时", "orange"),
    "cancelled": ("已取消", "grey"),
}
_LARK_TIMEOUT_S = 8


def _acquire_account_lease(
    project_id: str,
    account_id: str,
    run_id: str,
    payload: dict,
    timeout: int,
) -> tuple[dict[str, str], list[str]]:
    from mino_nexus.resources import pool_account_store
    from mino_nexus.resources.resource_claim_tx import claim_failure_code

    account = pool_account_store.get_account(project_id, account_id)
    if account is None:
        raise ValueError(f"Account not found in project: {account_id}")
    app_ids = [str(x).strip() for x in (account.get("app_ids") or []) if str(x).strip()]
    scope_app_id = str(payload.get("app_id") or "").strip() or (app_ids[0] if app_ids else "")
    scope_env = str(payload.get("env_name") or "").strip() or str(account.get("env") or "test").strip() or "test"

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

    creds = pool_account_store.read_leased_account_credentials(
        project_id,
        account_id,
        run_id=run_id,
        sn=payload["device_id"],
        app_id=scope_app_id,
        env=scope_env,
    ) or {}
    env_vars: dict[str, str] = {"MINO_ACCOUNT_ID": account_id}
    username = str(account.get("username") or account.get("email") or account.get("phone") or "").strip()
    if username:
        env_vars["MINO_ACCOUNT_USERNAME"] = username
    if str(account.get("email") or "").strip():
        env_vars["MINO_ACCOUNT_EMAIL"] = str(account["email"]).strip()
    if str(account.get("phone") or "").strip():
        env_vars["MINO_ACCOUNT_PHONE"] = str(account["phone"]).strip()
    secret_values: list[str] = []
    if str(creds.get("password") or ""):
        env_vars["MINO_ACCOUNT_PASSWORD"] = str(creds["password"])
        secret_values.append(str(creds["password"]))
    if str(creds.get("otp") or ""):
        env_vars["MINO_ACCOUNT_OTP"] = str(creds["otp"])
        secret_values.append(str(creds["otp"]))
    return env_vars, secret_values


def _release_account_lease(project_id: str, run_id: str) -> None:
    if not project_id or not run_id:
        return
    try:
        from mino_nexus.resources import pool_account_store

        pool_account_store.clear_leases_for_run(project_id, run_id)
    except Exception:
        logger.warning("Account lease release failed for Fabric run %s", run_id, exc_info=True)


def _short_repo(repo_url: str) -> str:
    text = str(repo_url or "").strip()
    parsed = urlsplit(text)
    path = parsed.path.strip("/") if parsed.scheme else text.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return path or text


def _duration_text(run: dict) -> str:
    try:
        start = datetime.fromisoformat(str(run.get("created_at") or ""))
        end = datetime.fromisoformat(str(run.get("finished_at") or store.now()))
        secs = max(0, int((end - start).total_seconds()))
    except (ValueError, TypeError):
        return "-"
    mins, rem = divmod(secs, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h {mins}m {rem}s"
    if mins:
        return f"{mins}m {rem}s"
    return f"{rem}s"


def _summary_counts(run: dict) -> tuple[int, int, int]:
    summary = run.get("summary") if isinstance(run.get("summary"), dict) else {}
    cases = run.get("cases") if isinstance(run.get("cases"), list) else []
    passed = summary.get("passed") if isinstance(summary.get("passed"), int) else 0
    failed = summary.get("failed") if isinstance(summary.get("failed"), int) else 0
    errors = summary.get("error") if isinstance(summary.get("error"), int) else 0
    skipped = summary.get("skipped") if isinstance(summary.get("skipped"), int) else 0
    total = summary.get("total") if isinstance(summary.get("total"), int) else 0
    failed_total = failed + errors
    if total <= 0:
        total = max(len(cases), passed + failed_total + skipped)
    if not summary and run.get("status") == "failed" and failed_total == 0:
        failed_total = total
    return passed, failed_total, total


def _workbench_run_url(run_id: str) -> str:
    from mino_nexus.core.public_endpoints import workbench_base

    base = workbench_base() or (os.environ.get("MINO_WORKBENCH_PUBLIC_URL") or "").strip().rstrip("/")
    if not base:
        return ""
    return f"{base}/testing/fabric/runs/{run_id}"


def _build_lark_card(run: dict) -> dict:
    status = str(run.get("status") or "failed").strip().lower()
    badge, color = _STATUS_BADGES.get(status, (status or "未知", "grey"))
    short_sha = str(run.get("revision") or "")[:8]
    repo_label = _short_repo(str(run.get("repo_url") or ""))
    project_label = str(run.get("project_id") or "").strip()
    if project_label:
        try:
            from mino_nexus.resources import project_store

            proj = project_store.find_project(project_label)
            if proj and proj.get("name"):
                project_label = str(proj["name"])
        except Exception:
            pass
    repo_ref = f"{repo_label}@{short_sha}" if short_sha else repo_label
    target_line = f"{project_label} · `{repo_ref}`" if project_label else f"`{repo_ref}`"
    passed, failed, total = _summary_counts(run)
    duration = _duration_text(run)
    run_url = _workbench_run_url(str(run.get("run_id") or ""))

    lines = [
        f"**状态**：{badge}",
        f"**项目 / 仓库**：{target_line}",
        f"**平台 / 设备**：{run.get('platform') or '-'} / {run.get('device_id') or '-'}",
        f"**用例结果**：通过 {passed} / 失败 {failed} / 总计 {total}",
        f"**耗时**：{duration}",
    ]
    if run.get("error_message"):
        lines.append(f"**摘要**：{str(run['error_message'])[:200]}")
    if run_url:
        lines.append(f"[查看运行详情]({run_url})")

    elements: list[dict] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
    ]
    if run_url:
        elements.append({
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "查看运行详情"},
                    "type": "primary",
                    "url": run_url,
                },
            ],
        })
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": color,
                "title": {"tag": "plain_text", "content": f"Fabric 测试{badge} · {repo_ref}"},
            },
            "elements": elements,
        },
    }


def _send_lark_notification(run: dict, webhook_url: str, secret: str = "") -> None:
    try:
        parsed = urlsplit(webhook_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            logger.warning("Skipping Lark notification with invalid webhook URL for run %s", run.get("run_id"))
            return
        payload_doc = _build_lark_card(run)
        if secret:
            ts = str(int(time.time()))
            string_to_sign = f"{ts}\n{secret}".encode("utf-8")
            sign = base64.b64encode(hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()).decode("ascii")
            payload_doc = {"timestamp": ts, "sign": sign, **payload_doc}
        body = json.dumps(payload_doc, ensure_ascii=False).encode("utf-8")
        req = Request(
            webhook_url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        kwargs = {"timeout": _LARK_TIMEOUT_S}
        if parsed.scheme == "https":
            kwargs["context"] = _ssl_context()
        with urlopen(req, **kwargs) as resp:
            resp.read(1024)
    except Exception as exc:
        err = _redact_text(f"{type(exc).__name__}: {exc}", (secret, webhook_url))
        logger.warning("Lark notification failed for Fabric run %s (%s)", run.get("run_id"), err)


def _on_run_settled(run: dict | None, *, release_account: bool) -> None:
    """Completion hooks invoked strictly once per run on terminal transition."""
    if not run:
        return
    run_id = str(run.get("run_id") or "")
    project_id = str(run.get("project_id") or "").strip()

    if run.get("account_id") and project_id:
        if release_account:
            _release_account_lease(project_id, run_id)
        else:
            logger.warning(
                "Holding account lease isolation for Fabric run %s (account=%s, status=%s)",
                run_id, run.get("account_id"), run.get("status"),
            )

    if project_id:
        try:
            store.record_case_results(project_id, run)
        except Exception:
            logger.warning("Case coverage writeback failed for Fabric run %s", run_id, exc_info=True)

    if run.get("notify_lark", True):
        try:
            webhook_url, webhook_secret = resolve_lark_webhook_config(str(run.get("owner_user_id") or ""))
            if webhook_url:
                threading.Thread(
                    target=_send_lark_notification,
                    args=(dict(run), webhook_url, webhook_secret),
                    name=f"fabric-notify-{run_id}",
                    daemon=True,
                ).start()
        except Exception:
            logger.warning("Could not schedule Lark notification for Fabric run %s", run_id, exc_info=True)


def start_run(owner_user_id: str, payload: dict, public_base_url: str) -> dict:
    payload = _normalize(payload)
    request_digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    previous = store.get_run_by_client_request_id(owner_user_id, payload["client_request_id"])
    if previous:
        return _check_replay(previous, request_digest)
    if not fabric.is_configured():
        raise fabric.FabricError(503, "fabric_disabled", "CCG Fabric is not configured")
    ttl, poll = _settings()
    timeout = payload["timeout_seconds"]
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("timeout_seconds must be a positive integer")
    if not public_base_url:
        raise ValueError("Nexus public URL is required")

    run_id = uuid4().hex
    argv = _runner_argv(run_id, payload)
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()

    account_env: dict[str, str] = {}
    account_secrets: list[str] = []
    account_leased = False
    if payload.get("account_id"):
        account_env, account_secrets = _acquire_account_lease(
            payload["project_id"], payload["account_id"], run_id, payload, timeout,
        )
        account_leased = True

    try:
        run, created = store.create_run(run_id, owner_user_id, request_digest, token_hash, payload)
    except Exception:
        if account_leased:
            _release_account_lease(payload["project_id"], run_id)
        raise
    if not created:
        if account_leased:
            _release_account_lease(payload["project_id"], run_id)
        return _check_replay(run, request_digest)

    secret_values = [token, *account_secrets]
    lease_id = job_id = None
    handed_off = False
    failure = None
    try:
        # Nexus run IDs scope Fabric idempotency to this owner and request.
        lease = fabric.acquire_lease(payload["device_id"], owner_user_id, ttl, run_id)
        lease_id = _remote_id(lease, "lease_id")
        sn = (lease["lease"] if isinstance(lease.get("lease"), dict) else lease).get("sn")
        device_sn = sn.strip() if isinstance(sn, str) and sn.strip() else payload["device_id"]
        argv.extend(["--device-sn", device_sn])
        lease_acquired = time.monotonic()
        if store.update_run(run_id, expected_status="starting", fabric_lease_id=lease_id) is None:
            return store.get_run(run_id)
        env = {
            "MINO_UPLOAD_URL": f"{public_base_url.rstrip('/')}{RUN_PATH}/{run_id}/artifacts",
            "MINO_UPLOAD_TOKEN": token,
            **account_env,
        }
        job_id = _remote_id(fabric.start_job(lease_id, run_id, argv, env, timeout), "job_id")
        run = store.update_run(run_id, expected_status="starting", status="running", fabric_job_id=job_id)
        if run is None:
            # Cancellation raced with submission. Keep the lease until the job stops.
            run = store.update_run(run_id, expected_status="cancelling", fabric_job_id=job_id)
            if run is None:
                return store.get_run(run_id)
        _start_monitor(run, secret_values, ttl, poll, timeout, lease_acquired)
        handed_off = True
        return run
    except fabric.FabricError as exc:
        failure = _redact_text(exc.message, secret_values)
        raise fabric.FabricError(exc.status_code, _redact_text(exc.code, secret_values), failure) from None
    except Exception:
        failure = "Failed to initialize Fabric job monitoring"
        raise
    finally:
        if not handed_off:
            remote_stopped = not job_id or _cancel_remote(job_id)
            if lease_id and remote_stopped:
                if not _finish_cancel(run_id, lease_id, remote_confirmed=True):
                    _release(lease_id)
            if failure is not None:
                _fail_start(run_id, failure, release_account=remote_stopped)
            elif account_leased and remote_stopped:
                _release_account_lease(payload["project_id"], run_id)


def _fail_start(run_id: str, message: str, *, release_account: bool = True):
    changes = dict(status="failed", error_message=message, finished_at=store.now())
    updated = store.update_run(run_id, expected_status="starting", **changes)
    if updated is None:
        updated = store.update_run(run_id, expected_status="running", **changes)
    if updated is not None:
        _on_run_settled(updated, release_account=release_account)


def _state(value) -> str:
    return value.strip().lower().replace("-", "_") if isinstance(value, str) else ""


def _decode_receipt(raw: str | bytes, secret_values: str | list[str] | tuple[str, ...]) -> dict | None:
    secrets_list = [secret_values] if isinstance(secret_values, str) else list(secret_values or ())
    try:
        receipt = json.loads(raw)
        if not isinstance(receipt, dict):
            return None
        if _state(receipt.get("framework_status") or receipt.get("status")) in _FRAMEWORK_STATES:
            encoded = json.dumps(receipt, allow_nan=False)
            redacted = _redact_text(encoded, secrets_list)
            return json.loads(redacted) if redacted != encoded else receipt
    except (ValueError, RecursionError):
        pass
    return None


def _receipt(run_id: str, job: dict, secret_values: str | list[str] | tuple[str, ...]) -> dict | None:
    for key in ("stdout_tail", "stdout"):
        output = job.get(key)
        if not isinstance(output, str):
            continue
        for line in reversed(output.splitlines()):
            if line.startswith(_RESULT_MARKER):
                receipt = _decode_receipt(line[len(_RESULT_MARKER):], secret_values)
                if receipt:
                    return receipt
                break
    for item in reversed(artifact_store.list_artifacts(run_id)):
        if (item["case_id"], item["name"], item["status"]) != ("_run", "_runner_result.json", "ready"):
            continue
        try:
            raw = artifact_store.read_artifact_bytes(run_id, item["artifact_id"])
            return _decode_receipt(raw, secret_values)
        except (OSError, RuntimeError, ValueError):
            logger.warning("Cannot read runner receipt for %s", run_id)
            break
    return None


def _terminal_update(run_id: str, job: dict, job_state: str, secret_values: str | list[str] | tuple[str, ...]) -> dict:
    receipt = _receipt(run_id, job, secret_values)
    framework = None
    if receipt is not None:
        framework = _FRAMEWORK_STATES.get(_state(receipt.get("framework_status") or receipt.get("status")))
        reported = _FRAMEWORK_STATES.get(_state(receipt.get("status")))
        if framework == "passed" and reported not in {None, "passed"}:
            framework = reported
        if framework == "passed" and any(receipt.get(key) is False for key in ("passed", "ok", "success")):
            framework = "failed"
    exit_code = job.get("exit_code")
    if job_state == "passed" and exit_code is not None and exit_code != 0:
        job_state = "failed"
    error = None
    if framework == "completed" and receipt is not None and job_state in {"passed", "failed"}:
        summary = receipt.get("summary") if isinstance(receipt.get("summary"), dict) else {}
        total = summary.get("total")
        passed = summary.get("passed")
        failed = summary.get("failed", 0)
        errors = summary.get("error", 0)
        skipped = summary.get("skipped", 0)
        all_passed = (
            isinstance(total, int) and total > 0
            and passed == total and failed == 0 and errors == 0 and skipped == 0
            and exit_code in (None, 0) and job_state == "passed"
        )
        if all_passed:
            job_state, error = "passed", None
        elif isinstance(total, int) and total == 0:
            job_state, error = "failed", "No test cases executed"
        elif isinstance(failed, int) and failed > 0 and errors == 0:
            job_state, error = "failed", None
        else:
            job_state = "failed"
            error = "Runner completed with non-passing or errored cases"
    elif job_state != "passed":
        error = f"Fabric job {job_state}"
    elif framework is None:
        job_state, error = "failed", "Missing or invalid runner result receipt"
    elif framework != "passed":
        job_state = framework if framework in TERMINAL else "failed"
        error = f"Runner framework reported {framework}"
    return dict(status=job_state, framework_status=framework, error_message=error,
                summary=receipt.get("summary") if receipt is not None else None,
                result=receipt.get("result", receipt) if receipt is not None else None,
                finished_at=store.now())


def _finish_cancel(run_id: str, lease_id: str | None, *, remote_confirmed: bool = True) -> dict | None:
    updated = store.update_run(run_id, expected_status="cancelling", status="cancelled", finished_at=store.now())
    if updated:
        _release(lease_id)
        _on_run_settled(updated, release_account=remote_confirmed)
    return updated


_monitors: set[str] = set()
_monitor_lock = threading.Lock()


def _start_monitor(run: dict, secret_values: str | list[str] | tuple[str, ...], ttl: int,
                   poll: float, timeout: float, lease_acquired: float):
    run_id = run["run_id"]

    def watch():
        try:
            if run["status"] == "cancelling" and _cancel_remote(run["fabric_job_id"]):
                _finish_cancel(run_id, run["fabric_lease_id"], remote_confirmed=True)
                return
            _monitor(run_id, run["fabric_lease_id"], run["fabric_job_id"], secret_values, ttl, poll, timeout, lease_acquired)
        finally:
            with _monitor_lock:
                _monitors.discard(run_id)

    with _monitor_lock:
        if run_id in _monitors:
            return
        _monitors.add(run_id)
        try:
            threading.Thread(target=watch, name=f"fabric-{run_id}", daemon=True).start()
        except Exception:
            _monitors.discard(run_id)
            raise


def _monitor(run_id: str, lease_id: str, job_id: str, secret_values: str | list[str] | tuple[str, ...], ttl: int,
             poll: float, timeout: float, lease_acquired: float):
    expiry = lease_acquired + ttl
    renew_at = lease_acquired + ttl / 2
    deadline = time.monotonic() + timeout + poll
    interval = min(poll, ttl / 4)
    try:
        while True:
            run = store.get_run(run_id)
            if not run or run["status"] not in ("running", "cancelling"):
                return
            cancelling = run["status"] == "cancelling"
            try:
                job = _job(fabric.get_job(job_id))
                state = _job_state(job)
                if state:
                    if cancelling:
                        _finish_cancel(run_id, lease_id, remote_confirmed=True)
                    else:
                        updated = store.update_run(
                            run_id,
                            expected_status="running",
                            **_terminal_update(run_id, job, state, secret_values),
                        )
                        if updated:
                            _release(lease_id)
                            clean = (
                                updated["status"] == "passed"
                                or (
                                    updated["status"] == "failed"
                                    and updated.get("framework_status") in {"completed", "failed"}
                                    and not updated.get("error_message")
                                )
                            )
                            _on_run_settled(updated, release_account=clean)
                        else:
                            _finish_cancel(run_id, lease_id, remote_confirmed=True)
                    return
            except fabric.FabricError as exc:
                logger.warning("Fabric job poll failed for %s (HTTP %s)", run_id, exc.status_code)
            now = time.monotonic()
            if cancelling:
                # Stop renewing. A pending cancel must never free a live lease.
                if now >= expiry:
                    _finish_cancel(run_id, lease_id, remote_confirmed=False)
                    return
            elif now >= expiry or now >= deadline:
                status = "timed_out" if now >= deadline else "failed"
                message = "Fabric job deadline expired" if status == "timed_out" else "Fabric lease renewal expired"
                updated = store.update_run(
                    run_id, expected_status="running", status=status,
                    error_message=message, finished_at=store.now(),
                )
                if updated:
                    if _cancel_remote(job_id) or now >= expiry:
                        _release(lease_id)
                    _on_run_settled(updated, release_account=False)
                    return
            elif lease_id and now >= renew_at:
                try:
                    fabric.renew_lease(lease_id, ttl)
                    now = time.monotonic()
                    expiry, renew_at = now + ttl, now + ttl / 2
                except fabric.FabricError as exc:
                    logger.warning("Fabric lease renewal failed for %s (HTTP %s)", run_id, exc.status_code)
            time.sleep(interval)
    except Exception:
        logger.exception("Fabric monitor failed for run %s", run_id)
        updated = store.update_run(
            run_id, expected_status="running", status="failed",
            error_message="Fabric job monitoring failed", finished_at=store.now(),
        )
        if updated:
            if _cancel_remote(job_id):
                _release(lease_id)
            _on_run_settled(updated, release_account=False)


def _resume(run: dict):
    ttl, poll = _settings()
    elapsed = (datetime.now(UTC) - datetime.fromisoformat(run["created_at"])).total_seconds()
    remaining = max(0, run["timeout_seconds"] - max(0, elapsed))
    # Only the upload token hash survives a restart.
    _start_monitor(run, (), ttl, poll, remaining, time.monotonic())


def recover_in_flight_runs() -> int:
    recovered = 0
    for run in store.list_in_flight_runs():
        run_id, status = run["run_id"], run["status"]
        try:
            if status != "starting" and run["fabric_job_id"] and fabric.is_configured():
                _resume(run)
            elif status == "cancelling":
                _finish_cancel(run_id, run["fabric_lease_id"], remote_confirmed=not run["fabric_job_id"])
            else:
                dispatched = bool(status == "running" and run["fabric_job_id"])
                message = ("Server restarted without Fabric configured" if dispatched
                           else "Server restarted before job dispatch")
                updated = store.update_run(
                    run_id, expected_status=status, status="failed",
                    error_message=message, finished_at=store.now(),
                )
                if updated:
                    if not dispatched:
                        _release(run["fabric_lease_id"])
                    _on_run_settled(updated, release_account=not dispatched)
            recovered += 1
        except Exception:
            logger.exception("Could not recover Fabric run %s", run_id)
    return recovered


def owned_run(owner_user_id: str, run_id: str) -> dict:
    run = store.get_run(run_id)
    if run is None or run["owner_user_id"] != owner_user_id:
        raise LookupError("Fabric run not found")
    return run


def cancel_run(owner_user_id: str, run_id: str) -> dict:
    while True:
        run = owned_run(owner_user_id, run_id)
        status = run["status"]
        if status in TERMINAL:
            return run
        if status == "cancelling":
            break
        run = store.update_run(run_id, expected_status=status, status="cancelling")
        if run:
            # Inspect the lease atomically with the transition. The submitter may
            # have acquired it since owned_run() returned.
            if status == "starting" and not run["fabric_lease_id"]:
                return _finish_cancel(run_id, None, remote_confirmed=True) or store.get_run(run_id)
            break
    job_id = run["fabric_job_id"]
    if not job_id:
        # The submitting thread will attach the job or clean up a failed dispatch.
        return store.get_run(run_id)
    try:
        if _request_stop(job_id):
            _finish_cancel(run_id, run["fabric_lease_id"], remote_confirmed=True)
    finally:
        current = store.get_run(run_id)
        if current["status"] == "cancelling":
            _resume(current)
    return current
