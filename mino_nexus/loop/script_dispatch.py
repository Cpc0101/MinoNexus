"""一次运行只触发：告诉持有该设备的 Scout 跑哪条用例、用哪个仓库和提交。

拉取仓库、定位脚本、读 config.yaml、执行都在 Scout，Nexus 不参与脚本仓库的执行，也不逐步决策。
"""
from __future__ import annotations

import time
from typing import Any

from mino_nexus.core import protocol as P
from mino_nexus.core.async_util import run_sync
from mino_nexus.core.log import SLog
from mino_nexus.loop.script_callback import ScriptAdmission, register, unregister

TAG = "ScriptDispatch"


def dispatch_script_case(
    *,
    run_id: str,
    case: dict[str, Any],
    sn: str,
    app_id: str,
    package: str = "",
    provider_id: str = "",
    cancel_check=None,
    case_seq: int = 0,
    platform: str = "",
    project_id: str = "",
    repo: dict[str, str] | None = None,
) -> dict[str, Any]:
    from mino_nexus.contract.ownership import current_user_id
    from mino_nexus.contract.step_pointer import compute_case_wall_budget_sec
    from mino_nexus.records.eventlog.writer import SessionPersistenceError, open_session
    from mino_nexus.runtime.run_context import bind_case_project, build_run_context

    t0 = time.time()
    try:
        capabilities = P.validate_web_capabilities(case.get("web_capabilities", []))
    except ValueError as exc:
        return _outcome(
            "blocked", "Web capability declaration is invalid", t0,
            reason_code=str(exc), failure_stage="admission", started="no",
        )
    effective_platform = str(platform or case.get("platform") or "")
    if effective_platform != "web" and capabilities:
        return _outcome(
            "blocked", "Web capability cannot be used for non-Web case", t0,
            reason_code="web_capability_platform_invalid", failure_stage="admission", started="no",
        )
    case = {**case, "platform": effective_platform, "web_capabilities": capabilities}
    cid = str(case.get("case_id") or "")
    stream_id = str(case.get("report_run_id") or "").strip() or run_id
    ctx = build_run_context(sn, run_id=run_id, app_id=app_id, provider_id=provider_id, target_package=package)
    ctx.session_id = stream_id
    ctx.case_id = cid
    ctx.case_seq = case_seq
    ctx.scout_run_id = stream_id
    project_error = ""
    try:
        bind_case_project(ctx, case)
    except ValueError as exc:
        project_error = str(exc)
    project_id = str(project_id or getattr(ctx, "project_id", "") or case.get("project_id") or "")
    try:
        from mino_nexus.casework import run_store as _rs

        doc = _rs.get(run_id) or {}
        ctx.env_profile = str(doc.get("env_profile") or getattr(ctx, "env_profile", "") or "test")
        target = (doc.get("device_targets") or {}).get(sn) or {}
        ctx.env_surface = str(target.get("target_surface", doc.get("env_surface")) or "")
    except Exception:
        doc = {}
    try:
        from mino_nexus.resources.accounts.lease import restore_leases_for_run

        if not project_error:
            restore_leases_for_run(ctx, run_id)
    except Exception as exc:
        SLog.w(TAG, f"restore lease failed case={cid}: {exc!r}")
    # Persist admission before the short ACK. Long execution belongs to Scout.
    from mino_nexus.resources.node_registry import get_registry
    node, node_reason = get_registry().resolve(sn)
    from mino_nexus.resources.device_admission import bundle_group_for
    pinned_slots = case.get("admission_account_slots") or (
        {"default": case["admission_account_id"]} if case.get("admission_account_id") else {})
    learned = case.get("runtime_account_selectors") or {}
    filters = set(case.get("admission_account_filters") or {}) | set(learned)
    if filters:
        from mino_nexus.resources.resource_claim_tx import _claim
        assignment = (_claim.get() or {}).get("account_slots") or {}
        if (set(assignment) != set(pinned_slots) | filters
                or any(assignment[slot] != aid for slot, aid in pinned_slots.items())):
            return _outcome("blocked", "原准入账号组合未成功恢复", t0,
                            reason_code="declared_account_lease_unavailable", failure_stage="admission", started="no")
        pinned_slots = assignment
        case = {**case, "admission_account_slots": assignment}
    if pinned_slots or bundle_group_for(doc, sn):
        from mino_nexus.resources.accounts.lease import leased_account_for_slot
        if node is None or getattr(node, "record_api_version", 0) != 1 or project_error:
            return _outcome("blocked", "组合资源准入需要原节点的持久执行合同", t0,
                            reason_code="declared_account_needs_durable_scout", failure_stage="admission", started="no")
        for slot, expected in pinned_slots.items():
            account = leased_account_for_slot(ctx, slot) or {}
            if str(account.get("id") or account.get("account_id") or "") != expected:
                return _outcome("blocked", "原准入账号未成功恢复", t0,
                                reason_code="declared_account_lease_unavailable", failure_stage="admission", started="no")
    if (node is not None and (doc.get("execution_policy") or {}).get("phase_budgets")
            and not P.supports_flow_feature(getattr(node, "runtime_capabilities", None), "phase_budgets")):
        return _outcome("blocked", "目标 Scout 不支持阶段预算，未开始执行", t0,
                        reason_code="flow_phase_budgets_runtime_required", failure_stage="admission", started="no")
    if node is not None:
        holder_error = _asset_holder_error(project_id, node, case.get("inputs") or {})
        if holder_error:
            return _outcome("blocked", "文件在发布它的本机 Scout 上，当前节点没有这份库", t0,
                            reason_code=holder_error, failure_stage="admission", started="no")
        from mino_nexus.core.api_contract import runtime_error as api_runtime_error
        runtime_error = (api_runtime_error(node, sn) if effective_platform == "api" else "") or _asset_runtime_capability_error(node, case.get("inputs") or {}) or _web_runtime_capability_error(node, effective_platform, capabilities)
        if runtime_error:
            return _outcome(
                "blocked",
                "目标 Scout 不支持当前测试执行合同",
                t0,
                reason_code=runtime_error,
                failure_stage="admission",
                started="no",
            )
    if doc.get("execution_kind") == "native":
        from mino_nexus.casework.script_workspace import public_url
        from mino_nexus.loop.scout_record_tasks import _supports_admission_feature
        if (project_error or not _supports_admission_feature(node, "native_playwright_ts_v1")
                or node.record_api_version != 1 or public_url((repo or {}).get("url")) != doc["execution_selection"]["native_repo"]):
            return _outcome("blocked", "原生节点或仓库不匹配", t0, reason_code="native_target_changed",
                            failure_stage="admission", started="no")
    if node is not None and doc.get('execution_kind') != 'debug':
        if not any(r.get('id') == 'case.execution' and r.get('contract_version') == 1 for r in (getattr(node, 'runtime_capabilities', None) or []) if isinstance(r, dict)):
            return _outcome('blocked', '目标 Scout 缺执行证据硬门禁', t0, reason_code='case_execution_runtime_required', failure_stage='admission', started='no')
        if case.get('execution_contract') or doc.get('execution_kind') == 'native':
            from mino_nexus.casework.execution_contracts import verify_environment
            try:
                verify_environment(doc)
            except ValueError as exc:
                return _outcome('blocked', str(exc), t0, reason_code='execution_environment_changed', failure_stage='admission', started='no')
    if doc.get("debug_origin"):
        from mino_nexus.loop.debug_cases import _call
        try:
            from mino_nexus.resources.scout_transport_owner import target_owner

            features = _call(node, "debug.capabilities", {"owner_user_id": target_owner(
                sn, effective_platform, str(doc["owner_user_id"]), node)}) if node else {}
            if features.get("formal_origin_verification") is not True:
                raise ValueError("debug_origin_verification_required")
        except (ValueError, OSError):
            return _outcome("blocked", "目标 Scout 尚不支持调试版本核对", t0, reason_code="debug_origin_verification_required", failure_stage="admission", started="no")
    if doc.get("execution_kind") == "debug" and (node is None or node.node_id != doc.get("debug_node_id") or node.record_api_version != 1):
        return _outcome("blocked", "本机调试节点不可用", t0, reason_code="debug_local_node_mismatch", failure_stage="admission", started="no")
    if not project_error and node is not None and node.record_api_version == 1:
        from mino_nexus.loop.scout_record_tasks import dispatch
        return dispatch(run_id=run_id, case=case, sn=sn, app_id=app_id, package=package,
                        provider_id=provider_id, platform=effective_platform, project_id=project_id,
                        repo=repo or {}, doc=doc, ctx=ctx, node=node)
    try:
        writer = open_session(
            session_id=stream_id,
            run_id=run_id,
            case_id=cid,
            app_id=app_id,
            provider_id=provider_id,
            sn=sn,
            sop_id="run-case-script",
            extra={
                "goal": str(case.get("name") or cid),
                "execution_kind": "script_run",
                "project_id": project_id,
                "platform": effective_platform,
            },
        )
    except SessionPersistenceError as exc:
        return _outcome("blocked", str(exc), t0, reason_code=exc.reason_code, failure_stage=exc.failure_stage, started="no")

    data_summary = {}
    status, summary, reason_code, failure_stage, started = "fail", "", "", "", "no"
    steps: list[dict[str, Any]] = []
    try:
        if cancel_check and cancel_check():
            status, summary, reason_code = "cancelled", "任务已取消", "task_cancelled"
        elif project_error:
            status, summary, reason_code = "fail", project_error[:240], "project_scope_invalid"
        else:
            from mino_nexus.casework.script_workspace import public_url

            repo_url = public_url((repo or {}).get("url") or "")
            if not repo_url.strip():
                status, summary, reason_code = "fail", "项目还没有配置用例脚本仓库", "script_repo_missing"
            else:
                if node is None or getattr(node, "send", None) is None:
                    status, summary, reason_code = "fail", (node_reason or "节点不在线")[:240], "node_offline"
                else:
                    from mino_nexus.resources.scout_transport_owner import target_owner

                    payload = P.load_script_run(P.dump_script_run(P.ScriptRun(
                        run_id=run_id,
                        session_id=stream_id,
                        case_id=cid,
                        sn=sn,
                        platform=effective_platform,
                        # Scout 记录绑定节点认证账号；实体手机跨账号时线路用它。
                        owner_user_id=target_owner(
                            sn, effective_platform,
                            str(current_user_id() or doc.get("plugin_user_id") or ""), node),
                        repo_url=repo_url,
                        branch=str((repo or {}).get("branch") or ""),
                        revision=str(doc.get("revision") or ""),
                        script_path=str(case.get("script_path") or ""),
                        inputs=case.get("inputs") or {},
                        source_context=doc.get("source_context") or {},
                        web_capabilities=capabilities,
                        expected_build=str(case.get("expected_build") or doc.get("expected_build") or ""),
                        execution_contract=case.get("execution_contract") or {}, phase_budgets=(doc.get("execution_policy") or {}).get("phase_budgets") or {},
                    )))
                    body = P.dump_script_run(payload)
                    from mino_nexus.casework.execution_resources import local_lease_guard, require_dispatch_lease
                    admission = ScriptAdmission(
                        run_id=run_id,
                        session_id=stream_id,
                        case_id=cid,
                        sn=sn,
                        node_id=str(node.node_id),
                        host_instance_id=getattr(node, "host_instance_id", ""),
                        slot_generation=getattr(node, "slot_generation", None),
                        project_id=project_id,
                        app_id=app_id,
                        provider_id=str(provider_id or ""),
                        owner_user_id=str(current_user_id() or doc.get("plugin_user_id") or ""),
                        platform=effective_platform,
                        case=case,
                        ctx=ctx,
                        writer=writer,
                        local_lease=local_lease_guard(),
                    )
                    register(admission)
                    budget = max(30.0, float(compute_case_wall_budget_sec(case) or 30))
                    request = P.Execute(
                        run_id=run_id,
                        step_idx=-1,
                        sn=sn,
                        capability_id=P.SCRIPT_RUN_CAPABILITY,
                        platform=effective_platform,
                        params=body,
                        timeout_sec=budget,
                        executor_order=[],
                        device_hint={**_device_hint(
                            node, sn, effective_platform,
                            str(getattr(ctx, "env_profile", "") or ""),
                            app_id, project_id=project_id,
                        ), "package": package, "surface": ctx.env_surface},
                    )
                    require_dispatch_lease(run_id, sn)
                    started = "yes"
                    result = run_sync(node.send(P.MsgType.EXECUTE, request, timeout=budget), timeout=budget + 1.0)
                    steps = list(admission.steps)
                    if result is None:
                        status, summary, reason_code, failure_stage = "fail", "节点没有返回脚本结果", "script_no_result", "run"
                    else:
                        result_data = getattr(result, "data", None) or {}
                        data_summary = P.validate_data_summary(result_data)
                        data_summary.update({key: result_data[key] for key in ("run_purpose", "assertions", "source_coverage", "source_hash", "contract_hash", "source_text_hash", "case_body_started", "execution_evidence", "started_at", "finished_at") if key in result_data})
                        if "test_report" in result_data:
                            from mino_nexus.contract.business_report import normalize_test_report
                            data_summary["test_report"] = normalize_test_report(result_data["test_report"])
                        raw_status = getattr(getattr(result, "status", None), "value", None) or getattr(result, "status", "")
                        status = _map_status(str((result_data.get("script_run") or {}).get("state") or raw_status))
                        summary = str(getattr(result, "summary", "") or getattr(result, "error", "") or "")[:240]
                        reason_code = "" if status == "pass" else str((result_data.get("execution") or {}).get("reason_code") or getattr(result, "error", "") or "")[:80]
                        failure_stage = "" if status == "pass" else "run"
                        if status != "pass" and not summary:
                            summary = "脚本执行失败"
    except Exception as exc:
        summary = f"{type(exc).__name__}: {exc}"[:240] or "执行异常"
        reason_code = "script_dispatch_error"
        failure_stage = "run"
        SLog.e(TAG, f"script dispatch failed run={run_id} case={cid}: {summary}")
    finally:
        unregister(run_id, stream_id)
        try:
            from mino_nexus.casework.run_write_safety import protected

            if protected(run_id, sn=sn):
                status, summary, reason_code, failure_stage = (
                    "blocked", "写动作结果未核验，设备与账号资源仍隔离", "write_outcome_unknown", "run",
                )
        except Exception:
            pass
        try:
            writer.close(status=status, summary=(summary or status)[:240], step_count=len(steps), reason_code=reason_code)
        except Exception as exc:
            SLog.w(TAG, f"close session failed case={cid}: {exc!r}")
    return _outcome(
        status, summary or status, t0,
        reason_code=reason_code, failure_stage=failure_stage, started=started, steps=steps,
        isolated=status == "blocked" and reason_code != "data_missing", data_summary=data_summary,
    )


