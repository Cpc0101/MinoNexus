from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import json
import logging
import re
import time
from typing import Any

from sqlalchemy import text

from mino_nexus.casework import fabric_run_store as store
from mino_nexus.core.database import session_scope
from mino_nexus.loop.fabric_params import TERMINAL, RunConflict
from mino_nexus.models.pool_account import PoolAccount, PoolAccountFacet
from mino_nexus.resources import (
    gmail_otp,
    otp_resolve,
    pool_account_store,
    project_account_pool,
    project_env,
    project_store,
    resource_allocation_log,
    resource_claim_tx,
    resource_pool,
    web_auth_snapshots,
)
from mino_nexus.resources.accounts import app_scope, env_scope, lease as account_lease, pool_templates

logger = logging.getLogger(__name__)

_UNHEALTHY_STATES = frozenset({"dirty", "quarantine", "bad"})
_EXPLICIT_ROLE_FACETS = ("role", "account_role")
_ROLE_FACET_KEYS = ("role", "account_role", "tier", "tags")
_IDENTITY_PREFERENCE = ("email", "phone", "username")


def _require_active_run(run_id: str, token: str) -> dict[str, Any]:
    tok = str(token or "").strip()
    if not tok:
        raise PermissionError("Invalid Fabric upload token")
    if not store.verify_upload_token(run_id, tok):
        if store.verify_callback_token(run_id, tok):
            run = store.get_run(run_id)
            status = str((run or {}).get("status") or "")
            if status in TERMINAL:
                raise RunConflict(f"Fabric run {run_id} is already terminal ({status})")
            raise RunConflict(f"Fabric run {run_id} is not active ({status or 'unknown'})")
        raise PermissionError("Invalid Fabric upload token")
    run = store.get_run(run_id)
    if run is None:
        raise LookupError("Fabric run not found")
    status = str(run.get("status") or "")
    if status in TERMINAL:
        raise RunConflict(f"Fabric run {run_id} is already terminal ({status})")
    return run


def _require_project_id(run: dict[str, Any]) -> str:
    project_id = str(run.get("project_id") or "").strip()
    if not project_id:
        raise ValueError("Fabric run has no project_id")
    return project_id


def _load_env_doc(project_id: str) -> dict[str, Any]:
    try:
        return project_store.project_env(project_id)
    except KeyError as exc:
        raise LookupError(f"Project not found: {project_id}") from exc


def _normalize_lease_slot(raw: Any) -> str:
    value = str(raw or "").strip()
    return value or "default"


def _slot_matches(lease_slot: str, requested_slot: str) -> bool:
    if lease_slot == requested_slot:
        return True
    return requested_slot == "default" and lease_slot == "fabric"


def _account_id_of(row: dict[str, Any]) -> str:
    return str(row.get("id") or row.get("account_id") or "").strip()


def _resolve_scope_app_id(
    project_id: str,
    run: dict[str, Any],
    *,
    requested_app_id: str | None = None,
    account: dict[str, Any] | None = None,
) -> str:
    explicit = str(requested_app_id or "").strip()
    if explicit:
        app_scope.validate_project_apps(project_id, [explicit])
        return explicit
    run_app = str(run.get("app_id") or "").strip()
    if run_app:
        return run_app
    apps = project_store.list_apps(project_id)
    first_app = str(apps[0].get("id") or "").strip() if apps else ""
    if account is not None:
        acc_apps = [str(x).strip() for x in (account.get("app_ids") or []) if str(x).strip()]
        if first_app and first_app in acc_apps:
            return first_app
        if acc_apps:
            return acc_apps[0]
    if first_app:
        return first_app
    raise ValueError("app_id is required to lease a pool account")


def _resolve_leased_app_id(
    project_id: str,
    run: dict[str, Any],
    account: dict[str, Any],
    lease: dict[str, Any],
) -> str:
    for candidate in (lease.get("app_id"), run.get("app_id")):
        val = str(candidate or "").strip()
        if val:
            return val
    acc_apps = [str(x).strip() for x in (account.get("app_ids") or []) if str(x).strip()]
    if acc_apps:
        return acc_apps[0]
    apps = project_store.list_apps(project_id)
    if apps:
        return str(apps[0].get("id") or "").strip()
    raise ValueError("app_id could not be resolved for leased account")


