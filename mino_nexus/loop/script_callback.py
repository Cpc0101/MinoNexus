"""Scout 执行脚本时，账号、步骤、失败和证据回调本仓。验证码和模型在 Scout 本机完成。"""
from __future__ import annotations

import threading
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from mino_nexus.core import protocol as P
from mino_nexus.core.log import SLog

TAG = "ScriptCallback"
# 脚本回调不再是一张固定白名单：认不认识由 `_call()` 的分支决定，
# 不认识的 op 直接回 FAIL 并带上名字，不再静默吞掉。
STEP_CAP = "script.step"
SESSION_CAP = "script.session"
LEASE_CAP = "script.lease"
_EVIDENCE_CAPS = frozenset({STEP_CAP, SESSION_CAP})
_ALIASES = {
    "account": "case.account",
    "account_claim_get": "case.account_claim_get",
    "note": "case.note",
    "step": "case.step",
    "fail": "case.fail",
}
HANDLED = frozenset({
    "asset.list", "asset.begin", "asset.upload", "asset.complete", "asset.download",
    "web_auth_get", "web_auth_save", "web_auth_invalidate", "defect.coordinate",
    "case.account_claim_get", "account_claim_get", "case.account", "case.note", "case.step", "case.fail",
    "account", "note", "step", "fail", STEP_CAP, SESSION_CAP, LEASE_CAP, "record.sync", "repo.apps_sync", "slot.state_ack",
})

_GUARD = threading.Lock()
_ADMISSIONS: dict[str, "ScriptAdmission"] = {}


@dataclass
class ScriptAdmission:
    run_id: str
    session_id: str
    case_id: str
    sn: str
    node_id: str
    project_id: str
    app_id: str
    provider_id: str
    owner_user_id: str
    platform: str
    case: dict[str, Any]
    ctx: Any
    writer: Any
    steps: list[dict[str, Any]] = field(default_factory=list)
    step_seq: int = 0
    step_open: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    local_lease: Callable[..., None] | None = None
    host_instance_id: str = ""
    slot_generation: int | None = None


def register(admission: ScriptAdmission) -> None:
    with _GUARD:
        _ADMISSIONS[admission.session_id] = admission


def unregister(run_id: str, session_id: str = "") -> None:
    with _GUARD:
        for key, value in list(_ADMISSIONS.items()):
            if value.run_id == run_id and (not session_id or key == session_id):
                _ADMISSIONS.pop(key, None)


