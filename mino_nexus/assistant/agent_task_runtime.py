"""Capture real Nexus entry points; external local work requires explicit events."""
import asyncio
import json
from mino_nexus.contract.agent_question_policy import internal_question
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import logging
from threading import Lock
from time import monotonic
from uuid import uuid4
from mino_nexus.assistant import agent_tasks as tasks
from mino_nexus.core.deadline_worker import DeadlineWorker

current = ContextVar("agent_task", default=None)
HEARTBEAT_INTERVAL_SEC = 20
HEARTBEAT_MAX_INTERVAL_SEC = 60
_BOARD = DeadlineWorker("agent-task-heartbeat", 256)
_BOARD_ENGINE = None
_BOARD_GUARD = Lock()
_BOARD_USERS = {}


def start_board_heartbeat():
    _BOARD.start()


def close_board_heartbeat():
    global _BOARD_ENGINE
    stopped = _BOARD.close()
    if stopped and _BOARD_ENGINE is not None:
        _BOARD_ENGINE.dispose()
        _BOARD_ENGINE = None
    with _BOARD_GUARD:
        _BOARD_USERS.clear()
    return stopped


def _touch_board(owner, task_id, handle):
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from mino_nexus.core.database import DB_PATH, dedicated_writer_engine, ensure_db, override_sqlite_busy_timeout

    global _BOARD_ENGINE
    ensure_db()
    if _BOARD_ENGINE is None or str(_BOARD_ENGINE.url.database) != str(DB_PATH):
        if _BOARD_ENGINE is not None:
            _BOARD_ENGINE.dispose()
        _BOARD_ENGINE = dedicated_writer_engine()
    with Session(_BOARD_ENGINE, autoflush=False) as db:
        override_sqlite_busy_timeout(db.connection(), 75)
        db.execute(text("BEGIN IMMEDIATE"))
        if handle.cancelled.is_set():
            return False
        keep = tasks.touch_heartbeat(owner, task_id, db=db)
        db.flush()
        if handle.cancelled.is_set():
            return False
        db.commit()
        return keep


@contextmanager
def _board_heartbeat(owner, task_id):
    key = owner, task_id
    delay = HEARTBEAT_INTERVAL_SEC

    def pulse(handle):
        nonlocal delay
        try:
            keep = _touch_board(owner, task_id, handle)
        except (KeyError, PermissionError, ValueError):
            keep = False
        except Exception:
            logging.getLogger(__name__).warning("Agent task heartbeat failed: %s", task_id, exc_info=True)
            delay = min(delay * 2, HEARTBEAT_MAX_INTERVAL_SEC)
            keep = True
        else:
            delay = HEARTBEAT_INTERVAL_SEC
        if keep:
            _BOARD.arm(handle, delay=delay)
        else:
            _BOARD.revoke(handle)

    with _BOARD_GUARD:
        handle, users = _BOARD_USERS.get(key, (None, 0))
        if handle is None:
            handle = _BOARD.reserve(pulse, delay=delay)
        if handle is not None:
            _BOARD_USERS[key] = handle, users + 1
        else:
            logging.getLogger(__name__).warning("Agent task heartbeat capacity exhausted")
    try:
        yield
    finally:
        if handle is not None:
            with _BOARD_GUARD:
                current_handle, users = _BOARD_USERS.get(key, (None, 0))
                if current_handle is handle:
                    if users == 1:
                        del _BOARD_USERS[key]
                        _BOARD.revoke(handle)
                    else:
                        _BOARD_USERS[key] = handle, users - 1


@contextmanager
def bound(owner, task_id, heartbeat=False):
    tasks.get(owner, task_id)
    token = current.set((owner, task_id))
    try:
        if heartbeat:
            with _board_heartbeat(owner, task_id):
                yield
        else:
            yield
    finally:
        current.reset(token)


def _event(owner, task_id, summary, status):
    return tasks.mutate(owner, task_id, "event", {"event_id": uuid4().hex, "summary": summary, "status": status})