def _resolve_leased_account_for_run(
    project_id: str,
    run_id: str,
    *,
    account_id: str | None = None,
    slot: str = "default",
    require_unexpired: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    req_slot = account_lease.validate_account_slot(slot)
    explicit_id = str(account_id or "").strip()
    if explicit_id:
        account = pool_account_store.get_account(project_id, explicit_id)
        if account is None:
            raise LookupError(f"Account not found: {explicit_id}")
        lease = account.get("lease") if isinstance(account.get("lease"), dict) else {}
        if str(lease.get("run_id") or "").strip() != run_id:
            raise RunConflict(f"Account {explicit_id} is not leased by run {run_id}")
        if require_unexpired and resource_pool.lease_expired(lease):
            raise RunConflict(f"Lease for account {explicit_id} has expired")
        lease_slot = _normalize_lease_slot(lease.get("slot"))
        resolved_slot = req_slot if _slot_matches(lease_slot, req_slot) else lease_slot
        return account, lease, resolved_slot

    rows = pool_account_store.list_accounts(project_id)
    for row in rows:
        lease = row.get("lease") if isinstance(row.get("lease"), dict) else {}
        if str(lease.get("run_id") or "").strip() != run_id:
            continue
        lease_slot = _normalize_lease_slot(lease.get("slot"))
        if not _slot_matches(lease_slot, req_slot):
            continue
        if require_unexpired and resource_pool.lease_expired(lease):
            raise RunConflict(f"Lease for slot '{req_slot}' has expired")
        return row, lease, req_slot
    raise LookupError(f"No leased account found for run {run_id} on slot '{req_slot}'")


def _normalize_facet_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value if value is not None else "").strip().lower()


def _text_contains_role(haystack: str, needle: str) -> bool:
    if not haystack or not needle:
        return False
    if needle.isascii():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", haystack))
    return needle in haystack


def _account_matches_template(
    row: dict[str, Any],
    facets: dict[str, str],
    template_id: str,
    env_doc: dict[str, Any],
    field_defs: dict[str, dict[str, Any]],
) -> bool:
    tid = str(template_id or "").strip()
    if not tid:
        return True
    tid_low = tid.lower()
    if str(row.get("profile_id") or "").strip().lower() == tid_low:
        return True
    if str(facets.get("template_id") or "").strip().lower() == tid_low:
        return True
    tpl = pool_templates.get_template(tid, env_doc)
    if not tpl:
        return False
    defaults = pool_templates.facets_defaults_from_template(tpl)
    concrete = {
        k: v for k, v in defaults.items()
        if str(v or "").strip().lower() not in {"", "unknown"}
    }
    if concrete:
        req = {
            "all": [{"facet": k, "op": "eq", "value": v} for k, v in concrete.items()],
            "prefer": [],
        }
        matched, _, _ = resource_pool.match_requirements(facets, req, field_defs=field_defs)
        return matched
    ext_keys = [
        str(ext.get("key") or "").strip()
        for ext in pool_templates.template_facet_extensions(tpl)
        if str(ext.get("key") or "").strip()
    ]
    if ext_keys:
        return any(
            str(facets.get(k) or "").strip().lower() not in {"", "unknown", "none", "empty"}
            for k in ext_keys
        )
    return True


