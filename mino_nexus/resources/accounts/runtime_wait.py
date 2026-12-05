"""Capture the resolved pool predicate, rather than replaying a Scout to rediscover it."""
from contextvars import ContextVar
from copy import deepcopy
import json

selector_capture = ContextVar("runtime_account_selector", default=None)


def capture(ctx, project_id, requirements, env_doc, *, login_kind):
    output = selector_capture.get()
    if output is None:
        return
    from mino_nexus.resources.accounts.account_facts import CLAUSE_OPS
    from mino_nexus.resources.accounts.pool_templates import merged_pool_field_defs

    selector = {"project_id": project_id, "app_id": ctx.app_id, "platform": ctx.platform,
                "env": ctx.env_profile, "package": ctx.target_package, "surface": ctx.env_surface,
                "build": str(getattr(ctx, "app_version", "") or ""), "login_kind": login_kind}
    keys = set()
    for bucket in ("all", "prefer"):
        clauses = []
        raw = requirements.get(bucket) or []
        if len(raw) > 32:
            return
        for clause in raw:
            if not isinstance(clause, dict):
                return
            facet, op, value = clause.get("facet"), clause.get("op", "eq"), clause.get("value")
            if (not isinstance(facet, str) or not facet or len(facet) > 80
                    or not isinstance(op, str) or op not in CLAUSE_OPS
                    or not isinstance(value, str) or not value.strip() or len(value) > 256
                    or facet.lower() in {"password", "passwd", "secret", "token", "otp", "otp_code", "api_key"}):
                return
            clauses.append({"facet": facet, "op": op, "value": value})
            keys.add(facet)
        selector[bucket] = clauses
    if not selector["all"] and not selector["prefer"]:
        return
    selector["field_defs"] = {field["key"]: {"options": [
        {"value": str(option.get("value") or ""), "label": str(option.get("label") or "")}
        for option in field.get("options") or [] if isinstance(option, dict)]}
        for field in merged_pool_field_defs(env_doc) if field.get("key") in keys}
    if len(json.dumps(selector, ensure_ascii=False).encode()) <= 16384:
        output.update(deepcopy(selector))


def selectors_for_retry(case):
    return case.get("runtime_account_selectors") or {}


def fact_scope(selector, owner):
    return {**{key: selector[key] for key in ("app_id", "platform", "build", "env")}, "owner": owner}


def still_matches(account_id, selector, requirements):
    """Recheck explicit conditions if the restarted script asks for the learned slot."""
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.pool_account import PoolAccount
    from mino_nexus.platform.identity import require_user_id
    from mino_nexus.resources.pool_account_store import _account_to_dict, _facets_for_account
    from mino_nexus.resources.resource_pool import (
        account_facet_values_for_match, match_requirements, relax_pool_session_for_device_login,
    )

    explicit = relax_pool_session_for_device_login(requirements)
    if not explicit.get("all"):
        return True
    project = selector["project_id"]
    with session_scope() as db:
        account = db.get(PoolAccount, account_id)
        if account is None or account.project_id != project:
            return False
        facets = _facets_for_account(db, project, account_id, fact_scope=fact_scope(selector, require_user_id()))
        values = account_facet_values_for_match({**_account_to_dict(account, facets), "env": selector["env"]})
    return match_requirements(values, explicit, field_defs=selector["field_defs"])[0]
