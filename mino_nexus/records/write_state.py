from __future__ import annotations

from typing import Any


def unresolved(doc: dict | None, sn: str = "") -> list[dict]:
    values = (doc or {}).get("write_safety") or {}
    return [v for v in values.values() if isinstance(v, dict)
            and v.get("state") in {"pending", "isolated"}
            and (not sn or not v.get("sn") or v.get("sn") == sn)]


def case_attempt_scopes(doc: dict | None) -> dict[str, tuple[str, str]]:
    scopes: dict[str, tuple[str, str]] = {}
    for case in (doc or {}).get("cases") or []:
        attempt = str(case.get("attempt_id") or "")
        if attempt:
            scopes[attempt] = (str(case.get("case_id") or ""),
                               str(case.get("execution_unit_id") or ""))
    return scopes


def blocking_actions(doc: dict | None, *, sn: str = "", case_id: str = "",
                     execution_unit_id: str = "", web: bool = False,
                     attempt_scopes: dict[str, tuple[str, str]] | None = None) -> list[dict]:
    entries = unresolved(doc, sn)
    if not web:
        return entries
    blocked: list[dict] = []
    for item in entries:
        entry_case = str(item.get("case_id") or "")
        entry_unit = str(item.get("execution_unit_id") or "")
        if entry_case or entry_unit:
            if ((case_id and entry_case == case_id)
                    or (execution_unit_id and entry_unit == execution_unit_id)):
                blocked.append(item)
            continue
        attempt = str(item.get("attempt_id") or "")
        scope = (attempt_scopes or {}).get(attempt) if attempt else None
        if scope:
            scope_case, scope_unit = scope
            if ((case_id and scope_case == case_id)
                    or (execution_unit_id and scope_unit == execution_unit_id)):
                blocked.append(item)
            continue
        blocked.append(item)
    return blocked


def protected(run_id: str, *, db=None, sn: str = "") -> bool:
    if not run_id:
        return False
    from mino_nexus.models.run import AppRegressionRun
    try:
        if db is not None:
            scope_attempt = ""
            row = db.get(AppRegressionRun, run_id)
            if row is None:
                from mino_nexus.models.session_event import SessionMeta
                attempt = db.get(SessionMeta, run_id)
                if attempt is not None:
                    row = db.get(AppRegressionRun, attempt.run_id)
                    if (row is None or not attempt.owner_user_id
                            or attempt.owner_user_id != row.owner_user_id):
                        return True
                    scope_attempt = str(run_id)
                    run_id = row.run_id
            if row:
                actions = unresolved(row.payload, sn)
                if scope_attempt:
                    actions = [item for item in actions
                               if str(item.get("attempt_id") or "") in ("", scope_attempt)]
                if actions:
                    return True
            from mino_nexus.models.execution_resource import ExecutionResource
            import time
            resources = db.query(ExecutionResource).filter_by(run_id=run_id)
            if sn:
                resources = resources.filter((ExecutionResource.sn == sn) | (ExecutionResource.sn == ""))
            if scope_attempt:
                resources = resources.filter(ExecutionResource.attempt_id.in_(("", scope_attempt)))
            return any(resource.state == "isolated" or (resource.state == "held" and resource.expires_at <= time.time())
                       for resource in resources.all())
        from mino_nexus.core.database import session_scope
        with session_scope() as session:
            return protected(run_id, db=session, sn=sn)
    except Exception:
        return True