def observe_links(owner, task_id, args, outcome):
    if not outcome.ok:
        return
    # A lookup is an activity, not evidence that its objects belong to this task.
    linked_tools = {"agent.workflow.init", "agent.workflow.bootstrap", "agent.workflow.start",
                    "agent.workflow.finish", "agent.workflow.plan", "agent.workflow.execution",
                    "agent.workflow.draft", "agent.workflow.report", "agent.workflow.context",
                    "agent.workflow.finding", "agent.workflow.resolve", "agent.workflow.dependency",
                    "agent.workflow.schedule", "case.run", "debug.case", "debug.case.execute"}
    name = outcome.tool_id.replace("_", ".")
    if name not in linked_tools or (name == "agent.workflow.execution" and (args.get("execution") or {}).get("action") == "query"):
        return
    data = outcome.data if isinstance(outcome.data, dict) else {}
    if isinstance(data.get("data"), dict):
        data = data["data"]
    project_id = args.get("project_id")
    if args.get("app_id"):
        try:
            from mino_nexus.resources.project_store import require_app
            project_id = require_app(str(args["app_id"])).get("project_id")
        except (KeyError, ValueError, PermissionError):
            pass
    if project_id:
        try:
            tasks.assign_project(owner, task_id, str(project_id))
        except (KeyError, ValueError, PermissionError):
            pass
    execution_id = data.get("task_id") or data.get("run_id")
    if isinstance(outcome.data, str) and outcome.tool_id == "case.run":
        execution_id = outcome.data
    refs = [("workflow", args.get("workflow_id") or data.get("workflow_id")), ("execution", execution_id),
            ("debug", data.get("session_id"))]
    for kind, reference in refs:
        if reference:
            try:
                tasks.link(owner, task_id, kind, str(reference))
            except Exception:
                # A tool receipt is not proof that every returned reference is an owned object.
                continue


_PAUSED_ALLOWED_TOOLS = frozenset({
    "nexus_resolve",
    "agent.workflow.finish",
    "agent.workflow.report",
})


def _begin_tracked_tool(spec, owner, args):
    binding = current.get()
    if not binding or str(spec.get("id", "")).startswith("agent.task."):
        return None
    if binding[0] != owner:
        raise PermissionError("Agent execution identity mismatch")
    task_id = binding[1]
    call_id, started = uuid4().hex, monotonic()
    name = str(spec.get("id") or "unknown")
    tasks.tool_begin(owner, task_id, call_id, name, str(spec.get("title") or name),
                     allow_paused=spec.get("risk") == "read" or name in _PAUSED_ALLOWED_TOOLS, args=args)
    return task_id, call_id, name, started


def _fail_tracked_tool(owner, tracked):
    if tracked is None:
        return
    task_id, call_id, name, started = tracked
    try:
        tasks.tool_end(owner, task_id, call_id, name, False, round((monotonic() - started) * 1000))
    except Exception:
        logging.getLogger(__name__).exception("Agent failed call recording failed: %s/%s", task_id, call_id)


def _finish_tracked_tool(owner, tracked, args, outcome):
    if tracked is None:
        return
    task_id, call_id, name, started = tracked
    try:
        data = outcome.data if isinstance(outcome.data, dict) else {}
        from mino_nexus.contract.agent_startup import progress_action
        startup_progress = None
        if not outcome.ask and progress_action(name, outcome.args or args):
            known = tasks.get(owner, task_id)['startup_protocol']['workflow_ids']
            workflow = (outcome.args or args).get('workflow_id') or data.get('workflow_id')
            if not workflow and len(known) == 1:
                workflow = known[0]
            if workflow:
                startup_progress = {'workflow_id': str(workflow)}
        tasks.tool_end(owner, task_id, call_id, name, bool(outcome.ok), round((monotonic() - started) * 1000),
                       int(outcome.status or 0), str(data.get("reason_code") or data.get("code") or ""),
                       progress=startup_progress)
        observe_links(owner, task_id, outcome.args or args, outcome)
        if outcome.ask and not internal_question(outcome.field) and tasks.get(owner, task_id)["source"] != "nexus_agent":
            tasks.mutate(owner, task_id, "question", {"event_id": call_id + ":question", "question_id": call_id,
                         "question": str(outcome.ask)[:2000], "missing": str(outcome.field or "")[:2000]})
    except Exception:
        # The action already returned; losing its receipt must not cause a replay.
        logging.getLogger(__name__).exception("Agent tool receipt recording failed: %s/%s", task_id, call_id)



