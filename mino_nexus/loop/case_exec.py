"""按任务文档逐条执行用例。任务的创建和落库在 case_runner。"""
from __future__ import annotations
from mino_nexus.platform.identity import user_thread, require_user_id
from mino_nexus.casework.job_owner import owned_job


from contextlib import ExitStack
from contextvars import copy_context
import threading
from typing import Any

from mino_nexus.casework import run_store
from mino_nexus.core.log import SLog
from mino_nexus.core.execution_pulse import ExecutionYield, active as pulse_active, require_current, yield_wait
from mino_nexus.loop.observe.agent_stream import emit_testing_task
from mino_nexus.loop.web.web_env import release_devices_for_run
from mino_nexus.loop.observe.persist_run_finish import persist_run_finish

TAG = "CaseRunner"
_GROUP_HELPERS = threading.BoundedSemaphore(12)
_WEB_HELPERS = threading.BoundedSemaphore(64)


def _try_helper(slots, target, *, name, args=()):
    if not slots.acquire(blocking=False):
        return None

    def work():
        try:
            target(*args)
        finally:
            slots.release()

    try:
        worker = user_thread(target=work, daemon=True, name=name)
        worker.start()
    except RuntimeError:
        slots.release()
        return None
    except Exception:
        slots.release()
        raise
    return worker


def _worker_failure(exc: Exception) -> str:
    from mino_nexus.core.sqlite_failure import failure_coordinates

    coordinates = failure_coordinates(exc)
    if coordinates:
        return coordinates + " " + type(exc).__name__
    return type(exc).__name__ + ": " + str(exc)[:200]


def _task_still_running(run_id: str) -> bool:
    require_current()
    doc = run_store.get(run_id)
    return run_store.task_is_live(doc)


def _split_cases_for_workers(cases: list[Any], workers: int) -> list[list[Any]]:
    """Split work round-robin so each worker gets a stable share of variants."""
    if not cases:
        return []
    count = max(1, min(int(workers or 1), len(cases)))
    return [cases[index::count] for index in range(count)]


def _web_workers_for(run_id: str, sn: str, cases: list[dict], doc: dict) -> int:
    """Use the lanes actually reserved by this run, never more than its cases."""
    if not sn or not cases:
        return 1
    platform = str((doc.get("platforms_by_sn") or {}).get(sn) or doc.get("platform") or "")
    if platform != "web":
        return 1
    from mino_nexus.resources.device_admission import reserved_web_lanes_for_run
    try:
        lanes = reserved_web_lanes_for_run(run_id, sn)
    except Exception:
        return 1
    return max(1, min(int(lanes or 0), len(cases),
                      int((doc.get("execution_policy") or {}).get("max_parallelism") or 64)))


def _case_groups_for_run(
    run_id: str,
    cases: list[dict],
    doc: dict,
    worker_sns: list[str],
) -> list[tuple[str, list[dict]]]:
    """Group cases into worker batches; every case lands in exactly one batch.

    Web SNs are split into the lanes this run actually reserved. A case with no
    ``sn`` runs on the head target, matching ``_run_case_list``'s fallback, so it
    can never be dropped from the batch.
    """
    head_sn = str(doc.get("sn") or "").strip()

    def _case_sn(item: dict[str, Any]) -> str:
        return str(item.get("sn") or "").strip() or head_sn

    groups: list[tuple[str, list[dict]]] = []
    pending: dict[str, list[tuple[int, dict]]] = {}
    for index, case in enumerate(cases):
        pending.setdefault(_case_sn(case), []).append((index, case))
    for sn in worker_sns:
        subset = pending.pop(sn, [])
        if not subset:
            continue
        chunk_cases = [case for _, case in subset]
        chunks = _split_cases_for_workers(chunk_cases, _web_workers_for(run_id, sn, chunk_cases, doc))
        for chunk_index, chunk in enumerate(chunks):
            groups.append((f"{sn}-{chunk_index}", chunk))
    leftover = [case for _, case in sorted(
        (pair for pairs in pending.values() for pair in pairs), key=lambda pair: pair[0])]
    if leftover:
        chunks = _split_cases_for_workers(leftover, _web_workers_for(run_id, head_sn, leftover, doc))
        for chunk_index, chunk in enumerate(chunks):
            groups.append((f"{head_sn or 'all'}-rest-{chunk_index}", chunk))
    return groups


def _case_trace_fields(run_id: str, case: dict[str, Any]) -> dict[str, Any]:
    """日志用真实 session_id。耗时只在有起止时间时给出，不用 0 充数。"""
    from datetime import datetime

    from mino_nexus.records.eventlog.store import get_meta, resolve_session_id

    cid = str(case.get("case_id") or "")
    sid = str(case.get("report_run_id") or "").strip() or run_store.report_run_id(
        run_id, cid, sn=str(case.get("sn") or ""), coverage=str(case.get("coverage") or "")
    )
    from mino_nexus.resources.scout_record_store import get as get_record
    record = get_record(sid)
    if record:
        return {"session_id": sid, "attempt_id": record["attempt_id"], "record_source": "scout",
                "record_node_id": record["node_id"], "status_sync_at": record["updated_at"],
                "detail_availability": record["summary"].get("detail_availability", "pending")}
    resolved = resolve_session_id(sid, case_id=cid) or resolve_session_id(run_id, case_id=cid)
    meta = get_meta(resolved) if resolved else None
    if not meta:
        return {}
    out: dict[str, Any] = {"session_id": str(meta.get("session_id") or resolved)}
    start = str(meta.get("started_at") or "")
    end = str(meta.get("finished_at") or "")
    if start and end:
        try:
            a = datetime.fromisoformat(start)
            b = datetime.fromisoformat(end)
            ms = int((b - a).total_seconds() * 1000)
            if ms >= 0:
                out["duration_ms"] = ms
        except ValueError:
            pass
    return out


