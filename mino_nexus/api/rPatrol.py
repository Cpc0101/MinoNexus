from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from mino_nexus.api.deps import current_session, require_project_read, require_project_write
from mino_nexus.casework import patrol_store
from mino_nexus.core.http_util import ok
from mino_nexus.core.url_norm import canonical_origin
from mino_nexus.loop import patrol_scheduler
from mino_nexus.resources import project_members

router = APIRouter(prefix="/patrol", tags=["Patrol"])


class PatrolScheduleCreateRequest(BaseModel):
    project_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=200)
    requirement_uid: str = Field(default="", max_length=128)
    stage_tag: str = Field(default="patrol", max_length=32)
    interval_sec: int = Field(default=1800, ge=0)
    cron_expr: str = Field(default="", max_length=128)
    enabled: bool = True
    run_template: dict[str, Any] | None = None
    run_template_json: dict[str, Any] | None = None
    alert_policy: dict[str, Any] | None = None
    alert_policy_json: dict[str, Any] | None = None
    next_run_at: str | None = Field(default=None, max_length=64)


class PatrolScheduleUpdateRequest(BaseModel):
    project_id: str | None = Field(default=None, min_length=1, max_length=128)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    requirement_uid: str | None = Field(default=None, max_length=128)
    stage_tag: str | None = Field(default=None, max_length=32)
    interval_sec: int | None = Field(default=None, ge=0)
    cron_expr: str | None = Field(default=None, max_length=128)
    enabled: bool | None = None
    run_template: dict[str, Any] | None = None
    run_template_json: dict[str, Any] | None = None
    alert_policy: dict[str, Any] | None = None
    alert_policy_json: dict[str, Any] | None = None
    next_run_at: str | None = Field(default=None, max_length=64)


def _public_base_url(request: Request) -> str:
    configured = (os.environ.get("MINO_NEXUS_PUBLIC_URL") or os.environ.get("MINO_PUBLIC_URL") or "").strip()
    origin = canonical_origin(configured or str(request.base_url.replace(path="/")))
    return origin + request.scope.get("root_path", "") if origin else ""


def _require_existing_schedule(schedule_id: str) -> dict[str, Any]:
    existing = patrol_store.get_schedule(schedule_id)
    if existing is None:
        raise HTTPException(404, detail="Patrol schedule not found")
    return existing


@router.get("/schedules")
def list_schedules(
    project_id: str = Query(default=""),
    sess: dict[str, Any] = Depends(current_session),
):
    pid = project_id.strip()
    if pid:
        require_project_read(pid, sess)
        schedules = patrol_store.list_schedules(project_id=pid)
    else:
        visible = project_members.visible_project_ids(sess)
        schedules = patrol_store.list_schedules(
            owner_user_id=str(sess["user_id"]),
            project_ids=visible,
        )
    return ok({"schedules": schedules})


@router.post("/schedules")
def create_schedule(
    body: PatrolScheduleCreateRequest,
    sess: dict[str, Any] = Depends(current_session),
):
    pid = body.project_id.strip()
    require_project_write(pid, sess)
    payload = body.model_dump(exclude_none=True)
    payload["project_id"] = pid
    try:
        schedule = patrol_store.create_schedule(str(sess["user_id"]), payload)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    return ok({"schedule": schedule})


@router.put("/schedules/{schedule_id}")
def update_schedule(
    schedule_id: str,
    body: PatrolScheduleUpdateRequest,
    sess: dict[str, Any] = Depends(current_session),
):
    existing = _require_existing_schedule(schedule_id)
    require_project_write(existing["project_id"], sess)
    payload = body.model_dump(exclude_unset=True)
    if "project_id" in payload and payload["project_id"] is not None:
        new_pid = str(payload["project_id"]).strip()
        if new_pid != existing["project_id"]:
            require_project_write(new_pid, sess)
        payload["project_id"] = new_pid
    try:
        schedule = patrol_store.update_schedule(schedule_id, payload)
    except LookupError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    return ok({"schedule": schedule})


@router.delete("/schedules/{schedule_id}")
def delete_schedule(
    schedule_id: str,
    sess: dict[str, Any] = Depends(current_session),
):
    existing = _require_existing_schedule(schedule_id)
    require_project_write(existing["project_id"], sess)
    deleted = patrol_store.delete_schedule(schedule_id)
    return ok({"deleted": deleted, "schedule_id": schedule_id})


@router.post("/schedules/{schedule_id}/trigger")
def trigger_schedule(
    schedule_id: str,
    request: Request,
    sess: dict[str, Any] = Depends(current_session),
):
    existing = _require_existing_schedule(schedule_id)
    require_project_write(existing["project_id"], sess)
    try:
        result = patrol_scheduler.trigger_schedule(
            schedule_id,
            trigger_source="manual",
            public_base_url=_public_base_url(request),
        )
    except LookupError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    return ok(result)


@router.get("/schedules/{schedule_id}/history")
def schedule_history(
    schedule_id: str,
    limit: int = Query(default=20, ge=1, le=200),
    sess: dict[str, Any] = Depends(current_session),
):
    existing = _require_existing_schedule(schedule_id)
    require_project_read(existing["project_id"], sess)
    history = patrol_store.list_history(schedule_id, limit=limit)
    return ok({"schedule_id": schedule_id, "history": history})
