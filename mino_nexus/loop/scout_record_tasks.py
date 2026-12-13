"""Durable Scout admissions. Transport acknowledgement never means test success."""
from __future__ import annotations

import time
from typing import Any

from mino_nexus.core import protocol as P
from mino_nexus.core.async_util import run_sync
from mino_nexus.core.log import SLog
from mino_nexus.platform.identity import execution_user, require_user_id
from mino_nexus.resources import scout_record_store as records, scout_receipt_verification as receipt_check
from mino_nexus.resources.scout_transport_owner import (
    is_physical_record, normalize_incoming, wire_owner,
)


def _owner_or_physical(node: Any, row: dict[str, Any]) -> bool:
    """实体手机跟随接入节点；Web/桌面仍要求节点认证账号一致。"""
    if str(getattr(node, "owner_user_id", "") or "") == str(row.get("owner_user_id") or ""):
        return True
    return is_physical_record(row, node)


def _supports_capacity_deferral(node: Any) -> bool:
    return _supports_admission_feature(node, P.SCRIPT_ADMISSION_KEY)


def _supports_admission_feature(node: Any, feature: str) -> bool:
    return any(isinstance(cap, dict) and cap.get("id") == "case.execution"
               and cap.get("contract_version") == 1 and isinstance(cap.get("features"), list)
               and feature in cap["features"]
               for cap in (getattr(node, "runtime_capabilities", None) or []))


def native_blocker(node, platform, sn, revision, lock):
    if node is None:
        return "设备未连接或节点暂停接单"
    mobile = platform == "ios"
    feature = "native_appium_ios_v1" if mobile else "native_playwright_ts_v1"
    if not _supports_admission_feature(node, feature) or node.record_api_version != 1:
        return "节点未提供对应的原生执行能力"
    if mobile and not _supports_admission_feature(node, P.native_ios_slot(sn)):
        return "未绑定本机 Appium 端口"
    if (mobile or _supports_admission_feature(node, "native_pins_v1")) and not _supports_admission_feature(
            node, P.native_pin(revision, lock)):
        return "节点未安装该版本的依赖"
    return ""


def project(row: dict[str, Any]) -> bool:
    """Project only the last durable summary; evidence remains on the original node."""
    from mino_nexus.casework import run_store
    with execution_user(row["owner_user_id"]), run_store.locked():
        latest = records.get(row["session_id"])
        return _project(latest or row)