def tracked_tool(call, spec, args, *, owner):
    tracked = _begin_tracked_tool(spec, owner, args)
    try:
        outcome = call()
    except BaseException:
        _fail_tracked_tool(owner, tracked)
        raise
    _finish_tracked_tool(owner, tracked, args, outcome)
    return outcome


async def tracked_tool_async(call, spec, args, *, owner):
    if current.get() is None:
        return await call()
    start = asyncio.create_task(asyncio.to_thread(_begin_tracked_tool, spec, owner, args))
    try:
        tracked = await asyncio.shield(start)
    except asyncio.CancelledError:
        # A stopped await may have committed tool_begin in the worker.
        try:
            tracked = await start
        except Exception:
            tracked = None
        await asyncio.to_thread(_fail_tracked_tool, owner, tracked)
        raise
    try:
        outcome = await call()
    except BaseException:
        await asyncio.to_thread(_fail_tracked_tool, owner, tracked)
        raise
    await asyncio.to_thread(_finish_tracked_tool, owner, tracked, args, outcome)
    return outcome


def _end_standalone(uid, task_id, ok, summary):
    """A standalone MCP task must never stay active after its call returned or raised."""
    try:
        state = tasks.get(uid, task_id)
        if state["reported_status"] in {"running", "waiting_tool"} and not state["active_calls"]:
            _event(uid, task_id, summary, "completed" if ok else "failed")
    except Exception:
        logging.getLogger(__name__).exception("MCP task closeout recording failed: %s", task_id)


def _paused_error(exc):
    if str(exc) == "agent_task_stop_target_not_bound":
        return _binding_error(str(exc), "停止目标不属于当前暂停任务，本次操作未开始",
                              action="核对原任务看板和已绑定的 run/session，不要取消其他任务")
    return _binding_error("agent_task_paused", "任务已暂停，本次操作未开始",
                          action="保留原任务；仅在明确恢复时读取当前 revision 后调用 agent_task_resume")


def _binding_error(code, message, state=None, *, action=None):
    payload = {"reason_code": code, "message": message, "operation_started": False,
               "required_action": action or "agent_task_start(include_readiness=true) → 核验当前workflow绑定并直接推进，在回复中自然附带 board_url；不得只登记/查询后结束"}
    if state:
        payload.update({key: state[key] for key in ("task_id", "board_url", "startup_message", "requires_visible_startup")})
    return {"isError": True, "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}


def _check_binding(uid, name, supplied, guarded):
    if guarded and not supplied:
        return _binding_error("agent_task_binding_required", "正式测试及工作流动作必须绑定业务任务；不得创建独立调用代替任务看板")
    if not supplied:
        return None
    try:
        state = tasks.get(uid, str(supplied))
    except (ValueError, KeyError, PermissionError):
        return _binding_error("agent_task_binding_invalid", "任务不存在或不属于当前账号，请提供原业务任务 ID")
    if state["reported_status"] in tasks.TERMINAL or state["source"] == "tool_call":
        return _binding_error("agent_task_binding_invalid", "不能绑定已结束任务或独立调用", state)
    if name in {"debug_case_execute", "case_run"} and state["source"] == "external_agent":
        flows = state["presentation"].get("workflows", [])
        if not flows or flows[0]["source_status"] == "drafting":
            return _binding_error("case_source_not_locked", "人工用例未锁定：先补写并发布源用例，再机器回读锁定；不能绕过后直接测试", state)
    return None


def _add_task_reference(uid, task_id, result):
    for content in result.get("content", []):
        if content.get("type") == "text":
            try:
                payload = json.loads(content["text"])
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict):
                payload["agent_task_id"] = task_id
                try:
                    state = tasks.get(uid, task_id)
                    payload.update({key: state[key] for key in ("board_url", "startup_message", "requires_visible_startup", "startup_protocol", "answer_inbox")})
                except Exception:
                    payload["agent_board_sync_failed"] = True
                    logging.getLogger(__name__).exception("MCP task reference recording failed: %s", task_id)
                content["text"] = json.dumps(payload, ensure_ascii=False)
                break
    return result