def _record_case_preflight_fail(
    *,
    run_id: str,
    case: dict[str, Any],
    reason: str,
    app_id: str,
    sn: str,
    provider_id: str = "",
    reason_code: str = "",
    reason_detail: dict | None = None,
    status: str = "blocked",
) -> None:
    """开跑前失败（租约/拒跑）也落 session，避免 Studio Session Log 404。"""
    from mino_nexus.records.eventlog.writer import open_session

    cid = str(case.get("case_id") or "")
    stream_id = str(case.get("report_run_id") or "").strip() or run_store.report_run_id(
        run_id, cid, sn=str(case.get("sn") or ""), coverage=str(case.get("coverage") or "")
    )
    summary = str(reason or "开跑前检查未通过")[:240]
    try:
        writer = open_session(
            session_id=stream_id,
            run_id=run_id,
            case_id=cid,
            app_id=str(app_id or ""),
            provider_id=str(provider_id or ""),
            sn=str(sn or ""),
            sop_id="run-case",
            extra={"goal": str(case.get("name") or cid), "preflight": True},
        )
        block = {"reason": summary, "reason_code": reason_code, "execution_started": "no"}
        if reason_detail:
            block["reason_detail"] = reason_detail
        writer.append("preflight/block", block)
        # close 必须带 reason_code：不带的话 session/end 里 reason_code 是空串，
        # 事后只能看到 status=fail + "unclassified"，查不出是准入失败
        # （cr-1dd866f93044 的 case-5c5bf758/ed07139f/bc49fd61）。
        writer.close(status=status, summary=summary, step_count=0, reason_code=reason_code)
    except Exception as exc:
        SLog.w(TAG, f"preflight session log failed {stream_id}: {exc!r}")


def _await_declared_account(doc, case, request, target):
    from mino_nexus.core.database import session_scope
    from mino_nexus.resources.accounts.admission import WAIT_REASONS, account_gate, claim_predeclared
    from mino_nexus.resources.run_budget import remaining
    from mino_nexus.resources.device_admission import bundle_group_for

    group = bundle_group_for(doc, request["sn"])
    if group:
        from mino_nexus.casework.bundle_resources import wait_turn
        return wait_turn(doc, group, case, request, target)

    rid, sn, unit = doc["run_id"], request["sn"], case["execution_unit_id"]
    waiting = case.get("account_admission_wait") or ""
    while not run_store.task_cancelled(rid):
        fresh = run_store.get(rid) or {}
        if (fresh.get("execution_policy") or {}).get("run_wall_budget_sec") and remaining(fresh) == 0:
            return False, "batch_deadline_exceeded"
        with session_scope() as db:
            reason = account_gate(db, fresh, case)
        if not reason:
            if waiting:
                run_store.resume_account_execution_budget(rid)
            ok, failure = claim_predeclared(fresh, case, request, target)
            if ok:
                return True, ""
            with session_scope() as db:
                reason = account_gate(db, fresh, case)
            if not reason and failure in {"resource_account_lease_held", "account_slot_scope_mismatch"}:
                reason = "account_occupied"
            reason = reason or failure
        if reason not in WAIT_REASONS:
            return False, reason
        if waiting != reason:
            run_store.patch_case(rid, case["case_id"], target_sn=sn, execution_unit_id=unit,
                                 account_admission_wait=reason)
            waiting = reason
        yield_wait()
        run_store.wait_resource_change()
    return False, "task_cancelled"


def _unit_attempts(run_id, cases):
    for sequence, original in enumerate(cases):
        case = original
        while True:
            yield sequence, case
            doc = run_store.get(run_id) or {}
            newer = next((item for item in doc.get("cases") or []
                          if item.get("execution_unit_id") == case.get("execution_unit_id")), {})
            if (not run_store.task_is_live(doc) or not newer.get("dynamic_account_retry")
                    or newer.get("report_run_id") == case.get("report_run_id")):
                break
            case = newer


def _run_case_list(
    *,
    run_id: str,
    package: str,
    playbook: dict,
    provider_id: str,
    cases: list[dict[str, Any]],
    doc: dict[str, Any],
    worker_checkpoint: dict | None = None,
) -> dict[str, Any] | None:
    with ExitStack() as admission_scope:
        return _run_case_list_owned(run_id=run_id, package=package, playbook=playbook, provider_id=provider_id,
                                    cases=cases, doc=doc, worker_checkpoint=worker_checkpoint,
                                    admission_scope=admission_scope)