def _project(row: dict[str, Any]) -> bool:
    from mino_nexus.casework import run_store
    if records.manually_closed(row):
        return False  # The exact case was already projected in the review transaction.
    summary = row.get("summary") or {}
    with execution_user(row["owner_user_id"]):
        doc = run_store.get(row["task_id"])
        if not doc:
            return False
        from mino_nexus.casework.dynamic_account_requeue import settle
        decision = settle(row)
        if decision == "requeued":
            return True  # The old session remains readable but cannot project onto its successor.
        doc = run_store.get(row["task_id"]) or doc
        closed = not run_store.task_is_live(doc)
        if closed and (not doc.get("finished_at") or row["status"] not in records.TERMINAL):
            return False
        fields = {key: summary[key] for key in (
            "execution_kind", "debug_state", "workspace_hash", "debug_origin_matched",
            "session_state", "session_age_ms", "command", "active_command",
            "summary", "reason_code", "failure_stage", "elapsed_ms", "execution_started",
            "started_at", "finished_at", "sealed", "last_event_seq", "run_purpose", "revision",
            "assertions", "source_coverage", "source_hash", "contract_hash", "source_text_hash", "case_body_started", "execution_evidence", "resource_isolated", "test_report", "phases", "data_outputs", "data_missing", "tested_build", "accepted_differences",
        ) if key in summary}
        resolution = row.get("context", {}).get("resource_resolution")
        if resolution:
            fields.update(resource_isolated=False, resource_resolution=resolution)
        elif (row["context"].get("receipt_verification") or {}).get("quarantine_retained"):
            fields["resource_isolated"] = True
        if row["context"].get("execution_deadline_at"):
            fields["attempt_deadline_at"] = row["context"]["execution_deadline_at"]
        if row["context"].get("host_instance_id"):
            fields["host_instance_id"] = row["context"]["host_instance_id"]
        if row["context"].get("image_digest"):
            fields["image_digest"] = row["context"]["image_digest"]
        fields.update(session_id=row["session_id"], attempt_id=row["attempt_id"],
                      scout_admission_wait=_receipt_wait(row) or {},
                      record_node_id=row["node_id"], record_source="scout",
                      detail_availability=summary.get("detail_availability", "pending"),
                      status_sync_at=row["updated_at"], summary_version=row["summary_version"],
                      status=row["status"])
        if decision == "isolated":
            fields.update(resource_isolated=(resolution or {}).get("state") != "released",
                          reason_code="dynamic_account_write_unconfirmed",
                          execution_started="unknown", summary="动态账号不可用，外部写入或原停止证据未核验，保留隔离")
        if closed:
            run_store.refresh_scout_case(row, **fields)
            from mino_nexus.loop.scout_resource_resolution import settle_terminal_task
            settle_terminal_task(row["task_id"], row["owner_user_id"])
            return True
        if fields.get("resource_isolated") and decision != "isolated":
            # Isolation flags a possibly-committed business write. Once Scout's sealed
            # stop proof lands, the worker is gone and only the business baseline stays
            # pending; keeping the ledger "isolated" would strand device and account
            # leases on a task no recovery path can ever settle.
            stopped = bool(summary.get("sealed")) and records.stop_evidence_confirmed(row)
            entry = {
                "state": "settled" if stopped else "isolated", "sn": row["sn"],
                "reason_code": "write_outcome_unknown",
                "stop_confirmed": stopped,
                "attempt_id": row["attempt_id"],
                "case_id": str(row.get("case_id") or ""),
                "execution_unit_id": str((row.get("payload") or {}).get("execution_unit_id") or ""),
                "record_ref": {"task_id": row["task_id"], "session_id": row["session_id"],
                               "attempt_id": row["attempt_id"], "node_id": row["node_id"]},
            }
            if stopped:
                entry["recovery"] = {
                    "source": "scout_record", "business_baseline_pending": True,
                    "proof": {"contract": "write_stop.v1", "stop_confirmed": True,
                              "action_ref": None, "sn": row["sn"]},
                }
            with run_store.locked():
                guarded = run_store.get(row["task_id"])
                from mino_nexus.casework.run_write_safety import merge
                guarded["write_safety"] = merge(guarded, {
                    "write_safety": {"scout:" + row["attempt_id"]: entry}})
                if stopped:
                    guarded["business_baseline_pending"] = True
                run_store.put(guarded)
        latest = run_store.patch_case(row["task_id"], row["case_id"], target_sn=row["sn"],
                                     execution_unit_id=str(row.get("payload", {}).get("execution_unit_id") or ""), **fields)
        if row["status"] in records.TERMINAL:
            if records.settle_resources(row):
                run_store.notify_resource_change()
            cases = latest.get("cases") or []
            if cases and all(case.get("status") in records.TERMINAL for case in cases):
                status = "cancelled" if latest.get("cancel_requested") else (
                    "done")
                finished = run_store.finish(row["task_id"], status=status, release=False,
                    terminal_records_confirmed=all(
                        item["status"] in records.TERMINAL and item["summary"].get("sealed") is True
                        for item in records.for_task(row["task_id"])))
                if not run_store.task_is_live(finished):
                    from mino_nexus.loop.scout_resource_resolution import settle_terminal_task
                    settle_terminal_task(row["task_id"], row["owner_user_id"])
                    from mino_nexus.loop.observe.agent_stream import emit_testing_task
                    from mino_nexus.loop.observe.persist_run_finish import persist_run_finish
                    persist_run_finish(finished)
                    emit_testing_task({"event": "task_finished", "run_id": row["task_id"],
                                       "task_id": row["task_id"], "status": finished["status"],
                                       "app_id": finished.get("app_id") or ""})
        return True


