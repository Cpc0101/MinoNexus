from __future__ import annotations

from copy import deepcopy
from typing import Any

DEFAULT_POLICY = {"mode": "ui_identity", "env_profiles": [], "env_surfaces": [],
                  "authenticated_content_hint": "", "logout_navigation_hint": ""}

MODES = frozenset({"ui_identity", "submitted_account"})


def normalize_policy(value: Any) -> dict:
    if value is None:
        return deepcopy(DEFAULT_POLICY)
    if not isinstance(value, dict) or set(value) - set(DEFAULT_POLICY):
        raise ValueError("登录校验配置字段无效")
    mode = value.get("mode", "ui_identity")
    if mode not in MODES:
        raise ValueError("未知登录校验模式")
    result = {"mode": mode}
    for key, label in (("authenticated_content_hint", "登录专属页面说明"),
                       ("logout_navigation_hint", "退出登录导航说明")):
        hint = value.get(key, "")
        if not isinstance(hint, str) or len(hint) > 1200:
            raise ValueError(f"{label}必须是1200字以内的文字")
        result[key] = hint.strip()
    for key in ("env_profiles", "env_surfaces"):
        raw = value.get(key, [])
        if (not isinstance(raw, list) or len(raw) > 32
                or any(not isinstance(x, str) or not x.strip() or len(x) > 80 for x in raw)):
            raise ValueError("登录校验环境与渠道必须是有效字符串列表")
        result[key] = sorted(set(x.strip() for x in raw))
    if mode == "submitted_account" and not all(result[k] for k in ("env_profiles", "env_surfaces")):
        raise ValueError("提交账号绑定必须明确指定生效环境和渠道")
    return result


def policy_for_context(ctx: Any) -> dict:
    try:
        return normalize_policy((getattr(ctx, "playbook", None) or {}).get("login_evidence_policy"))
    except (ValueError, TypeError, AttributeError):
        return deepcopy(DEFAULT_POLICY)


def submitted_account_enabled(ctx: Any) -> bool:
    policy = policy_for_context(ctx)
    return (policy["mode"] == "submitted_account"
            and str(getattr(ctx, "env_profile", "") or "") in policy["env_profiles"]
            and str(getattr(ctx, "env_surface", "") or "") in policy["env_surfaces"])


def clear_submission(ctx: Any) -> None:
    ctx.login_account_fill_proof = {}
    ctx.login_submission_proof = {}


def configured_session_knowledge(ctx: Any) -> str:
    import json

    policy = policy_for_context(ctx)
    if (str(getattr(ctx, "env_profile", "") or "") not in policy["env_profiles"]
            or str(getattr(ctx, "env_surface", "") or "") not in policy["env_surfaces"]):
        return ""
    return json.dumps({"app_login_evidence_config": {
        "account_binding_source": policy["mode"],
        "ui_identity_observability": "unavailable" if policy["mode"] == "submitted_account" else "visible_identity_required",
        "authenticated_content_hint": policy["authenticated_content_hint"],
        "logout_control_location_hint": policy["logout_navigation_hint"],
    }}, ensure_ascii=False)
