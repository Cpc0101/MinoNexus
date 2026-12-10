"""Local authoring sessions using the existing Scout admission and record ledger."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from mino_nexus.core import protocol as P
from mino_nexus.core.async_util import run_sync
from mino_nexus.platform.identity import require_user_id
from mino_nexus.resources.node_registry import get_registry
from mino_nexus.resources.scout_transport_owner import (
    normalize_incoming, target_owner, wire_owner,
)

_CONTROL_NODE_RECONNECT_WAIT_SEC = 10.0
_CONTROL_NODE_POLL_SEC = 0.25
_MAX_DEBUG_WAIT_CONNECTIONS = 3


def _owned_by_node_account(node: Any, owner: str, sn: str) -> bool:
    """节点账号一致即可；实体手机不归账号，插在该节点上就放行。"""
    if node is None:
        return False
    if str(getattr(node, "owner_user_id", "") or "") == owner:
        return True
    from mino_nexus.resources.access_scope import is_physical_device

    return is_physical_device(str(sn or ""))


class DebugCallError(ValueError):
    """A Scout debug call failed without conflating transport and business reasons."""

    def __init__(self, reason_code: str, message: str = "", *, transport: bool = False):
        self.reason_code = str(reason_code or "debug_node_unavailable")
        self.message = str(message or self.reason_code)
        self.transport = bool(transport)
        super().__init__(self.message)


def _debug_request(node, capability, params, *, run_id, sn, platform, timeout):
    if capability == "debug.wait" and not P.supports_flow_feature(
            getattr(node, "runtime_capabilities", None), "debug.wait"):
        raise DebugCallError("flow_wait_runtime_required", "目标 Scout 不支持版本等待，请使用只读 status")
    return P.Execute(run_id=run_id, step_idx=-1, sn=sn, platform=platform,
                     capability_id=capability, params=params, timeout_sec=timeout)


def _call(node, capability, params, *, run_id="", sn="", platform="", timeout=15.0):
    request = _debug_request(node, capability, params, run_id=run_id, sn=sn, platform=platform, timeout=timeout)
    try:
        response = run_sync(node.send(P.MsgType.EXECUTE, request, timeout=timeout), timeout=timeout + 1.0)
    except Exception as exc:
        raise DebugCallError("debug_transport_timeout", str(exc), transport=True) from exc
    return _decode_debug_reply(response)


async def _call_async(node, capability, params, record, timeout):
    request = _debug_request(node, capability, params, run_id=record["task_id"], sn=record["sn"],
                             platform=record["payload"]["platform"], timeout=timeout)
    try:
        async with asyncio.timeout(timeout):
            response = await node.send(P.MsgType.EXECUTE, request, timeout=timeout)
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError
    except Exception as exc:
        raise DebugCallError("debug_transport_timeout", str(exc), transport=True) from exc
    return _decode_debug_reply(response)


def _decode_debug_reply(response):
    if response is None or not isinstance(response, P.Result):
        raise DebugCallError("debug_transport_timeout", transport=True)
    if response.status != P.EventStatus.PASS:
        data = response.data if isinstance(response.data, dict) else {}
        reason_code = str(
            data.get("reason_code") or response.error or response.summary
            or "debug_node_unavailable"
        ).strip()
        message = str(data.get("message") or response.summary or response.error or reason_code).strip()
        raise DebugCallError(reason_code or "debug_node_unavailable", message)
    if not isinstance(response.data, dict):
        raise DebugCallError("debug_transport_timeout", transport=True)
    return dict(response.data)


def _scope(record: dict[str, Any], node: Any = None) -> dict[str, str]:
    scope = {key: str(record.get(key) or "") for key in (
        "task_id", "attempt_id", "session_id",
    )}
    scope["owner_user_id"] = wire_owner(record, node) if node is not None else str(record.get("owner_user_id") or "")
    return scope


def _terminal_debug_error(record: dict[str, Any]) -> DebugCallError | None:
    """Map a terminal debug record to the error a later control call should show."""
    from mino_nexus.resources import scout_record_store

    if record.get("status") not in scout_record_store.TERMINAL:
        return None
    summary = record.get("summary") if isinstance(record.get("summary"), dict) else {}
    if summary.get("reason_code") == "scout_restarted":
        return DebugCallError(
            "debug_session_expired",
            "Scout restarted; the debug session must be started again",
        )
    if summary.get("state") == "interrupted":
        return DebugCallError(
            "debug_session_interrupted",
            "The debug worker was interrupted",
        )
    return DebugCallError("debug_session_closed", "The debug session is closed")


def _wait_control_node(record: dict[str, Any], owner_user_id: str) -> tuple[Any, dict[str, Any]]:
    """Wait briefly through a heartbeat gap, but never mask a terminal session."""
    from mino_nexus.resources import scout_record_store

    session_id = str(record.get("session_id") or "")
    deadline = time.monotonic() + _CONTROL_NODE_RECONNECT_WAIT_SEC
    current = record
    while True:
        terminal = _terminal_debug_error(current)
        if terminal is not None:
            raise terminal
        node = get_registry().get_node(str(current.get("node_id") or ""))
        if (node is not None and node.alive and node.send
                and _owned_by_node_account(node, owner_user_id, str(current.get("sn") or ""))):
            return node, current
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_CONTROL_NODE_POLL_SEC, remaining))
        latest = scout_record_store.get(session_id)
        if not latest:
            raise DebugCallError("debug_session_not_found", "The debug session no longer exists")
        current = latest
    terminal = _terminal_debug_error(current)
    if terminal is not None:
        raise terminal
    node = get_registry().get_node(str(current.get("node_id") or ""))
    detail = "debug_node_unavailable"
    if node is not None:
        detail += f": node={node.node_id}, last_seen_ago_sec={round(time.time() - node.last_seen, 1)}"
    raise DebugCallError("debug_node_unavailable", detail)


def _persist_status(node_id: str, data: dict[str, Any], fallback: dict[str, Any]) -> dict[str, Any]:
    from mino_nexus.resources import scout_record_store
    from mino_nexus.resources.access_scope import node_owner_id

    version = data.get("summary_version")
    if (isinstance(version, int) and not isinstance(version, bool) and version > 0
            and data.get("session_id") == fallback.get("session_id")):
        return scout_record_store.receive(node_id, normalize_incoming(fallback, data, node_owner_id(node_id)))
    return fallback


def _stopping(task_id: str, session_id: str, blocking_code: str, *, stop_confirmed: bool = False,
              lease_released: bool = False) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "session_id": session_id,
        "state": "stopping",
        "stop_confirmed": stop_confirmed,
        "lease_released": lease_released,
        "blocking_code": blocking_code,
        "recovery_guidance": {
            "recovery_write_outcome_unknown": "历史写结果未知；显式基线复核可凭原 Scout 的退役或同代际 terminated_attempt 停止证明恢复资源，不改变业务结论、不自动重放。",
            "stop_evidence_required": "须由原 Scout 核验准确 attempt 的 worker 与浏览器进程树已停止；取消确认、节点在线或租约到期不能解除隔离。",
        }.get(blocking_code, "读取原 Scout 记录并核对具体错误；证据不足继续隔离，租约到期不会自动恢复资源。"),
    }


def _leases_released(task_id: str, session_id: str, owner_user_id: str) -> bool:
    """Confirm every resource holding is gone instead of trusting finish() alone."""
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.device_reservation import DeviceReservation
    from mino_nexus.models.execution_resource import ExecutionResource
    from mino_nexus.models.pool_account import PoolAccount
    from mino_nexus.models.resource_ops import DeviceResourceLease
    from mino_nexus.models.run import AppRegressionRun

    aliases = {str(value) for value in (task_id, session_id) if str(value or "")}
    with session_scope() as db:
        run = db.get(AppRegressionRun, task_id)
        if (run is None or run.owner_user_id != owner_user_id or not run.finished_at
                or str(run.status or "").lower() in {"queued", "running"}):
            return False
        resources = db.query(ExecutionResource).filter(ExecutionResource.run_id == task_id,
                                                       ExecutionResource.owner_user_id == owner_user_id).all()
        if any(str(resource.state or "") != "released" for resource in resources):
            return False
        accounts = db.query(PoolAccount).filter(PoolAccount.project_id == str(run.payload.get("project_id") or "")).all()
        if any(str((account.lease or {}).get("run_id") or "") in aliases for account in accounts):
            return False
        if db.query(DeviceResourceLease).filter(DeviceResourceLease.run_id.in_(aliases)).first():
            return False
        if db.query(DeviceReservation).filter(DeviceReservation.run_id.in_(aliases)).first():
            return False
    return True


def _close_state(record: dict[str, Any], owner_user_id: str) -> dict[str, Any]:
    """Project an already-terminal record and report the remaining close gates."""
    from mino_nexus.casework import run_store
    from mino_nexus.loop.scout_record_tasks import project
    from mino_nexus.resources import scout_record_store

    if record.get("status") in scout_record_store.TERMINAL:
        project(record)
        record = scout_record_store.get(record["session_id"]) or record
    task_id = str(record["task_id"])
    session_id = str(record["session_id"])
    stop_confirmed = scout_record_store.stop_evidence_confirmed(record)
    doc = run_store.get(task_id) or {}
    finished = bool(doc.get("finished_at")) and not run_store.task_is_live(doc)
    lease_released = finished and _leases_released(task_id, session_id, owner_user_id)
    if stop_confirmed and finished and lease_released:
        return {
            "task_id": task_id,
            "session_id": session_id,
            "state": "closed",
            "stop_confirmed": True,
            "lease_released": True,
        }
    if (not stop_confirmed and (record.get("payload") or {}).get("platform") == "web"
            and record.get("cancel_requested") is True):
        blocking = "stop_evidence_required"
    elif scout_record_store.execution_outcome_unknown(record) or scout_record_store.resource_isolated(record):
        blocking = "recovery_write_outcome_unknown"
    elif finished:
        blocking = "lease_release_pending"
    else:
        blocking = "run_finalize_pending"
    return _stopping(task_id, session_id, blocking, stop_confirmed=stop_confirmed,
                     lease_released=lease_released)


def _close(record: dict[str, Any], *, review_unknown: bool = False) -> dict[str, Any]:
    from mino_nexus.casework import run_store
    from mino_nexus.resources import scout_record_store

    task_id = str(record["task_id"])
    session_id = str(record["session_id"])
    from mino_nexus.loop.scout_record_proxy import RecordReadError
    owner = require_user_id()
    if record.get("owner_user_id") != owner:
        raise PermissionError("debug_session_not_found")

    # Cancellation is only an intent. Resources remain fenced until Scout has
    # persisted a sealed terminal summary and any Web lane stop has been proved.
    run_store.cancel_run(task_id, release=False)
    scout_record_store.request_cancel(task_id)
    record = scout_record_store.get(session_id) or record
    state = _close_state(record, owner)
    if state["state"] == "closed":
        return state
    record = scout_record_store.get(session_id) or record

    terminal = record.get("status") in scout_record_store.TERMINAL

    node = get_registry().get_node(str(record.get("node_id") or ""))
    if (node is None or not node.alive or not node.send
            or not _owned_by_node_account(node, owner, str(record.get("sn") or ""))):
        return _stopping(task_id, session_id, "evidence_temporarily_unavailable")
    params = _scope(record, node)
    try:
        canonical = _call(node, "record.status", params, run_id=task_id, sn=str(record.get("sn") or ""),
                          platform=str((record.get("payload") or {}).get("platform") or ""), timeout=5)
        record = _persist_status(node.node_id, canonical, record)
        terminal = record.get("status") in scout_record_store.TERMINAL
        if not terminal:
            ack = _call(
                node, "debug.close", params, run_id=task_id, sn=str(record.get("sn") or ""),
                platform=str((record.get("payload") or {}).get("platform") or ""), timeout=15,
            )
            record = _persist_status(node.node_id, ack, record)

            deadline = time.monotonic() + 5.0
            while record.get("status") not in scout_record_store.TERMINAL:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                status = _call(
                    node, "record.status", _scope(record, node), run_id=task_id,
                    sn=str(record.get("sn") or ""),
                    platform=str((record.get("payload") or {}).get("platform") or ""),
                    timeout=max(0.5, min(2.5, remaining)),
                )
                record = _persist_status(node.node_id, status, record)
                if record.get("status") not in scout_record_store.TERMINAL:
                    time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
        if record.get("status") not in scout_record_store.TERMINAL:
            return _stopping(task_id, session_id, "stop_evidence_required")

        if (not scout_record_store.stop_evidence_confirmed(record)
                and scout_record_store.web_stop_recovery_candidate(record)):
            from mino_nexus.loop.scout_stop_evidence import fetch_stop_evidence
            record, proof = fetch_stop_evidence(record, review_unknown=review_unknown)
            if not scout_record_store.web_stop_proof_valid(record, proof):
                return _stopping(task_id, session_id, "stop_evidence_required")
            record = scout_record_store.save_resource_stop(session_id, proof)

        state = _close_state(record, owner)
        if state["state"] != "closed" and state.get("stop_confirmed"):
            from mino_nexus.loop.scout_resource_resolution import reconcile_task_resources
            reconcile_task_resources(task_id, review_unknown=review_unknown)
            record = scout_record_store.get(session_id) or record
            state = _close_state(record, owner)
        return state
    except (DebugCallError, RecordReadError, PermissionError, ValueError) as exc:
        reason = str(getattr(exc, "reason_code", "") or str(exc) or "stop_evidence_required")
        return _stopping(task_id, session_id, reason,
                         stop_confirmed=scout_record_store.stop_evidence_confirmed(record))


def start(app, args):
    from mino_nexus.loop.case_runner import run_cases
    from mino_nexus.resources import repo_apps, project_store
    from mino_nexus.resources.device_targets import normalize_target_sns, select
    from mino_nexus.resources.project_env import resolve_run_env_profile
    owner = require_user_id()
    for key in ("sn", "node_id", "app_key", "workspace", "client_request_id"):
        if not isinstance(args.get(key), str) or not args[key].strip():
            raise ValueError("debug_argument_missing:" + key)
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.run_admission import RunAdmission
    from mino_nexus.casework import run_store
    with session_scope() as database:
        receipt = database.query(RunAdmission).filter_by(owner_user_id=owner, request_id=args["client_request_id"]).one_or_none()
        original = run_store.get(receipt.run_id) if receipt else None
    if original:
        if original.get("execution_kind") != "debug" or original.get("debug_start_request") != args:
            raise ValueError("debug_request_conflict")
        return {**run_store.to_task_json(original), "session_id": original["cases"][0]["report_run_id"], "execution_kind": "debug", "workspace": original["workspace"]}
    project_id = str(app.get("project_id") or "")
    if args.get("project_id") and args["project_id"] != project_id:
        raise ValueError("project_scope_invalid")
    env = project_store.project_env(project_id)
    profile = resolve_run_env_profile(env, requested=args.get("env_profile", ""))
    physical_sns, resolved_surface = normalize_target_sns(
        app, [args["sn"]], surface=args.get("env_surface", ""), profile=profile,
    )
    if len(physical_sns) != 1:
        raise ValueError("debug_target_invalid")
    physical_sn = physical_sns[0]
    node, _ = get_registry().resolve(physical_sn)
    if (node is None or node.node_id != args["node_id"] or not node.send
            or node.record_api_version != 1
            or not _owned_by_node_account(node, owner, physical_sn)):
        raise ValueError("debug_local_node_mismatch")
    key = repo_apps.key_for_app(project_id, str(app["id"]))
    if key and key != args["app_key"]:
        raise ValueError("debug_app_key_mismatch")
    _, targets = select(app, [physical_sn], surface=resolved_surface, profile=profile, headless=False, allow_queue=False)
    platform = targets[physical_sn]["platform"]
    prepared = _call(node, "debug.prepare", {
        "owner_user_id": target_owner(physical_sn, platform, owner, node),
        "workspace": args["workspace"], "app_key": args["app_key"],
        "platform": platform, "env_profile": profile,
    })
    if prepared.get("debug_api_version") != 1:
        raise ValueError("debug_api_required")
    result = run_cases(app, sn=physical_sn, platform=platform, env_profile=profile,
        env_surface=resolved_surface, plugin_user_id=owner, client_request_id=args["client_request_id"],
        playwright_headless=False, debug={**{key: args[key] for key in ("workspace", "node_id", "app_key")}, "request": args})
    from mino_nexus.casework import run_store
    task_id = result.get("task_id") or result.get("run_id")
    doc = run_store.get(task_id)
    session = doc["cases"][0]["report_run_id"]
    return {**result, "session_id": session, "execution_kind": "debug", "workspace": args["workspace"]}


def _wait_arguments(args):
    import math
    cursor, timeout = args.get("after_version", 0), args.get("wait_timeout_sec", 20)
    if type(cursor) is not int or cursor < 0 or type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 <= timeout <= 30:
        raise ValueError("record_wait_invalid")
    if args.get("terminal_only") and not args.get("client_request_id"):
        raise ValueError("debug_terminal_wait_requires_request")
    return cursor, float(timeout)


def _wait_read(session_id, owner):
    from mino_nexus.casework.run_store import get_persisted
    from mino_nexus.core.database import session_scope
    from mino_nexus.resources import scout_record_store

    record = scout_record_store.get(session_id, owner)
    if record is None:
        with session_scope() as db:
            doc = get_persisted(db, str(session_id).split("::", 1)[0], owner_user_id=owner)
        if (not doc or doc.get("execution_kind") != "debug"
                or not any(case.get("report_run_id") == session_id for case in doc.get("cases", []))):
            raise ValueError("debug_session_not_found")
        pending = {"task_id": doc["run_id"], "session_id": session_id, "status": doc["status"],
                   "state": "closed" if doc.get("finished_at") else "starting", "cases": doc.get("cases", [])}
        return None, None, None, pending
    if record["payload"].get("execution_kind") != "debug":
        raise ValueError("debug_session_not_found")
    node = get_registry().get_node(str(record["node_id"]))
    ready = node and node.alive and node.send and getattr(getattr(node.send, "__self__", None), "ready_for_requests", True)
    if not ready or not _owned_by_node_account(node, owner, record["sn"]):
        return record, None, None, None
    return record, node, _scope(record, node), None


def _check_wait_reply(reply, scope, request_id, *, require_command=False):
    if any(reply.get(key) != value for key, value in scope.items()):
        raise DebugCallError("debug_wait_scope_mismatch")
    command = reply.get("command")
    if ((request_id and require_command and command is None) or
            (command is not None and (not isinstance(command, dict) or request_id and command.get("request_id") != request_id))):
        raise DebugCallError("debug_wait_request_mismatch")


async def _retained_wait(record, node, scope, args, remaining):
    from mino_nexus.casework.run_store import debug_formal_runs
    from mino_nexus.resources.scout_record_store import stop_evidence_confirmed

    retained = dict(record.get("summary") or {})
    request_id = args.get("client_request_id", "")
    details_available = False
    if node is not None and remaining > 0:
        try:
            other = await _call_async(node, "debug.status", {**{k: v for k, v in args.items() if k != "terminal_only"}, **scope},
                                      record, min(15.0, remaining))
            _check_wait_reply(other, scope, request_id)
            if get_registry().get_node(record["node_id"]) is node:
                retained.update(await asyncio.to_thread(normalize_incoming, record, other, node))
                details_available = True
        except DebugCallError:
            pass
    if not details_available:
        retained["detail_availability"] = "unavailable"
    if request_id:
        for key in ("command", "active_command"):
            picked = retained.get(key)
            if picked and (not isinstance(picked, dict) or picked.get("request_id") != request_id):
                retained.pop(key, None)
    version = int(retained.get("summary_version") or record["summary_version"] or 0)
    return {**retained, "task_id": record["task_id"], "session_id": record["session_id"],
            "status": record["status"], "state": "closed", "debug_state": "closed", "sealed": True,
            "execution_stopped": stop_evidence_confirmed(record),
            "formal_runs": await asyncio.to_thread(debug_formal_runs, record["session_id"]),
            "next_version": version, "changed": version > args.get("after_version", 0), "wait_timed_out": False,
            **({"terminal_only": True} if args.get("terminal_only") else {})}


async def wait(session_id, args):
    """Await original Scout's read-only wait; local signals only invalidate a connection or snapshot."""
    from mino_nexus.core.wait_signals import signals
    from mino_nexus.resources.scout_record_store import TERMINAL

    args = {k: v for k, v in args.items() if k not in {"workflow_id", "case_id"}}
    cursor, timeout = _wait_arguments(args)
    terminal_only = args.get("terminal_only")
    request_id = args.get("client_request_id", "")
    owner = require_user_id()
    loop = asyncio.get_running_loop()
    begun = loop.time()
    end = begun + min(40.0, timeout + _CONTROL_NODE_RECONNECT_WAIT_SEC + 5)
    initial, first_node, _, pending = await asyncio.to_thread(_wait_read, session_id, owner)
    if initial is None:  # Keep the original pre-admission starting/closed contract.
        return pending
    identity = tuple(initial[key] for key in ("task_id", "session_id", "attempt_id", "node_id"))
    process = str((initial.get("summary") or {}).get("scout_process_generation")
                  or getattr(first_node, "scout_process_generation", "") or "")
    node_id = initial["node_id"]
    reconnect_until = min(end, begun + _CONTROL_NODE_RECONNECT_WAIT_SEC)
    wait_until = None
    flight = None
    sent_to = None
    sent_scope = None
    sent_connections = set()

    async def stop_flight():
        if flight is not None:
            flight.cancel()
            await asyncio.gather(flight, return_exceptions=True)

    with signals.subscribe(owner, ("debug", owner, session_id), ("node", node_id)) as wake:
        try:
            while True:
                wake.clear()
                record, node, scope, _ = await asyncio.to_thread(_wait_read, session_id, owner)
                if record is None or tuple(record[key] for key in ("task_id", "session_id", "attempt_id", "node_id")) != identity:
                    raise ValueError("debug_session_not_found")
                now = loop.time()
                node_process = str(getattr(node, "scout_process_generation", "") or "")
                previous = sent_to if sent_to is not None else first_node
                replacement = node is not None and previous is not None and node is not previous
                unverifiable = ((bool(process and node_process) and node_process != process)
                                or (replacement and not (process and node_process == process)))
                if record["status"] in TERMINAL:
                    await stop_flight()
                    return await _retained_wait(record, None if unverifiable else node, scope, args, end - now)
                if unverifiable:
                    raise DebugCallError("debug_session_expired", "Scout restarted; the debug session must be started again")
                process = process or node_process
                if flight is not None and (node is not sent_to or scope != sent_scope):
                    await stop_flight()
                    flight = None
                    reconnect_until = min(end, now + _CONTROL_NODE_RECONNECT_WAIT_SEC)
                if flight is not None and flight.done():
                    reply = await flight
                    _check_wait_reply(reply, sent_scope, request_id, require_command=True)
                    if process and reply.get("scout_process_generation") not in (None, "", process):
                        raise DebugCallError("debug_wait_scope_mismatch")
                    version = reply.get("next_version")
                    if (type(version) is not int or version < cursor or type(reply.get("summary_version")) is not int
                            or reply["summary_version"] != version or reply.get("changed") is not (version > cursor)
                            or type(reply.get("wait_timed_out")) is not bool):
                        raise DebugCallError("debug_wait_cursor_invalid")
                    completed = reply.get("sealed") is True or (reply.get("command") or {}).get("state") == "completed"
                    if terminal_only and not completed and not (
                            reply.get("terminal_only") is True and reply["wait_timed_out"]):
                        raise ValueError("debug_terminal_wait_unsupported")
                    reply = await asyncio.to_thread(normalize_incoming, record, reply, node)
                    if (get_registry().get_node(node_id) is not sent_to
                            or not getattr(getattr(sent_to.send, "__self__", None), "ready_for_requests", True)):
                        continue
                    from mino_nexus.assistant.task_sheet_results import capture_debug
                    try:
                        await asyncio.to_thread(capture_debug, owner, record["task_id"], reply)
                    except Exception:
                        reply["sheet_result_receipt_pending"] = True
                    return {**reply, "task_id": record["task_id"], "session_id": session_id}
                if now >= end:
                    raise DebugCallError("debug_transport_timeout", transport=True)
                if node is None:
                    if now >= reconnect_until:
                        raise DebugCallError("debug_node_unavailable")
                    interval = min(1.5, reconnect_until - now)
                else:
                    if flight is None:
                        generation = str(getattr(node, "node_connection_generation", "") or id(node))
                        if generation in sent_connections or len(sent_connections) >= _MAX_DEBUG_WAIT_CONNECTIONS:
                            raise DebugCallError("debug_transport_timeout", transport=True)
                        if wait_until is None:
                            wait_until = now + timeout
                        sent_connections.add(generation)
                        params = {**args, **scope, "wait_timeout_sec": min(30.0, max(0, wait_until - now))}
                        if not terminal_only:
                            params.pop("terminal_only", None)
                        sent_to, sent_scope = node, scope
                        flight = asyncio.create_task(_call_async(node, "debug.wait", params, record,
                                                                  min(end - now, params["wait_timeout_sec"] + 5.0)))
                    interval = min(1.5, end - now)
                pulse = asyncio.create_task(wake.wait())
                try:
                    await asyncio.wait((pulse, flight) if flight is not None else (pulse,),
                                       timeout=interval, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    pulse.cancel()
                    await asyncio.gather(pulse, return_exceptions=True)
        finally:
            await stop_flight()


def control(session_id, operation, args):
    sheet_identity = {k: args.get(k, "") for k in ("workflow_id", "case_id")}
    args = {k: v for k, v in args.items() if k not in sheet_identity}
    from mino_nexus.resources import scout_record_store
    from mino_nexus.casework import run_store
    if operation not in {"execute", "status", "wait", "cancel", "reset", "close", "checkpoint", "checkpoint_get"}:
        raise ValueError("debug_operation_invalid")
    if operation == "wait":
        _wait_arguments(args)
    record = scout_record_store.get(session_id)
    if not record:
        # A just-created task may not yet have reached durable Scout admission.
        doc = run_store.get(str(session_id).split("::", 1)[0])
        if not doc or doc.get("owner_user_id") != require_user_id() or doc.get("execution_kind") != "debug" or not any(c.get("report_run_id") == session_id for c in doc.get("cases", [])):
            raise ValueError("debug_session_not_found")
        if operation == "close":
            run_store.cancel_run(doc["run_id"], release=False)
            return _stopping(doc["run_id"], session_id, "record_admission_pending")
        elif operation not in {"status", "wait"}:
            raise ValueError("debug_session_not_ready")
        return {"task_id": doc["run_id"], "session_id": session_id, "state": "starting" if not doc.get("finished_at") else "closed", "status": doc["status"], "cases": doc.get("cases", [])}
    if record["payload"].get("execution_kind") != "debug":
        raise ValueError("debug_session_not_found")
    if operation == "close":
        review_unknown = args.get("review_unknown", False)
        if type(review_unknown) is not bool:
            raise ValueError("resource_review_invalid")
        return _close(record, review_unknown=review_unknown)
    if operation in {"status", "wait"} and record.get("status") in scout_record_store.TERMINAL:
        retained = dict(record.get("summary") or {})
        node = get_registry().get_node(str(record.get("node_id") or ""))
        if node is not None and node.alive and node.send and _owned_by_node_account(node, require_user_id(), str(record.get("sn") or "")):
            try:
                retained.update(_call(node, "debug.status", {**{k: v for k, v in args.items() if k != "terminal_only"}, **_scope(record, node)},
                                      run_id=record["task_id"], sn=record["sn"], platform=record["payload"]["platform"]))
            except DebugCallError:
                retained["detail_availability"] = "unavailable"
        else:
            retained["detail_availability"] = "unavailable"
        return {**retained, "task_id": record["task_id"], "session_id": session_id,
                "status": record["status"], "state": "closed", "debug_state": "closed", "sealed": True,
                "execution_stopped": scout_record_store.stop_evidence_confirmed(record),
                "formal_runs": run_store.debug_formal_runs(session_id),
                **({"next_version": int(retained.get("summary_version") or 0),
                    "changed": int(retained.get("summary_version") or 0) > args.get("after_version", 0),
                    "wait_timed_out": False, **({"terminal_only": True} if args.get("terminal_only") else {})}
                   if operation == "wait" else {})}
    if operation == "checkpoint_get" and record.get("status") in scout_record_store.TERMINAL:
        node = get_registry().get_node(str(record.get("node_id") or ""))
        if node is None or not node.alive or not node.send or not _owned_by_node_account(node, require_user_id(), str(record.get("sn") or "")):
            raise DebugCallError("debug_node_unavailable", "debug_node_unavailable")
    else:
        node, record = _wait_control_node(record, require_user_id())
    sheet_binding = None
    if operation == "execute":
        from mino_nexus.assistant.task_sheet_results import bind_debug
        sheet_binding = bind_debug(require_user_id(), record["task_id"], session_id, {**args, **sheet_identity})
    params = {**{k: v for k, v in args.items() if k != "terminal_only"},
              **{key: record[key] for key in ("task_id", "attempt_id", "session_id")},
              "owner_user_id": wire_owner(record, node)}
    terminal_wait = operation == "wait" and args.get("terminal_only")
    if terminal_wait:
        params["terminal_only"] = True
    data = _call(node, "debug." + operation, params, run_id=record["task_id"], sn=record["sn"], platform=record["payload"]["platform"],
                 timeout=float(args.get("wait_timeout_sec", 20)) + 5 if operation == "wait" else 15)
    if terminal_wait and data.get("terminal_only") is not True:
        if not (data.get("sealed") or (data.get("command") or {}).get("state") == "completed"):
            raise ValueError("debug_terminal_wait_unsupported")
    data = normalize_incoming(record, data, node)
    from mino_nexus.assistant.task_sheet_results import capture_debug
    try:
        capture_debug(require_user_id(), record["task_id"], data)
    except Exception:
        # The Scout receipt is authoritative; its writeback projection is recoverable.
        data["sheet_result_receipt_pending"] = True
    if sheet_binding:
        data["sheet_result_binding"] = sheet_binding
    if operation == "status":
        data["formal_runs"] = run_store.debug_formal_runs(session_id)
    return {**data, "task_id": record["task_id"], "session_id": session_id}


def resolve_origin(app_id, reference, revision, env_profile):
    from mino_nexus.resources import scout_record_store
    from mino_nexus.casework import run_store
    if not isinstance(reference, dict) or set(reference) != {"session_id", "checkpoint_id"} or not all(isinstance(v, str) and v for v in reference.values()):
        raise ValueError("debug_origin_reference_invalid")
    import re
    if not re.fullmatch(r"[0-9a-fA-F]{40}", revision):
        raise ValueError("debug_origin_fixed_commit_required")
    record = scout_record_store.get(reference["session_id"])
    parent = run_store.get(record["task_id"]) if record else None
    if not parent or parent.get("app_id") != app_id or parent.get("env_profile") != env_profile or parent.get("execution_kind") != "debug":
        raise ValueError("debug_origin_scope_mismatch")
    summary = record.get("summary", {})
    if not summary.get("sealed") or summary.get("execution_stopped") is not True or summary.get("resource_isolated"):
        raise ValueError("debug_origin_stop_required")
    receipt = control(reference["session_id"], "checkpoint_get", {"checkpoint_id": reference["checkpoint_id"]})
    if receipt.get("validation_contract") != "case_lifecycle.v1":
        raise ValueError("debug_checkpoint_validation_required")
    return P.validate_debug_origin({key: receipt[key] for key in ("session_id", "checkpoint_id", "script_path", "workspace_hash", "script_hash", "stage", "dependency_hashes") if key in receipt})