def receive(node_id: str, incoming: dict[str, Any], *, verified_lookup=False) -> dict[str, Any]:
    row = records.for_node(str(incoming.get("session_id") or ""), node_id)
    if row is not None:
        from mino_nexus.resources.access_scope import node_owner_id

        # Scout 记录绑定的是节点认证账号；实体手机的本地记录仍属于使用者。
        incoming = normalize_incoming(row, incoming, node_owner_id(node_id))
    row = records.receive(node_id, incoming, verified_lookup=verified_lookup)
    if records.manually_closed(row) or incoming["summary_version"] < row["summary_version"]:
        return row  # A stale outbox item must not clear a newer rollback diagnosis.
    try:
        from mino_nexus.assistant.task_sheet_results import capture_debug
        capture_debug(row["owner_user_id"], row["task_id"], row.get("summary") or {})
    except Exception:
        SLog.e("ScoutRecords", f"debug sheet receipt pending task={row['task_id']}")
    try:
        project(row)
    except Exception as exc:
        from mino_nexus.loop.scout_resource_resolution import request_projection_repair
        request_projection_repair()
        # The index is committed; its ACK is independent of retryable projection.
        SLog.e("ScoutRecords", f"projection pending node={node_id} session={row['session_id']} "
               f"attempt={row['attempt_id']} version={row['summary_version']}: {type(exc).__name__}")
    return row


def restore_admission(node_id: str, session_id: str):
    from mino_nexus.loop.script_callback import ScriptAdmission, register
    from mino_nexus.runtime.run_context import build_run_context
    row = records.for_node(session_id, node_id)
    if not row or row["status"] in records.TERMINAL:
        return None
    data, payload = row["context"], row["payload"]
    with execution_user(row["owner_user_id"]):
        ctx = build_run_context(row["sn"], inflight=True, run_id=row["task_id"], app_id=data.get("app_id", ""),
                                provider_id=data.get("provider_id", ""), target_package=data.get("package", ""))
        ctx.session_id, ctx.case_id, ctx.scout_run_id = session_id, row["case_id"], session_id
        ctx.project_id, ctx.env_profile = data.get("project_id", ""), data.get("env_profile", "test")
        ctx.env_surface = str(data.get("env_surface") or "")
        if "env_surface" not in data:
            # Older admissions can recover the selected channel from their owner's task.
            from mino_nexus.casework import run_store
            doc = run_store.get(row["task_id"]) or {}
            target = (doc.get("device_targets") or {}).get(row["sn"]) or {}
            ctx.env_surface = str(target.get("target_surface", doc.get("env_surface")) or "")
        from mino_nexus.resources.accounts.lease import restore_leases_for_run
        _, restore_error = restore_leases_for_run(ctx, row["task_id"])
        if restore_error and restore_error != "本 run 无活跃租约":
            from mino_nexus.loop.script_runtime import ScriptAbort
            raise ScriptAbort(restore_error, reason_code=restore_error)
        admission = ScriptAdmission(run_id=row["task_id"], session_id=session_id, case_id=row["case_id"],
            sn=row["sn"], node_id=node_id, owner_user_id=row["owner_user_id"], ctx=ctx, writer=None,
            project_id=data.get("project_id", ""), app_id=data.get("app_id", ""),
            provider_id=data.get("provider_id", ""), platform=payload.get("platform", ""),
            case=data.get("case") or {})
        register(admission)
        return admission


