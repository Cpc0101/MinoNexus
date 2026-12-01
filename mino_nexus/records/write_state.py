"""写动作安全状态（只读）：判断某次运行/某台设备是否还有未结算的写。

原住在 `services/run_write_safety.py`，但 `protected()` 本身只读库、不发放资源，
却被 `session_store`（要进 `records/`）依赖。把它下沉到 `records/`，事件日志就能
在不反向依赖 `services` 的前提下引用它；`run_write_safety` 继续 re-export，调用点不变。
"""
from __future__ import annotations

from typing import Any


def unresolved(doc: dict | None, sn: str = "") -> list[dict]:
    values = (doc or {}).get("write_safety") or {}
    return [v for v in values.values() if isinstance(v, dict)
            and v.get("state") in {"pending", "isolated"}
            and (not sn or not v.get("sn") or v.get("sn") == sn)]


def case_attempt_scopes(doc: dict | None) -> dict[str, tuple[str, str]]:
    """Map a case's Scout record attempt ID to its ``(case_id, unit_id)`` scope.

    Ledger entries written before per-case fencing carry only ``attempt_id``.
    That ID is the Scout record attempt stored on the case row, so it is a valid
    join key from a ledger entry back to the lane that produced it.
    """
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
    """Unsettled writes that should fence this admission.

    Shared physical devices carry one console state, so any unknown write on the
    SN blocks every case. Web lanes are independent browser units: an unknown
    write fences only the case/unit that produced it.

    Legacy Web entries written before per-case fencing have no case/unit. When
    ``attempt_scopes`` resolves their ``attempt_id`` to a lane, they fence only
    that lane; a different lane keeps running instead of inheriting an earlier
    case's unknown write. Entries that still cannot be attributed stay
    conservative and block every Web case.

    ``attempt_id`` is not compared with the admission's own ``resource*``
    attempt id; the join is always through ``attempt_scopes``.
    """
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
    """True 表示"写结果未知"，调用方不得据此释放资源或宣称成功。

    When ``run_id`` names one archived attempt session, only that attempt's own
    ledger entries and resource rows fence it. Resolving the parent task must not
    let an older attempt's unknown write block a brand-new attempt: that is how a
    single stuck case used to freeze every later case in the same run.
    """
    if not run_id:
        return False
    from mino_nexus.models.run import AppRegressionRun
    try:
        if db is not None:
            scope_attempt = ""
            row = db.get(AppRegressionRun, run_id)
            if row is None:
                # Strict account leases are owned by the persisted attempt session.
                # Resolve its task explicitly; never infer the parent from ID syntax.
                from mino_nexus.models.session_event import SessionMeta
                attempt = db.get(SessionMeta, run_id)
                if attempt is not None:
                    row = db.get(AppRegressionRun, attempt.run_id)
                    if (row is None or not attempt.owner_user_id
                            or attempt.owner_user_id != row.owner_user_id):
                        return True  # An orphaned/foreign binding is not release evidence.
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
        return True  # 状态不可读不能成为释放设备或账号的依据。