def handle(node_id: str, req: P.Execute) -> P.Result:
    cap = str(req.capability_id or "")
    params = dict(req.params or {})
    if not str(params.get("run_id") or "").strip() and req.run_id:
        params["run_id"] = str(req.run_id)
    if cap == "script.callback":
        cap = str(params.get("op") or "")
    cap = _ALIASES.get(cap, cap)
    from mino_nexus.core.callback_scope import require_callback_current
    try:
        require_callback_current()
        if cap == "slot.state_ack":
            from mino_nexus.resources.node_registry import get_registry
            data = get_registry().acknowledge_slot_state(node_id, params)
            return P.Result(run_id=req.run_id, step_idx=req.step_idx, status=P.EventStatus.PASS,
                            summary="slot state accepted", executor_used="nexus", data=data)
        if cap == "defect.coordinate":
            from mino_nexus.resources.defect_creation import coordinate
            # Coordination survives the business admission being retired at task end.
            params.pop('run_id', None)
            data = coordinate(node_id, params)
            return P.Result(run_id=req.run_id, step_idx=req.step_idx, status=P.EventStatus.PASS,
                summary='defect creation coordinated', executor_used='nexus', data=data)
        if cap == "record.sync":
            from mino_nexus.loop.scout_record_tasks import receive
            row = receive(node_id, params)
            return P.Result(run_id=req.run_id, step_idx=req.step_idx, status=P.EventStatus.PASS,
                            summary="manual closure retained" if "ignored_summary_version" in row else "summary persisted",
                            executor_used="nexus", data={"attempt_id": row["attempt_id"],
                            "ack_version": row.get("ignored_summary_version", row["summary_version"])})
        if cap == "repo.apps_sync":
            from mino_nexus.platform.identity import execution_user
            from mino_nexus.resources import repo_apps
            from mino_nexus.resources.node_registry import get_registry
            node = get_registry().get_node(node_id)
            if node is None or not node.owner_user_id:
                raise PermissionError("node_owner_required")
            with execution_user(node.owner_user_id):
                doc = repo_apps.sync_from_node(
                    node_id,
                    node.owner_user_id,
                    project_id=str(params.get("project_id") or ""),
                    repo_url=str(params.get("repo_url") or ""),
                    revision=str(params.get("revision") or ""),
                    branch=str(params.get("branch") or ""),
                    apps=params.get("apps"),
                    replace_all=bool(params.get("replace_all", True)),
                )
            return P.Result(run_id=req.run_id, step_idx=req.step_idx, status=P.EventStatus.PASS,
                            summary="repo apps synced", executor_used="nexus", data=doc)
        if cap == "case.account_claim_get":
            from mino_nexus.resources import account_claim_receipts
            from mino_nexus.resources.node_registry import get_registry
            from mino_nexus.platform.identity import execution_user
            node = get_registry().get_node(node_id)
            if node is None or not node.owner_user_id:
                raise PermissionError("account_claim_scope_mismatch")
            with execution_user(node.owner_user_id):
                data = account_claim_receipts.read(str(params.get("session_id") or ""), node_id,
                    str(params.get("run_id") or ""), str(params.get("claim_request_id") or ""))
            return P.Result(run_id=req.run_id, step_idx=req.step_idx, status=P.EventStatus.PASS,
                            summary="claim receipt only; not current lease ownership", executor_used="nexus", data=data)
        admission = _require(node_id, params)
        with admission.lock:
            require_callback_current()
            if _require(node_id, params) is not admission:
                raise PermissionError("callback_admission_replaced")
            data = _call(admission, cap, params)
        require_callback_current()
        summary = str(data.pop("_summary", "") or "ok")[:300]
        return P.Result(
            run_id=str(req.run_id or admission.run_id),
            step_idx=int(req.step_idx),
            status=P.EventStatus.PASS,
            summary=summary,
            executor_used="nexus",
            data=data,
        )
    except Exception as exc:
        code = str(getattr(exc, "code", "") or getattr(exc, "reason_code", "") or "")
        if not code and isinstance(exc, (ValueError, PermissionError)) and re.fullmatch(r"[a-z][a-z0-9_]{0,119}", str(exc)):
            code = str(exc)
        message = str(exc)[:300] or code or "callback_rejected"
        SLog.w(TAG, f"callback={cap} node={node_id} run={params.get('run_id')} "
               f"session={params.get('session_id')} rejected={code or type(exc).__name__}")
        return P.Result(
            run_id=str(req.run_id or params.get("run_id") or ""),
            step_idx=int(req.step_idx),
            status=P.EventStatus.FAIL,
            summary=message,
            error=code or type(exc).__name__,
            executor_used="nexus",
            data={"reason_code": code or "callback_rejected", "reason_detail": getattr(exc, "reason_detail", {})},
        )