def dispatch(*, run_id, case, sn, app_id, package, provider_id, platform, project_id, repo, doc, ctx, node):
    from mino_nexus.casework.script_workspace import public_url
    from mino_nexus.contract.step_pointer import compute_case_wall_budget_sec
    from mino_nexus.loop.script_dispatch import _device_hint
    from mino_nexus.loop.script_callback import ScriptAdmission, register, unregister
    from mino_nexus.casework import run_store
    if doc.get("execution_kind") == "debug" and (run_store.cancel_requested(run_id) or not run_store.task_is_live(run_store.get(run_id))):
        return {"status": "cancelled", "reason_code": "task_cancelled", "execution_started": "no", "summary": "调试会话开始前已结束", "run_purpose": "authoring"}
    sid = str(case.get("report_run_id") or run_id)
    from mino_nexus.resources.device_admission import bundle_group_for, dynamic_account_capable
    group = bundle_group_for(doc, sn)
    dynamic_requeue = bool(((doc.get("resource_queue") or {}).get(group) or {}).get("dynamic_account_requeue"))
    if dynamic_requeue and not dynamic_account_capable(node):
        return {"status": "blocked", "reason_code": "scout_dynamic_account_contract_unavailable",
                "execution_started": "no", "summary": "原 Scout 未声明动态账号写安全合同"}
    retry = case.get("dynamic_account_retry") or {}
    if retry and (not dynamic_requeue or retry.get("node_id") != node.node_id
                  or not P.valid_record_store_id(retry.get(P.SCRIPT_STORE_KEY))):
        return {"status": "blocked", "reason_code": "dynamic_account_retry_scope_changed",
                "execution_started": "no", "summary": "原 Scout 或记录库范围已改变，未重新派发"}
    admission_deadline = case.get("scout_admission_deadline_at") or 0
    if admission_deadline and not _supports_admission_feature(node, P.SCRIPT_STORE_FEATURE):
        return {"status": "blocked", "reason_code": "scout_admission_contract_unavailable",
                "execution_started": "no", "summary": "原 Scout 未声明记录库准入合同"}
    budget = max(1.0, min(86400.0, float(compute_case_wall_budget_sec(case) or 600)))
    if case.get("attempt_deadline_at"):
        budget = max(1.0, min(budget, float(case["attempt_deadline_at"]) - time.time()))
    payload = P.dump_script_run(P.load_script_run(P.dump_script_run(P.ScriptRun(
        task_id=run_id, run_id=run_id, session_id=sid, attempt_id=sid,
        execution_unit_id=str(case.get("execution_unit_id") or ""), matrix_variant_id=str(case.get("matrix_variant_id") or ""),
        testing_owner_user_id=require_user_id(), owner_user_id=require_user_id(), case_id=str(case.get("case_id") or ""), sn=sn,
        platform=platform, repo_url=public_url(repo.get("url") or ""), branch=repo.get("branch") or "",
        revision=retry.get("revision") or doc.get("revision") or "", script_path=case.get("script_path") or "",
        execution_kind=doc.get("execution_kind", "case"), workspace=doc.get("workspace", ""),
        debug_origin=doc.get("debug_origin") or {},
        execution_timeout_sec=budget, inputs=case.get("inputs") or {}, source_context=doc.get("source_context") or {},
        web_capabilities=case.get("web_capabilities", []),
        expected_build=str(case.get("expected_build") or doc.get("expected_build") or ""),
        execution_contract=case.get("execution_contract") or {}, phase_budgets=(doc.get("execution_policy") or {}).get("phase_budgets") or {}))))
    from mino_nexus.resources.resource_claim_tx import _claim
    resource_request = dict(_claim.get() or {})
    if retry and resource_request.get("scout_session_id") != sid:
        return {"status": "blocked", "reason_code": "dynamic_account_retry_claim_mismatch",
                "execution_started": "no", "summary": "原重排队尝试没有匹配的本地认领，未派发"}
    baseline_pg = str(getattr(node, "scout_process_generation", "") or "")
    host_inst = str(getattr(node, "host_instance_id", "") or "")
    img_digest = str(getattr(node, "image_digest", "") or "")
    context = {
        "resource_request": resource_request,
        "device_kind": getattr((getattr(node, "devices", {}) or {}).get(sn), "device_kind", ""),
        "slot_generation": getattr(node, "slot_generation", 0),
        "quality_binding": {key: value for key, value in (doc.get('quality_binding') or {}).items() if key != 'case_revisions'},
        "quality_case_revision": case.get('quality_case_revision') or {},
        "app_id": app_id, "project_id": project_id, "package": package,
        "provider_id": provider_id, "env_profile": ctx.env_profile, "env_surface": ctx.env_surface,
        "attempt_deadline_at": case.get("attempt_deadline_at") or 0,
        **({"baseline_process_generation": baseline_pg} if baseline_pg else {}),
        **({"host_instance_id": host_inst} if host_inst else {}),
        **({"image_digest": img_digest} if img_digest else {}),
        **({"dynamic_account_requeue": True} if dynamic_requeue else {}),
        **({P.SCRIPT_STORE_KEY: retry[P.SCRIPT_STORE_KEY], "dynamic_predecessor": retry["previous_session_id"]} if retry else {}),
        **({"scout_admission_deadline_at": admission_deadline, "scoped_store": True,
            "hard_batch_deadline_at": ((doc.get("execution_policy") or {}).get("batch_deadline_at") or 0)
            if (doc.get("execution_policy") or {}).get("run_wall_budget_sec") else 0}
           if admission_deadline or dynamic_requeue else {}),
        "case": {key: case[key] for key in ("case_id", "account_requirements", "account_template_id", "template_id",
                                           "admission_account_id", "admission_account_slots", "runtime_account_selectors") if key in case},
        "device_hint": {**_device_hint(node, sn, platform, ctx.env_profile, app_id, project_id), "package": package, "surface": ctx.env_surface,
                        **({P.SCRIPT_ADMISSION_KEY: True} if platform == "web" and doc.get("execution_kind") != "debug"
                           and "resource_queue" in doc and _supports_capacity_deferral(node) else {}),
                        **({"app_key": doc["debug_app_key"]} if doc.get("execution_kind") == "debug" else {})},
    }
    with run_store.locked():
        if run_store.cancel_requested(run_id) or not run_store.task_is_live(run_store.get(run_id)):
            return {"status": "cancelled", "reason_code": "task_cancelled",
                    "execution_started": "no", "summary": "任务在派发前已取消"}
        row = records.register(node_id=node.node_id, payload=payload, context=context)
    from mino_nexus.casework.execution_resources import local_lease_guard
    register(ScriptAdmission(run_id=run_id, session_id=sid, case_id=row["case_id"], sn=sn,
        node_id=node.node_id, owner_user_id=row["owner_user_id"], ctx=ctx, writer=None,
        project_id=project_id, app_id=app_id, provider_id=provider_id, platform=platform, case=case,
        local_lease=local_lease_guard()))
    try:
        project(row)
        return wait_attempt(row)
    finally:
        unregister(run_id, sid)