def _role_match_score(
    row: dict[str, Any],
    facets: dict[str, str],
    role: str,
    env_doc: dict[str, Any],
    templates: list[dict[str, Any]],
    field_defs: dict[str, dict[str, Any]],
) -> int | None:
    want = str(role or "").strip().lower()
    if not want:
        return 0

    for key in _ROLE_FACET_KEYS:
        val = str(facets.get(key) or "").strip().lower()
        if not val or val == "unknown":
            continue
        if key == "tags":
            tokens = {t.strip() for t in re.split(r"[,;/\s]+", val) if t.strip()}
            if val == want or want in tokens:
                return 100
        elif val == want:
            return 100

    has_explicit_role = any(
        str(facets.get(k) or "").strip().lower() not in {"", "unknown"}
        for k in _EXPLICIT_ROLE_FACETS
    )
    if has_explicit_role:
        return None

    profile_id = str(row.get("profile_id") or "").strip()
    if profile_id:
        if profile_id.lower() == want or resource_pool.profile_label(profile_id).strip().lower() == want:
            return 70

    for tpl in templates:
        tid = str(tpl.get("id") or "").strip()
        label = str(tpl.get("label") or "").strip().lower()
        if not tid:
            continue
        if tid.lower() == want or (label and (label == want or _text_contains_role(label, want))):
            if _account_matches_template(row, facets, tid, env_doc, field_defs):
                return 70

    for field in ("display_name", "note"):
        hay = str(row.get(field) or "").strip().lower()
        if _text_contains_role(hay, want):
            return 40

    return None


def _format_leased_account_response(
    project_id: str,
    run: dict[str, Any],
    account: dict[str, Any],
    lease: dict[str, Any],
    *,
    slot: str,
    reused: bool,
) -> dict[str, Any]:
    run_id = str(run["run_id"])
    aid = _account_id_of(account)
    scope_app_id = _resolve_leased_app_id(project_id, run, account, lease)
    scope_env = (
        str(lease.get("env") or "").strip()
        or str(run.get("env_name") or "").strip()
        or str(account.get("env") or "test").strip()
        or "test"
    )
    lease_sn = str(lease.get("sn") or run.get("device_id") or "").strip()
    creds = pool_account_store.read_leased_account_credentials(
        project_id,
        aid,
        run_id=run_id,
        sn=lease_sn,
        app_id=scope_app_id,
        env=scope_env,
    ) or {}
    return {
        "account_id": aid,
        "slot": slot,
        "project_id": project_id,
        "app_id": scope_app_id,
        "env": scope_env,
        "username": str(account.get("username") or "").strip(),
        "email": str(account.get("email") or "").strip(),
        "phone": str(account.get("phone") or "").strip(),
        "password": str(creds.get("password") or ""),
        "otp": str(creds.get("otp") or ""),
        "facets": dict(account.get("facets") or {}),
        "lease": {
            "run_id": run_id,
            "slot": slot,
            "expires_at": str(lease.get("expires_at") or ""),
        },
        "reused": bool(reused),
    }


def _log_allocation_best_effort(**kwargs: Any) -> None:
    try:
        resource_allocation_log.append_allocation_log(**kwargs)
    except Exception:
        logger.debug("Runtime allocation log write failed", exc_info=True)