def _device_hint(node: Any, sn: str, platform: str, env: str, app_id: str,
                project_id: str = "") -> dict[str, Any]:
    """Scout 读仓库里的 config.yaml；Nexus 只给环境、应用 id/key 和设备标识。"""
    hint: dict[str, Any] = {"env": env, "app_id": str(app_id or "")}
    try:
        from mino_nexus.resources import repo_apps

        app_key = repo_apps.key_for_app(project_id, app_id)
        if app_key:
            hint["app_key"] = app_key
    except Exception:
        pass
    dev = getattr(node, "devices", {}).get(sn)
    if platform == "android":
        serial = ((getattr(dev, "channels", None) or {}).get("serial") or "") if dev is not None else ""
        hint["adb_serial"] = serial or sn
        if dev is not None and getattr(dev, "model", ""):
            hint["model"] = dev.model
    elif platform == "ios":
        hint["udid"] = sn
    return hint


def _web_runtime_capability_error(node: Any, platform: str, requested: list[str]) -> str:
    """Require a Scout contract that actually enforces ScriptRun.web_capabilities."""
    if platform != "web":
        return ""
    rows = getattr(node, "runtime_capabilities", None)
    if not isinstance(rows, list):
        return "web_runtime_capability_required"
    declared = [
        row for row in rows
        if isinstance(row, dict)
        and row.get("id") == "web.capabilities"
    ]
    if len(declared) != 1:
        return "web_runtime_capability_required"
    row = declared[0]
    if not (
        row.get("executor") == "playwright"
        and row.get("platform") == "web"
        and type(row.get("contract_version")) is int
        and row.get("contract_version") == 1
    ):
        return "web_runtime_capability_required"
    features = row.get("features")
    if not P.supports_features(features, ()):
        return "web_runtime_capability_required"
    if (not P.supports_features(features, P.WEB_CAPABILITIES_V1_REQUIRED)
            or not set(requested).issubset(P.WEB_CAPABILITIES_V1_REQUIRED)):
        return "web_runtime_capability_unsupported"
    return ""