def _request(row, node, cap, params):
    from mino_nexus.core.execution_pulse import require_current
    require_current()
    if cap == P.SCRIPT_SUBMIT_CAPABILITY:
        from mino_nexus.casework.execution_resources import require_dispatch_lease
        require_dispatch_lease(row["task_id"], row["sn"])
    payload = row["payload"]
    owner = wire_owner(row, node)
    if owner != str(params.get("owner_user_id") or ""):
        # 不改本地记录和不可变载荷，只在这次线路请求上换 owner。
        params = {**params, "owner_user_id": owner}
    hint = dict(row["context"].get("device_hint") or {})
    store_id = row["context"].get(P.SCRIPT_STORE_KEY)
    if store_id and cap == P.SCRIPT_SUBMIT_CAPABILITY:
        hint[P.SCRIPT_STORE_KEY] = store_id
    elif store_id:
        params = {**params, P.SCRIPT_STORE_KEY: store_id}
    timeout = 15.0
    verification = receipt_check.active(row["context"])
    if cap == "record.status" and verification.get("state") == "verifying":
        timeout = max(0.1, min(timeout, verification["deadline_at"] - time.time()))
    request = P.Execute(run_id=payload["run_id"], step_idx=-1, sn=row["sn"],
                        capability_id=cap, platform=payload.get("platform", ""), params=params,
                        timeout_sec=timeout, executor_order=[], device_hint=hint)
    return run_sync(node.send(P.MsgType.EXECUTE, request, timeout=timeout), timeout=timeout + 1.0)


def _pending_attempt(row):
    from mino_nexus.resources.run_reconciliation import schedule
    schedule(row["task_id"])
    return {"execution_pending": True, "resources_owned_by_exit": True,
            "session_id": row["session_id"], "attempt_id": row["attempt_id"]}


def _attempt_result(row):
    if records.manually_closed(row):
        return {"status": "blocked", "reason_code": "record_manually_closed",
                "summary": "原接单回执缺失，已人工收口；未重发", "failure_stage": "receipt_verification",
                "steps": [], "resources_owned_by_exit": True}
    if row["status"] not in records.TERMINAL:
        return _pending_attempt(row)
    try:
        project(row)
    except Exception as exc:
        from mino_nexus.loop.scout_resource_resolution import request_projection_repair
        request_projection_repair()
        SLog.w("ScoutRecords", f"terminal projection retry session={row['session_id']} "
               f"version={row['summary_version']}: {type(exc).__name__}")
        return _pending_attempt(row)
    current = records.get(row["session_id"]) or row
    decision = (current["context"].get("dynamic_account_resolution") or {}).get("state")
    if decision == "requeued":
        return {"resource_requeued": True, "resources_owned_by_exit": True}
    if decision == "isolated":
        return {**row["summary"], "status": "blocked", "steps": [], "resource_isolated": True,
                "reason_code": "dynamic_account_write_unconfirmed", "execution_started": "unknown",
                "summary": "动态账号不可用，外部写入或原停止证据未核验，保留隔离",
                "resources_owned_by_exit": True}
    return {**row["summary"], "status": row["status"], "steps": []}


