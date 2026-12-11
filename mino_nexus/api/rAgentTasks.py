"""Authenticated Agent activity, independent of workflow and Scout verdicts."""
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from mino_nexus.api.deps import current_session
from mino_nexus.core.http_util import ok
from mino_nexus.assistant import agent_tasks

router = APIRouter(prefix="/agent-tasks", tags=["Agent tasks"])


class AgentTaskBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    category: str | None = None
    workflow_id: str | None = None
    affected_units: list[str] | None = None
    needed_answer: str | None = None
    independent_actions: list[str] | None = None
    conditions: str | None = None
    blocks_task: bool | None = None
    accepted: bool | None = None
    question_revision: int | None = None
    requirement_id: str | None = None
    app_id: str | None = None
    platform: str | None = None
    title: str | None = None
    resume_task_id: str | None = None
    scope: str | None = None
    intent: str | None = None
    environment: str | None = None
    phase: str | None = None
    activity_status: str | None = None
    activity_dependencies: dict[str, list[str]] | None = None
    activity_plan: list[str] | None = None
    next_action: str | None = None
    startup_delivered: bool | None = None
    include_readiness: bool | None = None
    project_id: str | None = None
    event_id: str | None = None
    status: str | None = None
    summary: str | None = None
    evidence: list[str] | None = None
    question_id: str | None = None
    question: str | None = None
    missing: str | None = None
    answer: str | None = None
    kind: str | None = None
    reference: str | None = None
    relation: str | None = None
    expected_revision: int | None = None


def _owner(session):
    uid = str(session.get("user_id") or "")
    if not uid:
        raise HTTPException(401, "请先登录")
    return uid


def _call(fn, *args):
    try:
        return ok(fn(*args))
    except (ValueError, KeyError, PermissionError) as exc:
        code = 404 if "not found" in str(exc).lower() else 403 if isinstance(exc, PermissionError) else 409
        raise HTTPException(code, str(exc)) from exc


@router.get("")
def list_agent_tasks(project_id: str = "", limit: int = Query(50, ge=1, le=100),
                     offset: int = Query(0, ge=0), view: str = "tasks", detail: str = "full", sess: dict = Depends(current_session)):
    return _call(agent_tasks.listing, _owner(sess), project_id, limit, offset, view, detail)


@router.get("/requirements/progress")
def requirement_progress(project_id: str, sess: dict = Depends(current_session)):
    from mino_nexus.assistant.requirement_board import board
    return _call(board, _owner(sess), project_id)


@router.get("/{task_id}")
def get_agent_task(task_id: str, sess: dict = Depends(current_session)):
    return _call(agent_tasks.get, _owner(sess), task_id)


@router.get("/{task_id}/events")
def get_agent_events(task_id: str, before_seq: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200),
                     after_seq: int | None = Query(None, ge=0), sess: dict = Depends(current_session)):
    return _call(agent_tasks.events, _owner(sess), task_id, before_seq, limit, after_seq)


@router.get('/{task_id}/inbox')
def get_inbox(task_id: str, after_seq: int = Query(0, ge=0), sess: dict = Depends(current_session)):
    return _call(agent_tasks.inbox, _owner(sess), task_id, after_seq)


@router.post("/{task_id}/{operation}")
def update_agent_task(task_id: str, operation: str, body: AgentTaskBody, sess: dict = Depends(current_session)):
    args = body.model_dump(exclude_unset=True)
    uid = _owner(sess)
    if operation == "target":
        from mino_nexus.assistant.requirement_board import bind
        return _call(bind, uid, task_id, args.get("requirement_id"), args.get("app_id"), args.get("platform"), args.get("environment"))
    if operation == "start":
        return _call(agent_tasks.create, uid, task_id, args.get("title"), args.get("project_id", ""), "external_agent", args.get("scope", ""), args.get("environment", ""), args.get("activity_plan"), args.get("activity_dependencies"), args.get("intent"), args.get("resume_task_id"), bool(args.get("include_readiness")))
    if operation == "link":
        return _call(agent_tasks.link, uid, task_id, args.get("kind"), args.get("reference"), args.get("relation"), args.get("event_id"), args.get("expected_revision"))
    if operation == "unlink":
        if args.get("expected_revision") is None:
            raise HTTPException(422, "expected_revision is required for association repair")
        return _call(agent_tasks.unlink, uid, task_id, args.get("kind"), args.get("reference"), args.get("event_id"), args.get("expected_revision"))
    if operation == "reconfigure":
        return _call(agent_tasks.reconfigure, uid, task_id, args)
    if operation == "resume":
        if args.get("expected_revision") is None:
            raise HTTPException(422, "expected_revision is required to resume a paused agent task")
        state = _call(agent_tasks.get, uid, task_id)["data"]
        if state["source"] == "nexus_agent":
            raise HTTPException(409, "Nexus Agent state is captured by its runtime; answer through the original request")
        return _call(agent_tasks.mutate, uid, task_id, "event", {
            **args,
            "status": "running",
            "summary": args.get("summary") or "Explicitly resumed paused agent task",
        })
    if operation not in {"event", "heartbeat", "question", "answer", "acknowledge", "verify_answer"}:
        raise HTTPException(404, "Unknown agent operation")
    state = _call(agent_tasks.get, uid, task_id)["data"]
    if state["source"] == "nexus_agent":
        raise HTTPException(409, "Nexus Agent state is captured by its runtime; answer through the original request")
    return _call(agent_tasks.mutate, uid, task_id, operation, args)