def _map_status(value: str) -> str:
    text = str(value or "").lower()
    if text in {"pass", "passed", "ok", "success"}:
        return "pass"
    if text in {"cancelled", "canceled"}:
        return "cancelled"
    if text == "blocked":
        return "blocked"
    if text == "declined":
        return "declined"
    if text in {"skipped", "skip"}:
        return "skipped"
    return "fail"


def list_requirement_scripts(
    *,
    sn: str,
    platform: str,
    repo_url: str,
    branch: str,
    revision: str,
    requirement_id: str,
    run_id: str,
) -> list[dict[str, str]]:
    """让持有设备的 Scout 列出 tests/<需求ID> 下的脚本。Nexus 不克隆仓库。"""
    from mino_nexus.resources.node_registry import get_registry

    node, reason = get_registry().resolve(sn)
    if node is None or getattr(node, "send", None) is None:
        raise ValueError((reason or "节点不在线，无法列出需求下的脚本")[:240])
    timeout = 200.0
    request = P.Execute(
        run_id=run_id,
        step_idx=-1,
        sn=sn,
        capability_id="script.list",
        platform=str(platform or ""),
        params={
            "repo_url": repo_url,
            "branch": branch,
            "revision": revision,
            "requirement_id": requirement_id,
        },
        timeout_sec=timeout,
        executor_order=[],
    )
    result = run_sync(node.send(P.MsgType.EXECUTE, request, timeout=timeout), timeout=timeout + 1.0)
    if result is None:
        raise ValueError("节点没有返回需求目录")
    raw_status = getattr(getattr(result, "status", None), "value", None) or getattr(result, "status", "")
    if str(raw_status).lower() != "pass":
        summary = str(getattr(result, "summary", "") or getattr(result, "error", "") or "列出脚本失败")
        raise ValueError(summary[:240])
    data = dict(getattr(result, "data", None) or {})
    extra = getattr(result, "extra", None)
    if isinstance(extra, dict):
        data = {**extra, **data}
    block = data.get("script_list") if isinstance(data.get("script_list"), dict) else {}
    rows = block.get("cases") if isinstance(block.get("cases"), list) else []
    if block.get("revision") != revision:
        raise ValueError("script_listing_revision_mismatch")
    found: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        cid = str(row.get("case_id") or "").strip()
        path = str(row.get("script_path") or "").strip()
        if cid and path:
            found.append({"case_id": cid, "script_path": path})
    return found