def _run_case_list_owned(*, run_id, package, playbook, provider_id, cases, doc, worker_checkpoint, admission_scope):
    from mino_nexus.loop.device_run_continuity import (
        continuity_blockers,
        get_sn_state,
        update_after_case,
    )

    env_brief = str(doc.get("env_brief") or "")
    continuity_by_sn: dict = {}
    lease_admitted = False
    for case_seq, case in _unit_attempts(run_id, cases):
        doc = run_store.get(run_id) or doc
        if case.get("status") not in {None, "pending", "queued", "running"}:
            continue
        if not _task_still_running(run_id):
            break
        from mino_nexus.resources.scout_record_store import get as get_record
        record = get_record(str(case.get("report_run_id") or ""))
        if record:
            from mino_nexus.loop.scout_record_tasks import wait_attempt
            outcome = wait_attempt(record)
            if outcome.get("execution_pending"):
                return outcome
            from mino_nexus.resources.device_admission import bundle_group_for
            group = bundle_group_for(doc, case.get("sn") or doc.get("sn"))
            if group:
                from mino_nexus.casework.bundle_resources import release_turn
                release_turn(run_id, group, case["execution_unit_id"])
            continue
        if case.get("status") == "queued":
            sn = str(case.get("sn") or doc.get("sn") or "")
            unit = str(case.get("execution_unit_id") or "")
            reason = "durable_scout_record_missing"
            with run_store.locked():
                latest = run_store.get(run_id)
                if run_store.task_is_live(latest):
                    latest.setdefault("write_safety", {})["missing-record:" + unit] = {
                        "state": "isolated", "sn": sn, "case_id": case["case_id"], "execution_unit_id": unit,
                        "attempt_id": case.get("attempt_id") or "", "reason_code": reason, "stop_confirmed": False,
                    }
                    run_store.put(latest)
                    run_store.patch_case(run_id, case["case_id"], target_sn=sn, execution_unit_id=unit,
                                         status="blocked", execution_started="unknown", resource_isolated=True,
                                         reason_code=reason, summary="原 Scout 索引缺失，未重发，保留资源隔离")
            continue
        if run_store.cancel_requested(run_id):
            run_store.patch_case(run_id, str(case.get("case_id") or ""), target_sn=str(case.get("sn") or ""),
                                 status="cancelled", reason_code="task_cancelled", execution_started="no", execution_unit_id=str(case.get("execution_unit_id") or ""))
            continue
        case_sn = str(case.get("sn") or doc.get("sn") or "")
        # Web lanes are independent browser units. An unsettled write fences only
        # the attempt that produced it; other lanes keep running instead of the
        # whole run stalling behind one unknown action. Shared physical devices
        # stay SN-wide because they have a single console state.
        from mino_nexus.records.write_state import blocking_actions, case_attempt_scopes
        from mino_nexus.contract.execution.device import is_web_slot
        platform = str((doc.get("platforms_by_sn") or {}).get(case_sn) or doc.get("platform") or "")
        current = run_store.get(run_id) or doc
        blockers = blocking_actions(
            current, sn=case_sn,
            case_id=str(case.get("case_id") or ""),
            execution_unit_id=str(case.get("execution_unit_id") or ""),
            web=is_web_slot(case_sn, platform),
            attempt_scopes=case_attempt_scopes(current))
        if blockers:
            run_store.patch_case(run_id, str(case.get("case_id") or ""),
                target_sn=str(case.get("sn") or ""), status="blocked",
                summary="前序动作停止未确认，本条未执行；设备与账号资源仍隔离",
                reason_code="resource_isolated", execution_started="no", resource_isolated=True,
                execution_unit_id=str(case.get("execution_unit_id") or ""))
            continue
        if not lease_admitted:
            from mino_nexus.casework.execution_resources import lease_dispatch_slot
            admission_scope.enter_context(lease_dispatch_slot())
            lease_admitted = True
        if worker_checkpoint:
            from mino_nexus.casework.worker_checkpoint import allow_dispatch
            if not allow_dispatch(run_id, worker_checkpoint, units=[case['execution_unit_id']]):
                return None
        cid = str(case.get("case_id") or "")
        sn = str(case.get("sn") or doc.get("sn") or "")
        from mino_nexus.contract.execution.task_target import for_device
        target = for_device(doc, sn)
        package, platform = target["package"], target["platform"]
        from mino_nexus.platform.llm import dispatch_log
        dispatch_log.bind(task_id=run_id, case_id=cid, case_step_index=0,
                          session_id=str(case.get("report_run_id") or run_store.report_run_id(run_id, cid, sn=sn, coverage=str(case.get("coverage") or ""))))
        def mark_running():
            run_store.patch_case(run_id, cid, target_sn=sn, status="running",
                                 execution_unit_id=str(case.get("execution_unit_id") or ""), account_admission_wait="")
            emit_testing_task({"event": "case_running", "run_id": run_id, "case_id": cid,
                               "sn": sn, "app_id": str(doc.get("app_id") or "")})
        from mino_nexus.resources.device_admission import bundle_group_for
        bundle_group = bundle_group_for(doc, sn)
        pinned = bool(bundle_group or case.get("admission_account_id"))
        if not pinned:
            mark_running()
        from mino_nexus.runtime.session_gate import ensure_case_scene

        scene = ensure_case_scene(case)
        from mino_nexus.resources import project_store as ps
        from mino_nexus.resources.case_resource_claim import (
            ensure_resource_key_on_case,
            preflight_device_app_gap,
        )
        from mino_nexus.resources.resource_preflight import run_start_resource_blockers

        app_id = str(doc.get("app_id") or "")
        project_id = ""
        if app_id:
            try:
                project_id = str(ps.require_app(app_id).get("project_id") or "")
            except KeyError:
                project_id = ""
        env_doc = ps.project_env(project_id) if project_id else None
        try:
            ensure_resource_key_on_case(
                case,
                env_doc=env_doc,
                env=str(doc.get("env_profile") or "test"),
                package=str(package or ""),
            )
        except ValueError as exc:
            reason = str(exc)[:240]
            _record_case_preflight_fail(
                run_id=run_id, case=case, reason=reason, app_id=app_id, sn=sn,
                provider_id=str(doc.get("provider_id") or ""), reason_code=reason.split(":", 1)[0],
            )
            run_store.patch_case(run_id, cid, target_sn=sn, status="blocked", execution_started="no", failure_stage="admission", summary=reason, error=reason, **_case_trace_fields(run_id, case), execution_unit_id=str(case.get("execution_unit_id") or ""))
            emit_testing_task({"event": "case_finished", "run_id": run_id, "task_id": run_id, "case_id": cid, "status": "blocked", "app_id": app_id})
            continue
        rk = case.get("resource_key") if isinstance(case.get("resource_key"), dict) else None
        merged_scene = scene
        sn_state = get_sn_state(continuity_by_sn, sn)
        cont_block = continuity_blockers(
            sn_state,
            precondition=str(case.get("precondition") or ""),
        )
        if cont_block:
            reason = cont_block[0]
            _record_case_preflight_fail(
                run_id=run_id,
                case=case,
                reason=reason,
                app_id=app_id,
                sn=sn,
                provider_id=str(doc.get("provider_id") or ""),
            )
            run_store.patch_case(run_id, cid, target_sn=sn, status="blocked", execution_started="no", failure_stage="admission", summary=reason, error=reason, **_case_trace_fields(run_id, case), execution_unit_id=str(case.get("execution_unit_id") or ""))
            emit_testing_task({
                "event": "case_finished",
                "run_id": run_id,
                "task_id": run_id,
                "case_id": cid,
                "status": "blocked",
                "app_id": app_id,
            })
            continue
        try:
            blockers = run_start_resource_blockers(
                rk,
                scene=merged_scene,
                precondition=str(case.get("precondition") or ""),
                sn=sn,
                package_id=str(package or ""),
            )
        except ValueError as exc:
            blockers = [str(exc)]
        if blockers:
            reason = blockers[0]
            _record_case_preflight_fail(
                run_id=run_id,
                case=case,
                reason=reason,
                app_id=app_id,
                sn=sn,
                provider_id=str(doc.get("provider_id") or ""),
            )
            run_store.patch_case(run_id, cid, target_sn=sn, status="blocked", execution_started="no", failure_stage="admission", summary=reason, error=reason, **_case_trace_fields(run_id, case), execution_unit_id=str(case.get("execution_unit_id") or ""))
            emit_testing_task({
                "event": "case_finished",
                "run_id": run_id,
                "task_id": run_id,
                "case_id": cid,
                "status": "blocked",
                "app_id": app_id,
            })
            continue
        gaps = preflight_device_app_gap(rk, sn=sn, package_id=str(package or ""))
        if gaps:

            SLog.i("CaseRunner", f"resource preflight case={cid} " + "; ".join(gaps[:3]))
        from mino_nexus.resources.device_resource_lease import (
            release_device_lease,
        )
        from mino_nexus.casework.execution_resources import admission, claim_without_account, heartbeat, release as release_bundle
        device_held = False
        resource_attempt: dict = {}
        result = None
        repo: dict = {}
        try:
            from mino_nexus.casework.script_workspace import get_repo
            from mino_nexus.resources.accounts.lease import ensure_case_account_lease

            repo = get_repo(project_id) if project_id and doc.get("execution_kind") != "debug" else {}
            with admission(doc, case, project_id=project_id, package=package, platform=platform) as resource_attempt:
                if pinned:
                    ok, lease_err = _await_declared_account(doc, case, resource_attempt, target)
                    if ok:
                        mark_running()
                    elif lease_err == "task_cancelled":
                        continue
                else:
                    ok, lease_err = (True, "") if case.get("script_path") else ensure_case_account_lease(
                        run_id, app_id=app_id, env_profile=str(doc.get("env_profile") or "test"),
                        platform=platform, target_package=package, case=case, scene=scene,
                        plugin_user_id=str(doc.get("plugin_user_id") or ""))
                if ok and not resource_attempt["claimed"]:
                    ok = claim_without_account()
                    lease_err = resource_attempt.get("reason") or "" if not ok else ""
            device_held = resource_attempt["claimed"]
            if not ok:
                code = str(resource_attempt.get("reason_code") or lease_err or "租号失败")
                detail = resource_attempt.get("reason_detail") if isinstance(resource_attempt.get("reason_detail"), dict) else {}
                coarse = str(resource_attempt.get("reason") or "")
                holder = str(detail.get("holder_run_id") or detail.get("resource_key") or "")
                from mino_nexus.resources.queue_deadline import QUEUE_TIMEOUT, QUEUE_TIMEOUT_SUMMARY
                if code == QUEUE_TIMEOUT:
                    reason = ("动态账号重排队超时，未再次派发" if case.get("dynamic_account_retry") else QUEUE_TIMEOUT_SUMMARY)
                else:
                    reason = lease_err or "租号失败"
                if resource_attempt.get("reason_code"):
                    reason = f"资源组合准入：{code}"
                    if coarse and coarse != code:
                        reason += f"（{coarse}）"
                    if holder:
                        reason += f"；{holder}"
                _record_case_preflight_fail(
                    run_id=run_id,
                    case=case,
                    reason=reason,
                    app_id=app_id,
                    sn=sn,
                    provider_id=str(doc.get("provider_id") or ""),
                    reason_code=code,
                    reason_detail=detail or None,
                )
                run_store.patch_case(run_id, cid, target_sn=sn, status="blocked", execution_started="no", failure_stage="admission", summary=reason, error=reason,
                    reason_code=code, reason_detail=detail or None, account_admission_wait="", **_case_trace_fields(run_id, case), execution_unit_id=str(case.get("execution_unit_id") or ""))
                emit_testing_task({
                    "event": "case_finished",
                    "run_id": run_id,
                    "task_id": run_id,
                    "case_id": cid,
                    "status": "blocked",
                    "app_id": str(doc.get("app_id") or ""),
                })
                continue
            from mino_nexus.resources.resource_task_card import build_resource_card

            lease_snap: dict = {}
            try:
                from mino_nexus.resources.accounts.lease import restore_leases_for_run

                class _LeaseCtx:
                    pass

                lc = _LeaseCtx()
                lc.app_id, lc.run_id, lc.case_id, lc.sn = app_id, run_id, cid, sn
                lc.session_id = case.get("report_run_id") or ""
                rows, _ = restore_leases_for_run(lc, run_id)
                row = next((item for item in rows if str(item.get("slot") or "default") == "default"), rows[0] if rows else None)
                if isinstance(row, dict):
                    lease_snap = {
                        "account_id": str(row.get("id") or ""),
                        "login": str(row.get("login") or row.get("name") or ""),
                    }
            except Exception:
                lease_snap = {}
            resource_card = build_resource_card(
                case=case if isinstance(case, dict) else {},
                resource_key=rk,
                sn=sn,
                package_id=str(package or ""),
                platform=platform,
                project_id=project_id,
                run_id=run_id,
                preflight_gaps=gaps,
                account_lease=lease_snap,
            )
            run_store.patch_case(run_id, cid, target_sn=sn, resource_card=resource_card, execution_unit_id=str(case.get("execution_unit_id") or ""))
            emit_testing_task({
                "event": "case_resource",
                "run_id": run_id,
                "task_id": run_id,
                "case_id": cid,
                "app_id": app_id,
                "resource_card": resource_card,
            })
            next_case = cases[case_seq + 1] if case_seq + 1 < len(cases) else None
            from mino_nexus.casework.execution_policy import start_attempt
            scoped_admission = False
            if platform == "web" and case.get("script_path") and "resource_queue" in doc:
                from mino_nexus.core.protocol import SCRIPT_STORE_FEATURE
                from mino_nexus.loop.scout_record_tasks import _supports_admission_feature
                from mino_nexus.resources.node_registry import get_registry
                node, _ = get_registry().resolve(sn)
                scoped_admission = (getattr(node, "record_api_version", 0) == 1
                                    and _supports_admission_feature(node, SCRIPT_STORE_FEATURE))
            require_current()
            start_attempt(run_id, case, scoped_admission=scoped_admission)
            result = None
            with heartbeat(resource_attempt):
                from mino_nexus.loop.script_dispatch import dispatch_script_case

                result = dispatch_script_case(
                    run_id=run_id, case=case, sn=sn, app_id=app_id, package=package,
                    provider_id=provider_id, cancel_check=lambda: run_store.task_cancelled(run_id),
                    case_seq=case_seq, platform=platform, project_id=project_id, repo=repo,
                )
            require_current()
            if result.get("execution_pending"):
                return result
            if result.get("resource_requeued"):
                continue
            doc = run_store.get(run_id) or doc
            env_brief = str(doc.get("env_brief") or env_brief)
            run_store.patch_case(
                run_id, cid, target_sn=sn,
                status=result.get("status") or "fail",
                summary=result.get("summary") or "",
                error=result.get("summary") or "",
                elapsed_ms=result.get("elapsed_ms") or 0,
                engine_steps=result.get("steps") or [],
                data_outputs=result.get("data_outputs") or {}, data_missing=result.get("data_missing") or [],
                skill_id=result.get("skill_id") or "",
                view_id=result.get("view_id") or "",
                slots=result.get("slots") if isinstance(result.get("slots"), dict) else {},
                resource_isolated=bool(result.get("resource_isolated")),
                reason_code=str(result.get("reason_code") or ""),
                failure_stage=str(result.get("failure_stage") or ""),
                case_step=int(result.get("case_step") or 0),
                **{key: result[key] for key in ("run_purpose", "test_report", "phases", "assertions", "source_coverage", "source_hash", "contract_hash", "source_text_hash", "execution_evidence", "case_body_started", "tested_build", "accepted_differences", "started_at", "finished_at", "sealed", "last_event_seq") if key in result},
                **_case_trace_fields(run_id, case),
                execution_unit_id=str(case.get("execution_unit_id") or ""),
            )
            emit_testing_task({
                "event": "case_finished",
                "run_id": run_id,
                "task_id": run_id,
                "case_id": cid,
                "status": result.get("status"),
                "reason_code": str(result.get("reason_code") or ""),
                "failure_stage": str(result.get("failure_stage") or ""),
                "app_id": str(doc.get("app_id") or ""),
            })
            if not _task_still_running(run_id):
                break
            update_after_case(
                sn_state,
                status=str(result.get("status") or "fail"),
                precondition=str(case.get("precondition") or ""),
                case=case if isinstance(case, dict) else {},
                summary=str(result.get("summary") or ""),
            )
        except Exception as exc:
            import traceback
            from mino_nexus.core.sqlite_failure import is_contention

            sid = str(case.get("report_run_id") or case.get("session_id") or "")
            open_scout_record = False
            if sid:
                try:
                    from mino_nexus.resources import scout_record_store as scout_records
                    existing = scout_records.get(sid)
                    open_scout_record = bool(existing and existing.get("status") not in scout_records.TERMINAL)
                except Exception:
                    open_scout_record = is_contention(exc)
            if is_contention(exc):
                SLog.w(TAG, f"case {cid} run={run_id} deferred on SQLite contention: {type(exc).__name__}")
                if open_scout_record:
                    result = {"execution_pending": True, "resources_owned_by_exit": True}
                try:
                    from mino_nexus.resources.run_reconciliation import schedule
                    schedule(run_id)
                except Exception:
                    pass
                raise
            if open_scout_record:
                reason = f"{type(exc).__name__}: {exc}"[:240] or "执行异常"
                SLog.w(TAG, f"case {cid} run={run_id} kept pending with open scout record after error: {reason}")
                from mino_nexus.resources.run_reconciliation import schedule
                schedule(run_id)
                result = {"execution_pending": True, "resources_owned_by_exit": True}
                return result
            reason = f"{type(exc).__name__}: {exc}"[:240] or "执行异常"
            SLog.e(TAG, f"case {cid} run={run_id} crashed: {reason}\n{traceback.format_exc()}")
            run_store.patch_case(
                run_id, cid, target_sn=sn, status="fail", summary=reason, error=reason,
                **_case_trace_fields(run_id, case),
                execution_unit_id=str(case.get("execution_unit_id") or ""),
            )
            emit_testing_task({
                "event": "case_finished",
                "run_id": run_id,
                "task_id": run_id,
                "case_id": cid,
                "status": "fail",
                "app_id": str(doc.get("app_id") or ""),
            })
            update_after_case(
                sn_state,
                status="fail",
                precondition=str(case.get("precondition") or ""),
                case=case if isinstance(case, dict) else {},
                summary=reason,
            )
        finally:
            attempt_id = str(resource_attempt.get("attempt_id") or "")
            lease_unconfirmed = resource_attempt.get("local_lease_started") and resource_attempt.get("reason")
            if attempt_id and not lease_unconfirmed and not (result or {}).get("resources_owned_by_exit"):
                # A post-claim exception can escape before device_held is copied.
                # The attempt id is durable, so settle that exact allocation; the
                # release ledger still isolates expired or unknown-write rows.
                if release_bundle(run_id, sn, attempt_id=attempt_id):
                    run_store.notify_resource_change()
                release_device_lease(sn, str(package or ""), run_id, attempt_id=attempt_id)
            if bundle_group and not lease_unconfirmed and not (result or {}).get("execution_pending"):
                from mino_nexus.casework.bundle_resources import release_turn
                release_turn(run_id, bundle_group, case["execution_unit_id"])


