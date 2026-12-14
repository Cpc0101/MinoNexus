from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from mino_nexus.api.deps import current_session
from mino_nexus.core.http_util import ok
from mino_nexus.resources import node_forward

router = APIRouter(prefix="/forward", tags=["Forward"])


class ForwardBody(BaseModel):

    model_config = ConfigDict(extra="forbid")

    capability_id: str = Field(min_length=1, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)
    sn: str = Field(default="", max_length=256)
    node_id: str = Field(default="", max_length=128)
    platform: str = Field(default="", max_length=32)
    timeout_sec: float = Field(default=60.0, ge=1.0, le=1800.0)
    executor_order: list[str] = Field(default_factory=list)
    selected_impl: dict[str, Any] = Field(default_factory=dict)
    session_id: str = Field(default="", max_length=128)


class RouterBody(BaseModel):

    model_config = ConfigDict(extra="forbid")

    sn: str = Field(default="", max_length=256)
    node_id: str = Field(default="", max_length=128)


def _raise(exc: node_forward.ForwardError) -> None:
    detail: dict[str, Any] = {
        "code": exc.code, "message": exc.message, **exc.detail,
    }
    if exc.status in (409,):
        detail["retryable"] = True
    raise HTTPException(status_code=exc.status, detail=detail)


@router.post("/call")
async def forward_call(body: ForwardBody, sess: dict = Depends(current_session)):
    uid = str(sess.get("user_id") or "")
    if not uid:
        raise HTTPException(status_code=401, detail="请先登录")
    try:
        result = await node_forward.forward_async(
            capability_id=body.capability_id,
            params=body.params,
            sn=body.sn,
            node_id=body.node_id,
            platform=body.platform,
            timeout_sec=body.timeout_sec,
            executor_order=body.executor_order,
            selected_impl=body.selected_impl,
            user_id=uid,
            session_id=body.session_id,
        )
    except node_forward.ForwardError as exc:
        _raise(exc)
    return ok(result, msg=result.get("summary") or "已完成")


@router.post("/resolve")
async def forward_resolve(body: RouterBody, sess: dict = Depends(current_session)):
    uid = str(sess.get("user_id") or "")
    if not uid:
        raise HTTPException(status_code=401, detail="请先登录")
    try:
        return ok(await node_forward.resolve_async(sn=body.sn, node_id=body.node_id, user_id=uid))
    except node_forward.ForwardError as exc:
        _raise(exc)