def _outcome(
    status: str,
    summary: str,
    t0: float,
    *,
    reason_code: str = "",
    failure_stage: str = "",
    started: str = "no",
    steps: list[dict[str, Any]] | None = None,
    isolated: bool = False,
    data_summary: dict | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "summary": summary[:240],
        "steps": list(steps or []),
        **(data_summary or {}),
        "elapsed_ms": int((time.time() - t0) * 1000),
        "reason_code": reason_code,
        "failure_stage": failure_stage,
        "case_step": 0,
        "execution_started": started,
        "resource_isolated": bool(isolated),
    }


def _asset_runtime_capability_error(node: Any, inputs: dict) -> str:
    def needs_asset(value):
        if isinstance(value, dict):
            return bool(value.get("asset_id")) or any(needs_asset(v) for v in value.values())
        return isinstance(value, list) and any(needs_asset(v) for v in value)
    if not needs_asset(inputs):
        return ""
    capabilities = getattr(node, "runtime_capabilities", None) or []
    matches = [c for c in capabilities if isinstance(c, dict) and c.get("id") == "asset.transfer"]
    if len(matches) != 1 or type(matches[0].get("contract_version")) is not int or matches[0]["contract_version"] != 1:
        return "asset_runtime_capability_required"
    features = matches[0].get("features")
    if not isinstance(features, list) or any(not isinstance(f, str) for f in features) or not {"fetch", "sha256", "local_library"} <= set(features):
        return "asset_runtime_capability_required"
    return ""