@owned_job(single_instance=True)
def _run_in_background(*, run_id: str, package: str, playbook: dict, provider_id: str, recovery: bool = False, recovery_probe: bool = False) -> None:
    with run_store.locked():
        rows = run_store._fetch_payloads(limit=1, run_id=run_id)
        doc = rows[0] if rows else None
    if not doc or not run_store.task_is_live(doc):
        return
    worker_busy = []
    checkpoint = None
    try:
        require_current()
        from mino_nexus.casework.worker_checkpoint import current, transition, owns
        checkpoint = current(doc)
        if recovery and checkpoint is None:
            # Legacy recovery also belongs inside the same live-job gate.
            run_store.reconcile_stale_running_runs(run_id=run_id)
            doc = run_store.get(run_id)
            if not run_store.task_is_live(doc):
                return
        prior_units = None
        blocked_sns: set[str] = set()
        if checkpoint:
            checkpoint = transition(run_id, checkpoint, nonblocking=recovery_probe)
            if checkpoint is None:
                return
            if checkpoint['phase'] == 'may_dispatch':
                prior_units = frozenset(checkpoint['units']) if isinstance(checkpoint.get('units'), list) else None
                from mino_nexus.loop.worker_recovery import reconcile
                reconciled = reconcile(run_id, checkpoint) or {}
                if reconciled.get('finished') or not reconciled.get('has_unstarted'):
                    return
                doc = run_store.get(run_id) or doc
                if not run_store.task_is_live(doc) or not owns(run_id, checkpoint):
                    return
                blocked_sns = set(reconciled.get('isolated_sns') or ())
                platforms = doc.get('platforms_by_sn') or {}
                default_platform = str(doc.get('platform') or '')
                for sn in (reconciled.get('pending_sns') or ()):
                    if str(platforms.get(sn) or default_platform) != 'web':
                        blocked_sns.add(sn)
        from collections import defaultdict
        from queue import Empty, Queue

        from mino_nexus.casework.resource_transition import mark_web_run_devices
        from mino_nexus.loop.step_pointer import compute_case_wall_budget_sec
        from mino_nexus.resources.run_budget import remaining

        targets = defaultdict(list)
        for case in doc.get("cases") or []:
            if case.get("status") not in {None, "pending", "queued", "running"}:
                continue
            if prior_units is not None and case.get("execution_unit_id") in prior_units:
                continue
            sn = str(case.get("sn") or doc.get("sn") or "")
            if sn in blocked_sns:
                continue
            targets[sn].append(case)
        if prior_units is not None and not targets:
            return
        queue = doc.get("resource_queue")
        groups = ({group: entry["sns"] for group, entry in queue.items()}
                  if isinstance(queue, dict) else {sn: [sn] for sn in targets})
        if pulse_active() and groups:
            from mino_nexus.core.execution_pulse import GROUPS_PER_PULSE, cursor
            items = list(groups.items())
            offset = cursor() % len(items)
            groups = dict((items[offset:] + items[:offset])[:GROUPS_PER_PULSE])
        threads: list[threading.Thread] = []
        worker_errors: list[str] = []

        def run_group(group, sns):
            try:
                if run_store.cancel_requested(run_id):
                    from mino_nexus.resources.scout_record_store import get as get_record
                    for sn in sns:
                        for case in targets[sn]:
                            require_current()
                            if get_record(str(case.get("report_run_id") or "")):
                                _run_case_list(cases=[case], run_id=run_id, package=package,
                                    playbook=playbook, provider_id=provider_id, doc=run_store.get(run_id) or doc)
                    return
                current = run_store.wait_for_resource_group(run_id, group, wait=not pulse_active())
                if current is None:
                    from mino_nexus.resources.queue_deadline import QUEUE_TIMEOUT, QUEUE_TIMEOUT_SUMMARY
                    latest = run_store.get(run_id) or {}
                    timed_out = (latest.get("resource_queue") or {}).get(group, {}).get("state") == "expired"
                    if not run_store.cancel_requested(run_id) and (timed_out or remaining(latest) == 0):
                        for sn in sns:
                            for case in targets[sn]:
                                run_store.patch_case(run_id, case["case_id"], target_sn=sn,
                                    execution_unit_id=case["execution_unit_id"], status="blocked",
                                    execution_started="no", failure_stage="admission",
                                    reason_code=QUEUE_TIMEOUT if timed_out else "batch_deadline_exceeded",
                                    summary=QUEUE_TIMEOUT_SUMMARY if timed_out else "等待设备期间批次截止，本条未执行")
                    return
                kwargs = dict(run_id=run_id, package=package, playbook=playbook,
                              provider_id=provider_id, doc=current)
                if checkpoint:
                    kwargs["worker_checkpoint"] = checkpoint
                from mino_nexus.resources.scout_record_store import for_task
                recorded_sns = {record["sn"] for record in for_task(run_id)}
                for sn in sns:
                    subset = targets[sn]
                    if not subset or not _task_still_running(run_id):
                        continue
                    bundled = (queue or {}).get(group, {}).get("mode") == "bundle"
                    if sn not in recorded_sns and not bundled:
                        mark_web_run_devices(run_id, "guest", source="task_start", package=package,
                                             doc={**current, "sn": sn, "sns": [sn]})
                    platform = str((current.get("platforms_by_sn") or {}).get(sn) or current.get("platform") or "")
                    if platform != "web" or bundled:
                        # Aliases of one physical resource group share a single worker.
                        outcome = _run_case_list(cases=subset, **kwargs)
                        if outcome and outcome.get("execution_pending"):
                            return
                        continue
                    pending = Queue()
                    for case in sorted(subset, key=compute_case_wall_budget_sec, reverse=True):
                        pending.put(case)

                    def consume():
                        try:
                            while _task_still_running(run_id):
                                case = pending.get_nowait()
                                outcome = _run_case_list(cases=[case], **kwargs)
                                if outcome and outcome.get("execution_pending"):
                                    return
                        except ExecutionYield:
                            return
                        except Empty:
                            return
                        except Exception as exc:
                            worker_errors.append(_worker_failure(exc))
                            from mino_nexus.core.sqlite_failure import is_contention
                            if is_contention(exc):
                                worker_busy.append(True)

                    workers = []
                    try:
                        for index in range(_web_workers_for(run_id, sn, subset, current) - 1):
                            worker = _try_helper(_WEB_HELPERS, consume, name=f"case-run-{run_id}-{sn}-{index}")
                            if worker is None:
                                break
                            workers.append(worker)
                        # A saturated helper budget changes parallelism, not ownership or dispatch eligibility.
                        copy_context().run(consume)
                    finally:
                        for worker in workers:
                            worker.join()
                if isinstance(queue, dict):
                    run_store.release_finished_resource_group(run_id, group)
            except ExecutionYield:
                return
            except Exception as exc:
                worker_errors.append(_worker_failure(exc))
                from mino_nexus.core.sqlite_failure import is_contention
                if is_contention(exc):
                    worker_busy.append(True)

        entries = list(groups.items())
        inline = entries[:1]
        try:
            for group, sns in entries[1:]:
                worker = _try_helper(_GROUP_HELPERS, run_group, args=(group, sns), name=f"case-run-{run_id}-{group}")
                if worker is None:
                    inline.append((group, sns))
                else:
                    threads.append(worker)
            for group, sns in inline:
                copy_context().run(run_group, group, sns)
        finally:
            for thread in threads:
                thread.join()
        if checkpoint and not owns(run_id, checkpoint):
            return
        if worker_errors:
            raise RuntimeError("case_worker_failed: " + worker_errors[0])
        if not _task_still_running(run_id):
            return
        latest = run_store.get(run_id) or doc
        if any(case.get("status") not in run_store._CASE_TERMINAL for case in latest.get("cases") or []):
            return
        failed = (int(latest.get("failed") or 0) + int(latest.get("blocked") or 0)
                  + int(latest.get("declined") or 0) + int(latest.get("skipped") or 0))
        status = "cancelled" if run_store.cancel_requested(run_id) else ("failed" if failed else "done")
        finished = run_store.finish(run_id, status=status, error=latest.get("error") or "")
        persist_run_finish(finished)
        emit_testing_task({
            "event": "task_finished",
            "run_id": run_id,
            "task_id": run_id,
            "status": finished.get("status"),
            "app_id": str((latest or doc).get("app_id") or ""),
        })
    except ExecutionYield:
        return
    except Exception as exc:
        from mino_nexus.core.sqlite_failure import failure_coordinates, is_contention
        coordinates = failure_coordinates(exc)
        detail = coordinates + " " + type(exc).__name__ if coordinates else str(exc)
        if recovery_probe and checkpoint and is_contention(exc):
            SLog.w(TAG, f"run {run_id} recovery probe deferred: {detail}")
            return
        SLog.e(TAG, f"run {run_id} crashed: {detail}")
        if checkpoint and (worker_busy or is_contention(exc) or checkpoint.get("phase") == "may_dispatch"):
            # The original durable checkpoint, not a failed error write, is the
            # recovery receipt. A later owned_job tick re-reads its generation.
            return
        try:
            if _task_still_running(run_id):
                finished = run_store.finish(run_id, status="failed", error=str(exc)[:240])
                persist_run_finish(finished)
        except Exception:
            pass
    finally:
        _release_completed_run(run_id, doc, package)