def lease_runtime_account(
    run_id: str,
    token: str,
    *,
    account_id: str | None = None,
    role: str | None = None,
    template_id: str | None = None,
    env: str | None = None,
    app_id: str | None = None,
    facets: dict[str, Any] | None = None,
    lifecycle: str | None = None,
    slot: str = "default",
    ttl_seconds: int = 900,
) -> dict[str, Any]:
    run = _require_active_run(run_id, token)
    project_id = _require_project_id(run)
    env_doc = _load_env_doc(project_id)
    req_slot = account_lease.validate_account_slot(slot)
    explicit_id = str(account_id or "").strip()
    role_q = str(role or "").strip()
    template_q = str(template_id or "").strip()

    lifecycle_q = str(lifecycle or "").strip().lower()
    if lifecycle_q and lifecycle_q not in resource_pool.LIFECYCLE:
        raise ValueError(
            f"Unsupported lifecycle: {lifecycle_q}. Allowed: {', '.join(sorted(resource_pool.LIFECYCLE))}"
        )

    facet_filters: dict[str, str] = {}
    if facets is not None:
        if not isinstance(facets, dict):
            raise ValueError("facets must be an object")
        for key, raw_val in facets.items():
            k = str(key or "").strip()
            if not k:
                raise ValueError("facet key must be non-empty")
            facet_filters[k] = _normalize_facet_value(raw_val)

    all_accounts = project_env.list_test_accounts(env_doc, project_id=project_id)

    held_on_slot: dict[str, Any] | None = None
    other_slot_ids: set[str] = set()
    for row in all_accounts:
        lease = row.get("lease") if isinstance(row.get("lease"), dict) else {}
        if str(lease.get("run_id") or "").strip() != run_id:
            continue
        aid = _account_id_of(row)
        lease_slot = _normalize_lease_slot(lease.get("slot"))
        if _slot_matches(lease_slot, req_slot):
            if not resource_pool.lease_expired(lease):
                held_on_slot = row
        elif aid:
            other_slot_ids.add(aid)

    if held_on_slot is not None:
        held_id = _account_id_of(held_on_slot)
        if explicit_id and explicit_id != held_id:
            raise RunConflict(f"Slot '{req_slot}' is already bound to account {held_id}")
        held_lease = held_on_slot.get("lease") if isinstance(held_on_slot.get("lease"), dict) else {}
        return _format_leased_account_response(
            project_id, run, held_on_slot, held_lease, slot=req_slot, reused=True,
        )

    target_row: dict[str, Any] | None = None
    if explicit_id:
        target_row = next((r for r in all_accounts if _account_id_of(r) == explicit_id), None)
        if target_row is None:
            raise LookupError(f"Account not found in project: {explicit_id}")

    scope_app_id = _resolve_scope_app_id(
        project_id, run, requested_app_id=app_id, account=target_row,
    )
    scope_env = (
        str(env or "").strip()
        or str(run.get("env_name") or "").strip()
        or str(env_doc.get("default_profile") or "test").strip()
        or "test"
    )

    pool_defs = pool_templates.merged_pool_field_defs(env_doc)
    defs_by_key = {
        str(d.get("key") or ""): d for d in pool_defs if str(d.get("key") or "")
    }
    templates = project_account_pool.list_templates_for_project(env_doc) if role_q else []

    clauses: list[dict[str, str]] = [{"facet": "health", "op": "eq", "value": "available"}]
    if lifecycle_q:
        clauses.append({"facet": "lifecycle", "op": "eq", "value": lifecycle_q})
    for fk, fv in facet_filters.items():
        if fk == "health" and fv == "available":
            continue
        clauses.append({"facet": fk, "op": "eq", "value": fv})
    requirements: dict[str, Any] = {"all": clauses, "prefer": [], "env": scope_env}

    device_sn = str(run.get("device_id") or "").strip()
    source_rows = [target_row] if target_row is not None else all_accounts

    eligible: list[dict[str, Any]] = []
    role_scores: dict[str, int] = {}
    for row in source_rows:
        aid = _account_id_of(row)
        if not aid or aid in other_slot_ids:
            continue
        if row.get("locked"):
            continue
        if not app_scope.account_matches_app(row, scope_app_id):
            continue
        if not env_scope.account_matches_env(row, scope_env):
            continue
        lease = row.get("lease") if isinstance(row.get("lease"), dict) else {}
        if resource_pool.lease_blocks_other_holder(lease, run_id=run_id, sn=device_sn):
            continue
        row_for_match = {**row, "env": scope_env}
        facet_vals = resource_pool.account_facet_values_for_match(row_for_match)
        if facet_vals.get("health") in _UNHEALTHY_STATES:
            continue
        ok_req, _, _ = resource_pool.match_requirements(
            facet_vals, requirements, field_defs=defs_by_key,
        )
        if not ok_req:
            continue
        if template_q and not _account_matches_template(
            row_for_match, facet_vals, template_q, env_doc, defs_by_key,
        ):
            continue
        if role_q:
            r_score = _role_match_score(
                row_for_match, facet_vals, role_q, env_doc, templates, defs_by_key,
            )
            if r_score is None:
                continue
            role_scores[aid] = r_score
        else:
            role_scores[aid] = 0
        eligible.append(row)

    if not eligible:
        if explicit_id:
            raise RunConflict(f"Account {explicit_id} is unavailable or does not match lease criteria")
        raise RunConflict("No eligible free account available in project pool")

    ranked = project_env.pick_test_accounts(
        eligible,
        app_id=scope_app_id,
        env=scope_env,
        env_doc=env_doc,
        requirements=requirements,
        run_id=run_id,
        holder_sn=device_sn,
        project_id=project_id,
        excluded_account_ids=other_slot_ids,
    )
    if not ranked:
        ranked = eligible

    ranked.sort(
        key=lambda item: (
            -role_scores.get(_account_id_of(item), 0),
            -int(item.get("score") or 0),
            _account_id_of(item),
        )
    )

    ttl = max(60, min(int(ttl_seconds), 7200))
    platform = str(run.get("platform") or "").strip().lower()
    last_code = ""
    for candidate in ranked:
        cid = _account_id_of(candidate)
        now_utc = datetime.now(UTC)
        lease_payload = {
            "run_id": run_id,
            "sn": device_sn,
            "app_id": scope_app_id,
            "env": scope_env,
            "platform": platform,
            "slot": req_slot,
            "leased_at": now_utc.isoformat(),
            "expires_at": (now_utc + timedelta(seconds=ttl)).isoformat(),
        }
        claimed = pool_account_store.try_claim_account_lease(
            project_id,
            cid,
            lease_payload,
            requirements=requirements,
            field_defs=defs_by_key,
            app_id=scope_app_id,
        )
        if not claimed:
            last_code = resource_claim_tx.claim_failure_code()
            continue

        fresh = pool_account_store.get_account(project_id, cid) or candidate
        fresh_lease = fresh.get("lease") if isinstance(fresh.get("lease"), dict) else lease_payload
        _log_allocation_best_effort(
            project_id=project_id,
            action="lease_claim",
            message=f"Runtime SDK 租号成功 {project_env.account_ident(fresh)} (slot={req_slot})",
            env=scope_env,
            run_id=run_id,
            sn=device_sn,
            account_id=cid,
            account_ident=project_env.account_ident(fresh),
            detail={"slot": req_slot, "role": role_q, "template_id": template_q},
        )
        return _format_leased_account_response(
            project_id, run, fresh, fresh_lease, slot=req_slot, reused=False,
        )

    suffix = f" ({last_code})" if last_code else ""
    raise RunConflict(f"Could not claim an eligible free account{suffix}")