def tracked_mcp(fn):
    @wraps(fn)
    def wrapper(uid, name, args):
        if name.startswith("agent_task_") or uid == "system:probe":
            return fn(uid, name, args)
        args = dict(args) if isinstance(args, dict) else {}
        from mino_nexus.contract.agent_task_policy import optional_task, requires_task
        guarded = requires_task(name)
        supplied = args.pop("agent_task_id", "")
        rejected = _check_binding(uid, name, supplied, guarded)
        if rejected is not None:
            return rejected
        if not supplied and not guarded:
            if optional_task(name):
                return fn(uid, name, args)
            from mino_nexus.assistant.assistant_tools import tool_by_function_name
            spec = tool_by_function_name(name)
            if spec and spec.get("risk") == "read":
                return fn(uid, name, args)
        if supplied:
            task_id = str(supplied)
            standalone = False
        else:
            task_id = "MCP-" + uuid4().hex
            tasks.create(uid, task_id, "MCP: " + name[:450], source="tool_call")
            standalone = True
        try:
            with bound(uid, task_id, heartbeat=True):
                result = fn(uid, name, args)
        except (ValueError, PermissionError) as exc:
            if standalone:
                _end_standalone(uid, task_id, False, "MCP 调用被拒绝")
            if isinstance(exc, tasks.PausedBeforeTool):
                return _paused_error(exc)
            return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
        except Exception:
            if standalone:
                _end_standalone(uid, task_id, False, "MCP 调用异常结束")
            raise
        if standalone:
            _end_standalone(uid, task_id, not result.get("isError"), "MCP 调用已返回")
        return _add_task_reference(uid, task_id, result)
    return wrapper


def tracked_mcp_wait(fn):
    @wraps(fn)
    async def wrapper(uid, name, args):
        from mino_nexus.contract.agent_task_policy import requires_task

        args = dict(args)
        supplied = args.pop("agent_task_id", "")
        guarded = requires_task(name)
        if guarded:
            raise ValueError("async_wait_tool_invalid")
        if not supplied:
            return await fn(uid, name, args)
        rejected = await asyncio.to_thread(_check_binding, uid, name, supplied, guarded)
        if rejected is not None:
            return rejected
        task_id = str(supplied)
        token = current.set((uid, task_id))

        try:
            with _board_heartbeat(uid, task_id):
                result = await fn(uid, name, args)
        except (ValueError, PermissionError) as exc:
            if isinstance(exc, tasks.PausedBeforeTool):
                return _paused_error(exc)
            return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
        finally:
            current.reset(token)
        return await asyncio.to_thread(_add_task_reference, uid, task_id, result)
    return wrapper