def _require(node_id: str, params: dict[str, Any]) -> ScriptAdmission:
    run_id = str(params.get("run_id") or "").strip()
    session_id = str(params.get("session_id") or "").strip()
    with _GUARD:
        admission = _ADMISSIONS.get(session_id)
    if admission is None and session_id:
        from mino_nexus.loop.scout_record_tasks import restore_admission
        admission = restore_admission(node_id, session_id)
    if admission is None or not run_id or not session_id:
        raise PermissionError("这次运行没有准入")
    if run_id != admission.run_id or session_id != admission.session_id:
        raise PermissionError("session_id 与这次运行不一致")
    if str(node_id or "") != admission.node_id:
        raise PermissionError("调用方不是这台设备所在节点")
    from mino_nexus.casework import run_store
    from mino_nexus.resources.node_registry import get_registry, matches_dispatch_instance
    from mino_nexus.resources.scout_record_store import for_node, TERMINAL
    record = for_node(session_id, node_id)
    if record and record["status"] in TERMINAL:
        raise PermissionError("这次执行已经结束")

    from mino_nexus.platform.identity import execution_user
    with execution_user(admission.owner_user_id):
        if not run_store.task_is_live(run_store.get(run_id)):
            raise PermissionError("这次运行已经结束")
    reg = get_registry()
    node, reason = getattr(reg, "resolve_inflight", reg.resolve)(admission.sn)
    # 实体手机跟随当前接入节点，不比较节点认证账号；虚拟槽位仍按节点归属校验。
    from mino_nexus.contract.execution.device import is_physical_platform
    from mino_nexus.resources.access_scope import is_physical_device

    context = (record or {}).get("context") or {}
    if node is not None and not matches_dispatch_instance(node, context.get("host_instance_id") or admission.host_instance_id,
                                                           context.get("slot_generation", admission.slot_generation)):
        raise PermissionError("slot_callback_instance_replaced")
    node_devices = getattr(node, "devices", None)
    live_dev = node_devices.get(admission.sn) if isinstance(node_devices, dict) else None
    is_virtual = str(getattr(live_dev, "device_kind", "") or "") == "virtual_slot"
    physical = not is_virtual and (is_physical_platform(live_dev.platform) if live_dev else is_physical_device(admission.sn))
    if (node is None or str(node.node_id) != str(node_id or "")
            or (not physical and node.owner_user_id != admission.owner_user_id)):
        raise PermissionError(reason or "设备所在节点已变化")
    return admission


def _call(admission: ScriptAdmission, cap: str, params: dict[str, Any]) -> dict[str, Any]:
    from mino_nexus.contract.ownership import execution_user

    owner = admission.owner_user_id
    if cap in _EVIDENCE_CAPS:
        _write_step(admission, params)
        return {"_summary": "已写入动作"}
    if cap == LEASE_CAP:
        return _lease(admission, params)
    if not owner:
        raise PermissionError("这次运行没有执行账号")
    with execution_user(owner):
        if cap.startswith("asset."):
            from mino_nexus.resources import asset_store
            sess = {"user_id": owner}
            project = admission.project_id
            if cap == "asset.list":
                return asset_store.list_assets(project, sess, kind=params.get("kind", ""),
                    state="ready", attributes=params.get("attributes", {}), limit=params.get("limit", 50))
            if cap == "asset.begin":
                value = dict(params.get("asset") or {})
                source = dict(value.get("source") or {})
                source["node_id"] = admission.node_id
                source.setdefault("task_id", admission.run_id)
                source.setdefault("case_id", admission.case_id)
                source.setdefault("app_id", admission.app_id)
                value["source"] = source
                return asset_store.begin(project, sess, value)
            if cap == "asset.complete":
                return asset_store.complete(project, sess, params.get("asset_id"), params.get("version", 1))
            if cap in {"asset.upload", "asset.download"}:
                return asset_store.ticket(project, sess, params.get("asset_id"), params.get("version", 1), cap.split(".")[1])
        if cap in {"web_auth_get", "web_auth_save", "web_auth_invalidate"}:
            return _web_auth(admission, cap, params)
        if cap == "case.account":
            return _account(admission, params)
        if cap == "case.note":
            return _note(admission, params)
        if cap == "case.step":
            return _step(admission, params)
        if cap == "case.fail":
            return _fail(admission, params)
    raise PermissionError("Nexus 不处理这个回调")