def _taint_and_release_account_atomic(
    project_id: str,
    account_id: str,
    run_id: str,
    expected_lease: dict[str, Any],
    reason: str,
) -> bool:
    clean_reason = str(reason or "").strip()
    now_ts = int(time.time())
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = (
            db.query(PoolAccount)
            .filter(PoolAccount.project_id == project_id, PoolAccount.id == account_id)
            .one_or_none()
        )
        if row is None:
            return False
        current_lease = row.lease if isinstance(row.lease, dict) else {}
        if str(current_lease.get("run_id") or "").strip() != run_id or current_lease != expected_lease:
            return False
        row.locked = 1
        row.lease = {}
        if clean_reason:
            existing_note = str(row.note or "").strip()
            taint_tag = f"[tainted:{run_id[:8]}] {clean_reason}"
            row.note = (f"{existing_note} | {taint_tag}" if existing_note else taint_tag)[:200]
        row.updated_at = now_ts
        health_row = (
            db.query(PoolAccountFacet)
            .filter(
                PoolAccountFacet.project_id == project_id,
                PoolAccountFacet.account_id == account_id,
                PoolAccountFacet.facet_key == "health",
            )
            .one_or_none()
        )
        if health_row is None:
            db.add(
                PoolAccountFacet(
                    project_id=project_id,
                    account_id=account_id,
                    facet_key="health",
                    facet_value="quarantine",
                )
            )
        else:
            health_row.facet_value = "quarantine"
        return True