def _finish_result(owner, task_id, result):
    request = ((result.get("card") or {}).get("request") or {})
    if request:
        tasks.bind_request(owner, task_id, request)
    if request.get("state") == "cancelled":
        _event(owner, task_id, "原请求已取消", "cancelled")
    elif request.get("question", {}).get("field") in {"session_id", "client_request_id", "attempt_id"}:
        _event(owner, task_id, "内部调用前置条件缺失；无需用户回答，Agent 需恢复执行上下文", "paused")
    elif request.get("question", {}).get("field"):
        tasks.mutate(owner, task_id, "question", {"event_id": "request:" + request["id"] + ":" + str(request["revision"]),
                     "question_id": "request:" + request["id"] + ":" + str(request["revision"]),
                     "question": str(result.get("answer") or "Please complete the pending request")[:2000], "missing": request["question"]["field"]})
    else:
        failed = bool(result.get("model_error") or result.get("runtime_stop") or (result.get("card") or {}).get("status") in {"blocked", "uncertain"})
        _event(owner, task_id, "Agent 本轮处理已结束", "failed" if failed else "completed")
    if result.get("task_id"):
        try:
            tasks.link(owner, task_id, "execution", result["task_id"])
        except (ValueError, PermissionError):
            pass
    state = tasks.get(owner, task_id)
    result["agent_board_url"] = state["board_url"]
    if state["board_url"]:
        result["answer"] = str(result.get("answer") or "") + "\n\n实时任务看板：" + state["board_url"]
    result["agent_task_id"] = task_id
    return result


def _record_result(owner, task_id, result):
    try:
        return _finish_result(owner, task_id, dict(result))
    except Exception:
        # An unreconciled ledger remains open; the returned operation is not replayed.
        logging.getLogger(__name__).exception("Agent closeout recording failed: %s", task_id)
        return {**result, "agent_task_id": task_id, "agent_board_sync_failed": True}


def tracked_agent(fn):
    @wraps(fn)
    def wrapper(**kwargs):
        if current.get():
            return fn(**kwargs)
        owner = kwargs["user_id"]
        from mino_nexus.assistant import assistant_conversation as conversation
        origin = conversation.origin_for(kwargs.get("channel", ""), kwargs.get("chat_id", ""),
                                         kwargs.get("node_id", ""), kwargs.get("reply_ctx") or {})
        pending = conversation.pending_for(origin, reply_to=str((kwargs.get("inbound") or {}).get("reply_to") or ""))
        task_id = tasks.for_request(owner, pending["id"]) if pending else ""
        existing = bool(task_id)
        task_id = task_id or "AG-" + uuid4().hex
        if not existing:
            tasks.create(owner, task_id, str(kwargs.get("text") or "Agent request")[:500], source="nexus_agent")
        with bound(owner, task_id, heartbeat=True):
            try:
                return _record_result(owner, task_id, fn(**kwargs))
            except BaseException:
                try:
                    _event(owner, task_id, "Agent 本轮处理中断", "failed")
                except Exception:
                    logging.getLogger(__name__).exception("Agent failure recording failed: %s", task_id)
                raise
    return wrapper


def tracked_resume(fn):
    @wraps(fn)
    def wrapper(request_id, revision, patch, **kwargs):
        from mino_nexus.platform.identity import require_user_id
        owner = require_user_id()
        task_id = tasks.for_request(owner, request_id)
        if not task_id:
            return fn(request_id, revision, patch, **kwargs)
        # Original request processing validates revision before any answer is acknowledged.
        nested = current.get() == (owner, task_id)
        with bound(owner, task_id, heartbeat=True):
            prior_questions = {q["question_id"] for q in tasks.get(owner, task_id)["questions"] if q["status"] == "open"}
            result = fn(request_id, revision, patch, **kwargs)
            try:
                state = tasks.get(owner, task_id)
                for question in state["questions"]:
                    if question["status"] == "open" and question["question_id"] in prior_questions:
                        tasks.mutate(owner, task_id, "answer", {"event_id": uuid4().hex,
                                     "question_id": question["question_id"], "answer": "答案已通过原请求提交"})
                        tasks.mutate(owner, task_id, "acknowledge", {"event_id": uuid4().hex,
                                     "question_id": question["question_id"]})
            except Exception:
                logging.getLogger(__name__).exception("Agent answer recording failed: %s", task_id)
            return result if nested else _record_result(owner, task_id, result)
    return wrapper