def _web_auth(admission, cap, params):
    from mino_nexus.resources.accounts.lease import leased_account_for_slot, current_lease_is_active
    from mino_nexus.resources import web_auth_snapshots as snapshots
    account = leased_account_for_slot(admission.ctx, params.get("slot", "default"))
    if not account or str(account.get("id") or account.get("account_id")) != params.get("account_id"):
        raise PermissionError("web_auth_account_not_leased")
    if not current_lease_is_active(admission.ctx, params["account_id"]):
        raise PermissionError("resource_account_missing")
    if str(account.get("platform") or admission.platform) != "web":
        raise ValueError("web_auth_platform_invalid")
    s = snapshots.scope(admission.ctx, account)
    expected_lease = {"run_id": admission.run_id, "case_id": admission.case_id, "sn": admission.sn,
                      "slot": str(account.get("slot") or "default")}
    if cap == "web_auth_get":
        return snapshots.get(s, expected_lease=expected_lease)
    if cap == "web_auth_save":
        return snapshots.save(s, params.get("credential"), params.get("ttl_seconds", 3600), expected_lease=expected_lease)
    return snapshots.invalidate(s, params.get("revision"), expected_lease=expected_lease)


def _account(admission: ScriptAdmission, params: dict[str, Any]) -> dict[str, Any]:
    from mino_nexus.resources import account_claim_receipts as receipts
    request_id = params.get("claim_request_id")
    if request_id is None:
        return _account_once(admission, params)
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
        raise ValueError("account_claim_request_id_invalid")
    from mino_nexus.resources import scout_record_store
    record = scout_record_store.for_node(admission.session_id, admission.node_id)
    if not (record or {}).get("context", {}).get("resource_request"):
        raise ValueError("account_claim_durable_admission_required")
    fresh, receipt = receipts.begin(admission.session_id, admission.node_id, admission.run_id,
                                   request_id, params)
    if not fresh:
        from mino_nexus.loop.script_runtime import ScriptAbort
        exc = ScriptAbort("原账号认领不可重放；只读核对原标识", reason_code="account_claim_reconcile_required")
        exc.reason_detail = {"claim_request_id": request_id, "outcome": receipt["outcome"]}
        raise exc
    token = receipts.current.set((admission.session_id, request_id))
    try:
        data = _account_once(admission, params)
        receipts.confirm_existing(admission.session_id, request_id, str(data.get("id") or ""))
        data["claim_receipt"] = receipts.read(admission.session_id, admission.node_id, admission.run_id, request_id)
        return data
    finally:
        receipts.current.reset(token)


def _account_once(admission: ScriptAdmission, params: dict[str, Any]) -> dict[str, Any]:
    from mino_nexus.resources import scout_record_store
    from mino_nexus.resources.resource_claim_tx import _scout_account_claim
    record = scout_record_store.for_node(admission.session_id, admission.node_id)
    request = (record or {}).get("context", {}).get("resource_request")
    if not request:
        return _account_impl(admission, params)
    token = _scout_account_claim.set((admission.session_id, admission.node_id, request["attempt_id"]))
    from mino_nexus.loop.script_runtime import ScriptAbort
    from mino_nexus.resources.accounts.lease import leased_account_for_slot, validate_account_slot
    from mino_nexus.resources.accounts.runtime_wait import selector_capture
    selector = {} if record["context"].get("dynamic_account_requeue") else None
    capture_token = selector_capture.set(selector)
    try:
        return _account_impl(admission, params)
    except ScriptAbort as exc:
        if record["context"].get("dynamic_account_requeue") and exc.reason_code in {
                "resource_account_missing", "resource_account_lease_held", "account_queue_ahead"}:
            slot = validate_account_slot(params.get("slot"))
            declared = admission.case.get("admission_account_slots") or {}
            if (slot not in declared and not (slot == "default" and admission.case.get("admission_account_id"))
                    and not leased_account_for_slot(admission.ctx, slot)
                    and scout_record_store.mark_dynamic_account_wait(admission.session_id, admission.node_id,
                                                                    request["attempt_id"], slot, exc.reason_code, selector)):
                exc.reason_detail = {**(getattr(exc, "reason_detail", {}) or {}), "dynamic_account_retry_candidate": True}
        raise
    finally:
        selector_capture.reset(capture_token)
        _scout_account_claim.reset(token)