def wait_attempt(row: dict[str, Any]) -> dict[str, Any]:
    """One reconciliation pulse; a pending receipt retains ownership, not a thread."""
    row = records.get(row["session_id"]) or row
    if row["status"] not in records.TERMINAL and not records.manually_closed(row):
        _reconcile_once(row)
    return _attempt_result(records.get(row["session_id"]) or row)


def _reconcile_once(row):
    from mino_nexus.casework import run_store
    from mino_nexus.resources.node_registry import get_registry, matches_dispatch_instance, new_work_blocker
    if receipt_check.active(row["context"]):
        if receipt_check.note(row):
            row = records.get(row["session_id"]) or row
        _project_capacity_wait(row, "record_history_unconfirmed")
    if run_store.cancel_requested(row["task_id"]) and not row["cancel_requested"]:
        records.request_cancel(row["task_id"])
        row = records.get(row["session_id"]) or row
    if not refresh_resources(row) and not row["cancel_requested"]:
        records.request_cancel(row["task_id"])
        row = records.get(row["session_id"]) or row
    deferred_capable = (row["context"].get("device_hint") or {}).get(P.SCRIPT_ADMISSION_KEY) is True
    admission_fenced = deferred_capable or row["context"].get("dynamic_account_requeue")
    deadline = row["context"].get("scout_admission_deadline_at") or row["context"].get("attempt_deadline_at") or 0
    expired_before_ack = bool(admission_fenced and deadline and time.time() >= deadline and not row["summary_version"])
    cancelling = row["cancel_requested"] or expired_before_ack
    node = get_registry().get_node(row["node_id"])
    try:
        if node and node.alive and node.send and _owner_or_physical(node, row):
            scope = {key: row[key] for key in ("task_id", "session_id", "attempt_id", "owner_user_id")}
            wire_scope = {**scope, "owner_user_id": wire_owner(row, node)}
            if row["context"].get("scoped_store") and not _supports_admission_feature(node, P.SCRIPT_STORE_FEATURE):
                _project_capacity_wait(row, "scout_store_contract_unavailable")
                return
            if row["context"].get("scoped_store") and not row["context"].get(P.SCRIPT_STORE_KEY):
                binding = _request(row, node, "record.admission_scope", scope)
                identity = getattr(binding, "data", None)
                if (getattr(binding, "status", None) != P.EventStatus.PASS or not isinstance(identity, dict)
                        or not all(identity.get(k) == v for k, v in wire_scope.items())
                        or not P.valid_record_store_id(identity.get(P.SCRIPT_STORE_KEY))):
                    raise ValueError("record_store_binding_unconfirmed")
                row = records.bind_admission_store(row["session_id"], identity[P.SCRIPT_STORE_KEY])
            store_id = row["context"].get(P.SCRIPT_STORE_KEY)
            sent_unconfirmed = bool(store_id and (
                (row["context"].get("submission_fence") or {}).get("outstanding") is not False))
            verifying = bool(receipt_check.active(row["context"]))
            cancel_rpc = not verifying and cancelling and (not sent_unconfirmed or row["summary_version"])
            can_fence_absence = not store_id or not sent_unconfirmed and not row["summary_version"]
            cancel_scope = ({**scope, P.SCRIPT_ADMISSION_KEY: True}
                            if admission_fenced and cancel_rpc and can_fence_absence else scope)
            verified_lookup = not cancel_rpc
            try:
                result = _request(row, node, "record.cancel" if cancel_rpc else "record.status", cancel_scope)
            except (TimeoutError, ConnectionError, OSError):
                if ((not row["context"].get("scoped_store")
                     and row["context"].get("legacy_never_submitted") is not True)
                        or verified_lookup and store_id and (sent_unconfirmed or row["summary_version"])):
                    _observe_receipt_gap(row, "record_verification_unreachable")
                raise
            error = str(getattr(result, "error", "") or "")
            data = getattr(result, "data", None)
            scoped_absence = (store_id and getattr(result, "status", None) == P.EventStatus.PASS
                              and P.script_admission_matches(data, "not_accepted", wire_scope)
                              and data.get(P.SCRIPT_STORE_KEY) == store_id)
            if (not row["context"].get("scoped_store")
                    and row["context"].get("legacy_never_submitted") is not True) and (
                    result is None or getattr(result, "status", None) != P.EventStatus.PASS or
                    P.script_admission_matches(data, "not_accepted", wire_scope)):
                _observe_receipt_gap(row, "record_history_unconfirmed")
                return
            if error == "record_store_changed":
                _observe_receipt_gap(row, error)
            elif store_id and (sent_unconfirmed or row["summary_version"]) and (result is None or error == "record_unavailable"):
                _observe_receipt_gap(row, "record_verification_unreachable")
            if store_id and (scoped_absence or error == "record_not_found"):
                if row["summary_version"]:
                    _observe_receipt_gap(row, "record_store_rollback")
                elif sent_unconfirmed:
                    _observe_receipt_gap(row, "record_history_unconfirmed")
            send_generation = None
            if (not verifying and not row["summary_version"] and not sent_unconfirmed
                    and (scoped_absence or not store_id and error == "record_not_found")):
                if cancelling and not admission_fenced:
                    row = records.reject_unstarted(row["session_id"], "task_cancelled", status="cancelled")
                    return
                if not cancelling and (new_work_blocker(node)
                        or not matches_dispatch_instance(node, row["context"].get("host_instance_id"), row["context"].get("slot_generation"))):
                    _project_capacity_wait(row, "waiting_for_original_scout")
                    return
                if (not cancelling and not run_store.cancel_requested(row["task_id"])
                        and not (admission_fenced and deadline and time.time() >= deadline)
                        and (not deferred_capable or _supports_capacity_deferral(node))):
                    if row["context"].get("dynamic_predecessor") and not _predecessor_confirmed(row, node, store_id):
                        _project_capacity_wait(row, "record_history_unconfirmed")
                        return
                    from mino_nexus.casework.execution_resources import require_dispatch_lease
                    require_dispatch_lease(row["task_id"], row["sn"])
                    send_generation = (records.begin_scoped_submission(row["session_id"], store_id) if store_id
                                       else records.begin_legacy_submission(row["session_id"]))
                    if send_generation is not None:
                        verified_lookup = False
                        result = _request(row, node, P.SCRIPT_SUBMIT_CAPABILITY, row["payload"])
                if result is not None and getattr(result, "status", None) == P.EventStatus.FAIL:
                    code = str(getattr(result, "error", "") or "script_admission_rejected")
                    if not store_id and send_generation is not None:
                        _observe_receipt_gap(row, "record_history_unconfirmed")
                        return
                    if not admission_fenced and code not in {"record_submission_conflict", "record_unavailable"}:
                        row = records.reject_unstarted(row["session_id"], code)
                        return
            data = getattr(result, "data", None)
            if admission_fenced and getattr(result, "status", None) == P.EventStatus.PASS:
                bound_reply = not store_id or isinstance(data, dict) and data.get(P.SCRIPT_STORE_KEY) == store_id
                if (bound_reply and can_fence_absence and send_generation is None
                        and P.script_admission_matches(data, "cancelled_before_accept", wire_scope)):
                    row = records.reject_unstarted(row["session_id"],
                        ("scout_admission_deadline_exceeded" if row["context"].get("scoped_store") else "attempt_deadline_exceeded")
                        if expired_before_ack and not row["cancel_requested"] else "task_cancelled",
                        status="blocked" if expired_before_ack and not row["cancel_requested"] else "cancelled",
                        admission_receipt=data)
                    return
                if (bound_reply and not cancelling and not row["summary_version"]
                        and P.script_admission_matches(data, "deferred", wire_scope)):
                    if send_generation is not None:
                        if store_id:
                            records.acknowledge_scoped_deferral(row["session_id"], send_generation)
                        else:
                            records.acknowledge_legacy_deferral(row["session_id"], send_generation)
                    if not store_id or send_generation is not None:
                        _project_capacity_wait(row, data["reason_code"])
            if isinstance(data, dict) and data.get("summary_version"):
                version = data["summary_version"]
                if (store_id and data.get(P.SCRIPT_STORE_KEY) == store_id
                        and type(version) is int and version < row["summary_version"]
                        and all(data.get(key) == value for key, value in wire_scope.items())):
                    _observe_receipt_gap(row, "record_store_rollback")
                else:
                    row = receive(row["node_id"], data, verified_lookup=verified_lookup)
    except Exception as exc:
        SLog.w("ScoutRecords", f"record reconciliation pending session={row['session_id']}: {type(exc).__name__}")