def _asset_holder_error(project_id, node, inputs):
    refs = []

    def walk(value):
        if isinstance(value, dict):
            if value.get("asset_id"):
                refs.append(value)
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(inputs)
    if not refs or node is None:
        return ""
    from mino_nexus.resources.asset_store import holder_node_id
    for ref in refs:
        holder = holder_node_id(project_id, ref.get("asset_id"), ref.get("version", 1))
        if holder and holder != str(node.node_id):
            return "asset_not_on_this_scout"
    return ""


def resolve_script_revision(*, sn, platform, repo_url, branch, revision='', run_id=''):
    import re
    if re.fullmatch(r'[0-9a-fA-F]{40}|[0-9a-fA-F]{64}', revision):
        return revision.lower()
    from mino_nexus.resources.node_registry import get_registry
    node, reason = get_registry().resolve(sn)
    if node is None or node.send is None:
        raise ValueError(reason or 'script_revision_node_unavailable')
    request = P.Execute(run_id=run_id, step_idx=-1, sn=sn, platform=platform, capability_id='script.resolve',
        params={'repo_url': repo_url, 'branch': branch, 'revision': revision}, timeout_sec=200)
    response = run_sync(node.send(P.MsgType.EXECUTE, request, timeout=200), timeout=201.0)
    if response is None or response.status != P.EventStatus.PASS:
        raise ValueError('formal_script_revision_unresolved')
    data = dict(response.data or {})
    extra = response.extra or {}
    if isinstance(extra.get('data'), dict):
        data = {**extra['data'], **data}
    sha = str(data.get('script_revision') or '')
    if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', sha):
        raise ValueError('formal_script_revision_unresolved')
    return sha