def _release_completed_run(run_id, doc, package):
    latest = run_store.get(run_id) or doc
    if run_store.task_is_live(latest):
        return  # A durable attempt still runs; keep ownership until its terminal summary.
    from mino_nexus.resources.accounts.lease import release_run_lease
    from mino_nexus.resources.device_resource_lease import release_device_leases_for_run

    latest = run_store.get(run_id) or doc
    app_id = str((latest or doc or {}).get("app_id") or "")
    from mino_nexus.casework.resource_transition import mark_web_run_devices

    from mino_nexus.casework.run_write_safety import protected
    from mino_nexus.resources.device_admission import target_is_reserved

    from mino_nexus.resources.scout_record_store import for_task
    sns = [sn for sn in (latest.get("sns") or [latest.get("sn")]) if sn and target_is_reserved(latest, sn)]
    if not protected(run_id) and not for_task(run_id):
        mark_web_run_devices(
            run_id,
            "logged_out",
            source="task_end",
            package=str((latest or doc or {}).get("package") or package or ""),
            doc={**latest, "sn": sns[0] if sns else "", "sns": sns},
        )
    release_run_lease(run_id, app_id=app_id)
    release_device_leases_for_run(run_id)
    release_devices_for_run(
        run_id,
        sns=sns,
        platforms_by_sn=latest.get("platforms_by_sn") if isinstance(latest.get("platforms_by_sn"), dict) else {},
        allow_unbound_cleanup=False,
    )