def release_runtime_account(
    run_id: str,
    token: str,
    *,
    account_id: str | None = None,
    slot: str = "default",
    tainted: bool = False,
    reason: str = "",
) -> dict[str, Any]:
    run = _require_active_run(run_id, token)
    project_id = _require_project_id(run)
    account, lease, resolved_slot = _resolve_leased_account_for_run(
        project_id,
        run_id,
        account_id=account_id,
        slot=slot,
        require_unexpired=False,
    )
    target_id = _account_id_of(account)
    clean_reason = str(reason or "").strip()

    if tainted:
        ok_release = _taint_and_release_account_atomic(
            project_id, target_id, run_id, lease, clean_reason,
        )
    else:
        ok_release = pool_account_store.set_account_lease(
            project_id, target_id, {}, expected_lease=lease,
        )
    if not ok_release:
        raise RunConflict(f"Account {target_id} lease changed concurrently during release")

    ident = project_env.account_ident(account) or target_id
    _log_allocation_best_effort(
        project_id=project_id,
        action="lease_release",
        message=(
            f"Runtime SDK 标记脏号并隔离 {ident}"
            if tainted
            else f"Runtime SDK 释放租约 {ident}"
        ),
        env=str(lease.get("env") or account.get("env") or ""),
        run_id=run_id,
        sn=str(lease.get("sn") or run.get("device_id") or ""),
        account_id=target_id,
        account_ident=ident,
        detail={"slot": resolved_slot, "tainted": bool(tainted), "reason": clean_reason},
    )
    return {
        "account_id": target_id,
        "slot": resolved_slot,
        "released": True,
        "tainted": bool(tainted),
        "reason": clean_reason,
    }


def resolve_runtime_account_otp(
    run_id: str,
    token: str,
    *,
    account_id: str | None = None,
    slot: str = "default",
    env_profile: str | None = None,
    env_surface: str = "",
    since_ts: float | None = None,
    lookback_seconds: int = 600,
    timeout_ms: int = 15000,
    poll_interval_ms: int = 2000,
    subject_contains: str = "",
    from_allowlist: list[str] | None = None,
) -> dict[str, Any]:
    run = _require_active_run(run_id, token)
    project_id = _require_project_id(run)
    env_doc = _load_env_doc(project_id)
    account, lease, _resolved_slot = _resolve_leased_account_for_run(
        project_id,
        run_id,
        account_id=account_id,
        slot=slot,
        require_unexpired=True,
    )
    target_id = _account_id_of(account)
    scope_app_id = _resolve_leased_app_id(project_id, run, account, lease)
    lease_env = (
        str(lease.get("env") or "").strip()
        or str(account.get("env") or "").strip()
        or str(run.get("env_name") or "").strip()
        or "test"
    )
    env_key = str(env_profile or "").strip() or lease_env
    if not env_scope.account_matches_env(account, env_key):
        raise ValueError("account_environment_mismatch")

    lease_sn = str(lease.get("sn") or run.get("device_id") or "").strip()
    creds = pool_account_store.read_leased_account_credentials(
        project_id,
        target_id,
        run_id=run_id,
        sn=lease_sn,
        app_id=scope_app_id,
        env=lease_env,
        fields=("otp",),
    )
    if creds is None:
        raise RunConflict(f"Account {target_id} lease is no longer valid")

    account_code = str(creds.get("otp") or "").strip()
    if account_code:
        return {
            "account_id": target_id,
            "code": account_code,
            "source": "account",
            "requires_human": False,
            "hint": "账号本身配置了固定验证码",
        }

    surface = str(env_surface or "").strip()
    secrets_cfg = otp_resolve.resolve_effective_secrets(
        env_doc,
        env_profile=env_key,
        env_surface=surface,
        app_id=scope_app_id,
    )
    otp_cfg = secrets_cfg.get("otp") if isinstance(secrets_cfg.get("otp"), dict) else {}
    mode = str(otp_cfg.get("mode") or "auto").strip().lower()
    fixed = str(otp_cfg.get("fixed") or "").strip()

    if fixed and mode in ("fixed", "auto"):
        return {
            "account_id": target_id,
            "code": fixed,
            "source": "fixed",
            "requires_human": False,
            "hint": "使用项目环境配置的固定验证码",
        }
    if mode == "hitl":
        return {
            "account_id": target_id,
            "code": "",
            "source": "hitl",
            "requires_human": True,
            "hint": "当前环境接码模式是 hitl，请让用户从真实短信/邮箱读出验证码",
        }

    mail = str(account.get("email") or "").strip()
    phone = str(account.get("phone") or "").strip()
    recipient = mail or phone
    owner_uid = str(run.get("owner_user_id") or "").strip()
    inbox = ""
    try:
        inbox = otp_resolve.gmail_inbox_address(
            env_doc, plugin_user_id=owner_uid, sn=lease_sn,
        )
    except Exception:
        inbox = ""

    allow_src = list(from_allowlist) if from_allowlist else list(otp_cfg.get("from_allowlist") or [])
    allow = [str(x).strip() for x in allow_src if str(x).strip()][:20]
    subject = str(subject_contains or otp_cfg.get("subject_contains") or "").strip()[:120]

    if mode in ("gmail", "auto") and mail and inbox:
        try:
            fetched = gmail_otp.fetch_otp(
                recipient=recipient,
                inbox=inbox,
                since_ts=since_ts,
                lookback_seconds=lookback_seconds,
                timeout_ms=timeout_ms,
                poll_interval_ms=poll_interval_ms,
                subject_contains=subject,
                from_allowlist=allow,
            )
            code = str((fetched or {}).get("code") or "").strip()
            if code:
                return {
                    "account_id": target_id,
                    "code": code,
                    "source": "gmail",
                    "requires_human": False,
                    "hint": str((fetched or {}).get("hint") or "从该账号绑定的 Gmail 收件箱取码"),
                }
            return {
                "account_id": target_id,
                "code": "",
                "source": "hitl",
                "requires_human": True,
                "hint": str((fetched or {}).get("hint") or "Gmail 收件箱暂未收到验证码"),
            }
        except (gmail_otp.NodeUnavailable, gmail_otp.OtpError) as exc:
            return {
                "account_id": target_id,
                "code": "",
                "source": "hitl",
                "requires_human": True,
                "hint": str(exc),
            }

    if mode == "gmail":
        hint = (
            "接码模式是 Gmail，但账号没有 email"
            if not mail
            else "接码模式是 Gmail，但当前用户/节点没有已配置的 Gmail 收件箱"
        )
        return {
            "account_id": target_id,
            "code": "",
            "source": "hitl",
            "requires_human": True,
            "hint": hint,
        }
    if mode == "fixed":
        return {
            "account_id": target_id,
            "code": "",
            "source": "hitl",
            "requires_human": True,
            "hint": "接码模式是 fixed，但项目环境 otp.fixed 为空",
        }
    return {
        "account_id": target_id,
        "code": "",
        "source": "hitl",
        "requires_human": True,
        "hint": "没有固定码、没有可用的 Gmail 收件箱；真实短信需要用户从手机读出验证码",
    }


