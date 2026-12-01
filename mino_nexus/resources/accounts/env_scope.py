"""账号可用环境范围；租约与登录证据仍绑定单个执行环境。"""
from __future__ import annotations

import re
from collections.abc import Mapping


def normalize_envs(value) -> list[str]:
    if not isinstance(value, list) or not value or len(value) > 100:
        raise ValueError("account_envs_required_or_invalid")
    if any(not isinstance(item, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,24}", item) for item in value):
        raise ValueError("account_envs_invalid")
    return list(dict.fromkeys(value))


def account_envs(row) -> list[str]:
    get = row.get if isinstance(row, Mapping) else lambda key, default=None: getattr(row, key, default)
    value = get("envs")
    if value is not None:
        return list(value) if isinstance(value, list) else []
    legacy = get("env")
    return [str(legacy)] if legacy else []


def account_matches_env(row, env: str) -> bool:
    return bool(env) and env in account_envs(row)


def validate_environment_scope(env_doc: dict, envs: list[str]) -> None:
    keys = {item["key"] for item in env_doc.get("environments", [])}
    if any(env not in keys for env in envs):
        raise ValueError("account_env_not_in_project")