def _account_impl(admission: ScriptAdmission, params: dict[str, Any]) -> dict[str, Any]:
    from mino_nexus.loop.script_runtime import ScriptAbort
    from mino_nexus.resources.accounts.lease import (
        account_login_policy,
        lease_scoped_script_account,
        leased_account_for_slot,
        validate_account_slot,
    )
    from mino_nexus.resources.account_data import validate_data_need, record_request
    from mino_nexus.resources.account_data_match import validate_data_requirements, rank_account_data
    from mino_nexus.resources.otp_resolve import resolve_otp

    data_need = validate_data_need(params.get("data_need", ""))
    data_requirements = validate_data_requirements(params.get("data_requirements"))
    try:
        wanted_slot = validate_account_slot(params.get("slot"))
    except ValueError as exc:
        raise ScriptAbort("account_slot_invalid", reason_code="account_slot_invalid") from exc

    explicit = params.get("requirements")
    prefer = params.get("prefer")
    if explicit is not None and (not isinstance(explicit, dict) or any(
            not isinstance(explicit.get(bucket, []), list) for bucket in ("all", "prefer"))):
        raise ValueError("account_requirements_invalid")
    if explicit is not None and set(explicit) - {"all", "prefer"}:
        raise ValueError("account_requirements_invalid")
    if prefer is not None and not isinstance(prefer, list):
        raise ValueError("account_requirements_invalid")

    from mino_nexus.resources.accounts.runtime_wait import selector_capture, selectors_for_retry
    selected_case = dict(admission.case)
    selected_case["_strict_runtime_account"] = selector_capture.get() is not None
    selected_case["_learned_runtime_account"] = selectors_for_retry(admission.case).get(wanted_slot)
    pinned = (selected_case.get("admission_account_slots") or {}).get(wanted_slot)
    if not pinned and wanted_slot == "default":
        pinned = selected_case.get("admission_account_id")
    if pinned:
        current = leased_account_for_slot(admission.ctx, wanted_slot) or {}
        if str(current.get("id") or current.get("account_id") or "") != pinned:
            raise ScriptAbort("原准入账号不可用，不更换账号", reason_code="declared_account_lease_unavailable")
    if pinned and wanted_slot != "default":
        selected_case.pop("account_requirements", None)
    selected_case["data_requirements"] = data_requirements
    if explicit is not None:
        selected_case["account_requirements"] = explicit
    if prefer:
        filters = dict(selected_case.get("account_requirements") or {})
        if not isinstance(filters.get("prefer", []), list):
            raise ValueError("account_requirements_invalid")
        filters["prefer"] = [*(filters.get("prefer") or []), *prefer]
        selected_case["account_requirements"] = filters

    admission.ctx.session_id = admission.session_id
    row, scoped_ctx, err = lease_scoped_script_account(
        admission.ctx,
        selected_case,
        slot=wanted_slot,
        app_id=params.get("app_id"),
        platform=params.get("platform"),
    )
    row = dict(row or {})
    if not str(row.get("id") or row.get("account_id") or "").strip():
        from mino_nexus.resources.resource_claim_tx import claim_failure_detail
        failure = ScriptAbort(err or "这条用例没有租到账号", reason_code=err or "resource_account_missing")
        detail = claim_failure_detail()
        if detail.get("reason_code") == err:
            failure.reason_detail = {key: value for key, value in detail.items() if key != "reason_code"}
        raise failure

    account_app = str(row.get("app_id") or getattr(scoped_ctx, "app_id", "") or admission.app_id).strip()
    project_id = str(getattr(scoped_ctx, "project_id", "") or admission.project_id)
    ranked = rank_account_data(project_id, [row], data_requirements, app_id=account_app)
    if not ranked:
        raise ScriptAbort("租到的账号不属于当前应用", reason_code="account_scope_mismatch")
    row = ranked[0]
    record_request(project_id, str(row.get("id") or row.get("account_id") or ""),
                   run_id=admission.run_id, session_id=admission.session_id, app_id=account_app,
                   case_id=admission.case_id, data_need=data_need)
    otp = str(row.get("otp") or row.get("sms_code") or "").strip()
    if not otp:
        # 账号行没有码时，按该 slot 的 app/env/surface 策略给固定码。
        otp = str(resolve_otp(scoped_ctx, row)[0] or "").strip()
    policy = account_login_policy(scoped_ctx)
    return {
        "_summary": f"已返回 slot={wanted_slot} 的账号",
        "project_id": project_id,
        "slot": wanted_slot,
        "app_id": account_app,
        "platform": str(row.get("platform") or getattr(scoped_ctx, "platform", "") or ""),
        "target_package": str(row.get("target_package") or getattr(scoped_ctx, "target_package", "") or ""),
        "data_matches": row.get("data_matches", []),
        "data_match_count": row.get("data_match_count", 0),
        "id": str(row.get("id") or row.get("account_id") or ""),
        "email": str(row.get("email") or ""),
        "phone": str(row.get("phone") or ""),
        "username": str(row.get("username") or ""),
        "password": str(row.get("password") or ""),
        "otp": otp,
        "ident": str(row.get("ident") or ""),
        "login_policy": policy,
    }