def _predecessor_confirmed(row, node, store_id):
    old = records.get(row["context"]["dynamic_predecessor"])
    if (not old or old["task_id"] != row["task_id"] or old["node_id"] != row["node_id"]
            or old["context"].get(P.SCRIPT_STORE_KEY) != store_id
            or (old["context"].get("dynamic_account_resolution") or {}).get("state") != "requeued"):
        return False
    scope = {key: old[key] for key in ("task_id", "session_id", "attempt_id", "owner_user_id")}
    result = _request(old, node, "record.status", scope)
    data = getattr(result, "data", None)
    return (getattr(result, "status", None) == P.EventStatus.PASS and isinstance(data, dict)
            and all(data.get(key) == value for key, value in {**scope, "owner_user_id": wire_owner(old, node)}.items())
            and data.get(P.SCRIPT_STORE_KEY) == store_id and data.get("sealed") is True
            and type(data.get("summary_version")) is int and data["summary_version"] >= old["summary_version"]
            and data.get("execution_stopped") is True
            and data.get("dynamic_account_proof") == old["summary"].get("dynamic_account_proof"))


def _observe_receipt_gap(row, reason):
    receipt_check.note(row, reason=reason)
    current = records.get(row["session_id"]) or row
    if current["summary_version"] == row["summary_version"] and current["updated_at"] == row["updated_at"]:
        _project_capacity_wait(current, reason)