def _build_auth_scope(
    project_id: str,
    run: dict[str, Any],
    account: dict[str, Any],
    lease: dict[str, Any],
    *,
    raw_origin: str,
    surface: str = "",
) -> dict[str, str]:
    target_id = _account_id_of(account)
    scope_app_id = _resolve_leased_app_id(project_id, run, account, lease)
    scope_env = (
        str(lease.get("env") or "").strip()
        or str(account.get("env") or "").strip()
        or str(run.get("env_name") or "").strip()
        or "test"
    )
    eff_surface = str(surface or "").strip() or str(lease.get("env_surface") or "").strip()
    norm_origin = web_auth_snapshots.origin(raw_origin)
    result = {
        "project_id": project_id,
        "app_id": scope_app_id,
        "account_id": target_id,
        "env": scope_env,
        "surface": eff_surface,
        "origin": norm_origin,
    }
    result["scope_id"] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    return result


def _translate_web_auth_error(exc: ValueError) -> Exception:
    if str(exc) == "resource_account_missing":
        return RunConflict("Account lease is missing or expired")
    return exc


def _resolve_snapshot_identity(
    account: dict[str, Any],
    identity_field: str | None,
    identity_value: str | None,
) -> tuple[str, str]:
    field = str(identity_field or "").strip()
    value = str(identity_value or "").strip()
    if field and value:
        return field, value
    if field and not value:
        inferred = str(account.get(field) or "").strip()
        if not inferred:
            raise ValueError(f"web_auth_identity_missing: account has no {field}")
        return field, inferred
    if value and not field:
        for cand in _IDENTITY_PREFERENCE:
            if str(account.get(cand) or "").strip() == value:
                return cand, value
        for cand in _IDENTITY_PREFERENCE:
            if str(account.get(cand) or "").strip():
                return cand, value
        raise ValueError("web_auth_identity_missing: account has no email, phone, or username")
    for cand in _IDENTITY_PREFERENCE:
        inferred = str(account.get(cand) or "").strip()
        if inferred:
            return cand, inferred
    raise ValueError("web_auth_identity_missing: account has no email, phone, or username")