def _login_policy(admission: ScriptAdmission, ctx: Any | None = None) -> dict[str, Any]:
    """把该 slot 的 app/env/surface 生效登录策略交给脚本。"""
    from mino_nexus.resources.accounts.lease import account_login_policy

    return account_login_policy(ctx if ctx is not None else getattr(admission, "ctx", None))


def _step_text(case: dict[str, Any], role: str, number: int) -> str:
    from mino_nexus.contract.step_pointer import build_seq_nodes
    from mino_nexus.loop.script_runtime import _prep_lines

    if role == "prep":
        return str(_prep_lines(case).get(number) or "")
    for node in build_seq_nodes(case):
        if node.n == number:
            return str(node.instruction if role == "do" else node.expected or "")
    return ""


def _step(admission: ScriptAdmission, params: dict[str, Any]) -> dict[str, Any]:
    from mino_nexus.loop.script_runtime import ScriptAbort

    action = str(params.get("action") or "")
    role = str(params.get("role") or "")
    title = params.get("title")
    titled = params.get("number") is None and isinstance(title, str) and bool(title.strip())
    extra: dict[str, Any] = {}
    if titled:
        # 按标题写的步骤没有用例原文可对：n 是本次运行里 enter 的先后序号，enter/leave 配对。
        text = title.strip()[:300]
        extra["title"] = text
        if action == "enter":
            admission.step_seq += 1
            admission.step_open = admission.step_seq
        number = admission.step_open or admission.step_seq
        if action == "leave":
            admission.step_open = 0
    else:
        try:
            number = int(params.get("number"))
        except (TypeError, ValueError) as exc:
            raise ScriptAbort("步骤编号无效", reason_code="script_step_missing") from exc
        text = _step_text(admission.case, role, number)
    writer = admission.writer
    if action == "enter" and writer is not None:
        if hasattr(writer, "set_turn"):
            writer.set_turn(number)
        writer.append("node/enter", {"n": number, "role": role, "text": text, "case_step": number, **extra})
    elif action == "leave" and writer is not None:
        status = "fail" if params.get("failed") else "pass"
        writer.append("node/leave", {"n": number, "role": role, "status": status, "case_step": number, "text": text, **extra})
    elif action not in {"enter", "leave"}:
        raise ScriptAbort("步骤动作无效", reason_code="script_step_missing")
    return {"_summary": text or str(number)}