def _receipt_wait(row):
    incident = receipt_check.active(row.get("context"))
    if not incident:
        return None
    return {"reason_code": receipt_check.TIMEOUT if incident["state"] == "timed_out" else incident["reason"],
            "execution_started": "unknown", "verification_reason": incident["reason"],
            "verification_state": incident["state"], "verification_started_at": incident["started_at"],
            "verification_deadline_at": incident["deadline_at"],
            "attempt_id": row["attempt_id"], "session_id": row["session_id"], "node_id": row["node_id"]}


def _project_capacity_wait(row, reason):
    from mino_nexus.casework import run_store
    unknown = reason in {"record_store_changed", "scout_store_contract_unavailable", "record_store_rollback", "record_history_unconfirmed",
                         "record_verification_unreachable"}
    with run_store.locked():
        current = records.get(row["session_id"]) or row
        if current["status"] in records.TERMINAL:
            return
        wait = _receipt_wait(current)
        if wait is None and (current["context"].get("receipt_verification") or {}).get("state") == "confirmed":
            if unknown and reason != "scout_store_contract_unavailable":
                return  # A concurrently restored receipt won over an earlier absence.
        wait = wait or {"reason_code": reason, "execution_started": "unknown" if unknown else "no"}
        doc = run_store.get(row["task_id"]) or {}
        unit = str(row["payload"].get("execution_unit_id") or "")
        case = next((case for case in doc.get("cases") or [] if case.get("execution_unit_id") == unit), None)
        if (case is not None and (case.get("report_run_id") or case.get("session_id")) in (None, "", row["session_id"])
                and case.get("scout_admission_wait") != wait):
            run_store.patch_case(row["task_id"], row["case_id"], target_sn=row["sn"],
                                 execution_unit_id=unit, scout_admission_wait=wait)


def refresh_resources(row: dict[str, Any]) -> bool:
    """Resume only the original durable resource epoch; never reacquire another one."""
    request = row["context"].get("resource_request") or {}
    if not request or row["status"] in records.TERMINAL:
        return True
    from mino_nexus.casework.execution_resources import renew
    with execution_user(row["owner_user_id"]):
        return renew(request)