def get_runtime_auth_snapshot(
    run_id: str,
    token: str,
    *,
    account_id: str | None = None,
    slot: str = "default",
    origin: str,
    surface: str = "",
) -> dict[str, Any]:
    run = _require_active_run(run_id, token)
    project_id = _require_project_id(run)
    account, lease, _resolved_slot = _resolve_leased_account_for_run(
        project_id,
        run_id,
        account_id=account_id,
        slot=slot,
        require_unexpired=True,
    )
    scope = _build_auth_scope(
        project_id, run, account, lease, raw_origin=origin, surface=surface,
    )
    try:
        res = web_auth_snapshots.get(scope, expected_lease={"run_id": run_id})
    except ValueError as exc:
        raise _translate_web_auth_error(exc) from exc

    state = str(res.get("state") or "missing")
    base: dict[str, Any] = {
        "state": state,
        "account_id": scope["account_id"],
        "origin": scope["origin"],
        "revision": res.get("revision"),
        "expires_at": res.get("expires_at"),
    }
    if state == "available":
        cred = res.get("credential") if isinstance(res.get("credential"), dict) else {}
        base.update(
            storage_state=cred.get("storage_state") or {"cookies": [], "origins": []},
            session_storage=cred.get("session_storage") or {},
            identity_field=cred.get("identity_field") or "",
            identity_value=cred.get("identity_value") or "",
        )
    return base


def save_runtime_auth_snapshot(
    run_id: str,
    token: str,
    *,
    account_id: str | None = None,
    slot: str = "default",
    origin: str,
    surface: str = "",
    ttl_seconds: int = 3600,
    storage_state: dict[str, Any],
    session_storage: dict[str, dict[str, str]] | None = None,
    identity_field: str | None = None,
    identity_value: str | None = None,
) -> dict[str, Any]:
    run = _require_active_run(run_id, token)
    project_id = _require_project_id(run)
    account, lease, _resolved_slot = _resolve_leased_account_for_run(
        project_id,
        run_id,
        account_id=account_id,
        slot=slot,
        require_unexpired=True,
    )
    scope = _build_auth_scope(
        project_id, run, account, lease, raw_origin=origin, surface=surface,
    )
    resolved_field, resolved_value = _resolve_snapshot_identity(
        account, identity_field, identity_value,
    )
    payload = {
        "storage_state": storage_state,
        "session_storage": dict(session_storage or {}),
        "identity_field": resolved_field,
        "identity_value": resolved_value,
    }
    try:
        res = web_auth_snapshots.save(
            scope, payload, int(ttl_seconds), expected_lease={"run_id": run_id},
        )
    except ValueError as exc:
        raise _translate_web_auth_error(exc) from exc

    return {
        "state": "available",
        "account_id": scope["account_id"],
        "origin": scope["origin"],
        "revision": res["revision"],
        "expires_at": res["expires_at"],
    }


def invalidate_runtime_auth_snapshot(
    run_id: str,
    token: str,
    *,
    account_id: str | None = None,
    slot: str = "default",
    origin: str,
    surface: str = "",
    revision: str,
) -> dict[str, Any]:
    run = _require_active_run(run_id, token)
    project_id = _require_project_id(run)
    account, lease, _resolved_slot = _resolve_leased_account_for_run(
        project_id,
        run_id,
        account_id=account_id,
        slot=slot,
        require_unexpired=True,
    )
    scope = _build_auth_scope(
        project_id, run, account, lease, raw_origin=origin, surface=surface,
    )
    try:
        res = web_auth_snapshots.invalidate(
            scope, revision, expected_lease={"run_id": run_id},
        )
    except ValueError as exc:
        raise _translate_web_auth_error(exc) from exc

    return {
        "account_id": scope["account_id"],
        "origin": scope["origin"],
        "invalidated": bool(res.get("invalidated")),
    }