def _fail(admission: ScriptAdmission, params: dict[str, Any]) -> dict[str, Any]:
    message = str(params.get("message") or "脚本判定失败")[:300]
    if admission.writer is not None:
        admission.writer.append("tool/result", {
            "capability_id": "fail",
            "status": "fail",
            "summary": message,
            "error": message,
            "executor_used": "scout",
            "source": "script_run",
        })
    return {"_summary": message}


def _note(admission: ScriptAdmission, params: dict[str, Any]) -> dict[str, Any]:
    from mino_nexus.core.note_payload import note_payload

    # Scout sends fields in an envelope; older direct case.note calls are flat.
    fields = params.get("fields") if "fields" in params else {
        key: value for key, value in params.items() if key not in {"run_id", "session_id", "text", "op"}}
    note = note_payload(params.get("text", ""), fields)
    body = note["text"]
    payload = {
        "name": "note",
        "summary": body[:300],
        "status": "pass",
        **note["fields"],
        "text": body,
    }
    if admission.writer is not None:
        admission.writer.append("script/note", payload)
    return {"_summary": body[:300]}


def _lease(admission: ScriptAdmission, params: dict[str, Any]) -> dict[str, Any]:
    if params.get("op") == "revalidate":
        return _revalidate_lease(admission, params)
    case_id = str(params.get("case_id") or "").strip()
    if case_id and case_id != admission.case_id:
        raise PermissionError("case_id 与这次运行不一致")
    from mino_nexus.resources.scout_record_store import for_node
    record = for_node(admission.session_id, admission.node_id)
    if record and (record["cancel_requested"] or record["status"] not in {"queued", "running"}):
        raise ValueError("task_cancel_requested" if record["cancel_requested"] else "attempt_completed")
    if admission.local_lease is not None:
        admission.local_lease(verify_epochs=record is None)
    if record:
        from mino_nexus.loop.scout_record_tasks import refresh_resources
        if not refresh_resources(record):
            raise ValueError("resource_lease_lost")
    return {
        "_summary": "这次运行仍占用该节点和设备",
        "occupied": True,
        "sn": admission.sn,
        "node_id": admission.node_id,
    }


def _revalidate_lease(admission: ScriptAdmission, params: dict[str, Any]) -> dict[str, Any]:
    from mino_nexus.casework.execution_resources import revalidate
    from mino_nexus.core.callback_scope import current_connection
    from mino_nexus.platform.identity import execution_user

    binding = current_connection()
    if (not binding or not all(binding.get(key) for key in ("owner_user_id", "node_id",
            "connection_generation", "process_generation")) or binding["node_id"] != admission.node_id):
        raise PermissionError("lease_revalidation_connection_required")
    identity = {
        "task_id": admission.run_id, "session_id": admission.session_id,
        "case_id": admission.case_id, "node_id": binding["node_id"],
        "node_connection_generation": binding["connection_generation"],
    }
    attempt_id = params.get("attempt_id")
    if (any(params.get(key) != value for key, value in identity.items())
            or (params.get("run_id") and params["run_id"] != admission.run_id)
            or not isinstance(attempt_id, str) or not attempt_id or len(attempt_id) > 128
            or ("owner_user_id" in params and params["owner_user_id"] != binding["owner_user_id"])):
        raise PermissionError("lease_revalidation_scope_mismatch")
    with execution_user(admission.owner_user_id):
        epoch_digest = revalidate(owner=admission.owner_user_id, sn=admission.sn,
            task_id=admission.run_id, session_id=admission.session_id, attempt_id=attempt_id,
            case_id=admission.case_id, node_id=admission.node_id, process_generation=binding["process_generation"])
    return {"contract": "script.lease.revalidation.v1", **identity, "attempt_id": attempt_id,
            "owner_user_id": binding["owner_user_id"], "sn": admission.sn, "occupied": True,
            "resource_epoch_digest": epoch_digest}


_HIERARCHY_KEYS = ("resource_id", "text", "content_desc", "class", "role", "clickable", "editable")


def _hierarchy_nodes(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    nodes: list[dict[str, Any]] = []
    for node in raw:
        if not isinstance(node, dict):
            continue
        row: dict[str, Any] = {}
        for key in _HIERARCHY_KEYS:
            value = node.get(key)
            if isinstance(value, bool):
                row[key] = value
            elif isinstance(value, str) and value.strip():
                row[key] = value.strip()[:160]
        bounds = node.get("bounds")
        if isinstance(bounds, (list, tuple)) and len(bounds) == 4 and all(isinstance(n, (int, float)) for n in bounds):
            row["bounds"] = [int(n) for n in bounds]
        labeled = bool(row.get("resource_id") or row.get("text") or row.get("content_desc"))
        if labeled or row.get("clickable") or row.get("editable"):
            nodes.append(row)
        if len(nodes) >= 160:
            break
    return nodes


def _write_step(admission: ScriptAdmission, params: dict[str, Any]) -> None:
    event = params.get("event") if isinstance(params.get("event"), dict) else params
    body = {key: value for key, value in dict(event).items() if key not in {"run_id", "session_id", "image_base64", "image_mime", "event"}}
    image = str(params.get("image_base64") or event.get("image_base64") or "")
    if image and admission.writer is not None:
        mime = str(params.get("image_mime") or event.get("image_mime") or "image/png")
        _store_image(admission, image, mime)
    cap = str(body.get("capability_id") or "script")[:80]
    status = str(body.get("status") or "pass")[:40]
    record = {
        "capability_id": cap,
        "status": status,
        "summary": str(body.get("summary") or "")[:800],
        "error": str(body.get("error") or "")[:800],
        "executor_used": "scout",
        "source": "script_run",
    }
    for key in ("app", "script_sha256", "script_length", "role"):
        value = body.get(key)
        if isinstance(value, (str, int)) and value != "":
            record[key] = value if isinstance(value, int) else value[:80]
    elapsed = body.get("elapsed_ms")
    if isinstance(elapsed, int):
        record["elapsed_ms"] = elapsed
    case_step = body.get("case_step")
    if isinstance(case_step, int) or (isinstance(case_step, str) and case_step.strip()):
        record["case_step"] = case_step if isinstance(case_step, int) else case_step.strip()[:300]
    if cap == "hierarchy":
        nodes = _hierarchy_nodes(body.get("nodes"))
        if nodes:
            record["nodes"] = nodes
        tree = body.get("hierarchy_text")
        if isinstance(tree, str) and tree.strip():
            record["hierarchy_text"] = tree[:8000]
    if admission.writer is not None:
        call = {"capability_id": cap, "params": {}, "source": "script_run"}
        if record.get("app"):
            call["app"] = record["app"]
        admission.writer.append("tool/call", call)
        admission.writer.append("tool/result", record)
    admission.steps.append(record)


def _store_image(admission: ScriptAdmission, encoded: str, mime: str) -> None:
    if len(encoded) > 12_000_000 or admission.writer is None:
        return
    from mino_nexus.loop.observe.agent_stream import make_thumb
    from mino_nexus.loop.observe.screen_store import publish_screen

    thumb = make_thumb(encoded)
    if not thumb:
        return
    session_id = str(getattr(admission.writer, "session_id", "") or admission.session_id)
    ref, _shot_hash = publish_screen(session_id, f"script-{len(admission.steps) + 1}", thumb)
    if not ref:
        return
    admission.writer.append("observe/screen", {
        "mime": "image/jpeg",
        "thumb": ref,
        "source": "script",
        "original_mime": mime,
    })
