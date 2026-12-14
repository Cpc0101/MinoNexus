from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from mino_nexus.core.http_util import ok
from mino_nexus.api.deps import app_maintainer, current_session, require_packs_writer
from mino_nexus.navigation.atlas.nav_flow_block_catalog import (
    get_overrides,
    list_catalog,
    load_block_row,
    save_overrides,
    upsert_global_block,
)
from mino_nexus.models.nav_flow_block_catalog import GLOBAL_APP_ID

router = APIRouter(prefix="/flow-blocks", tags=["FlowBlocks"])


class FlowBlockOverrideRow(BaseModel):
    global_block_id: str = ""
    mode: str = "inherit"
    steps: list[dict[str, Any]] = Field(default_factory=list)
    skip_step_ids: list[str] = Field(default_factory=list)


class FlowBlockOverridesBody(BaseModel):
    overrides: list[FlowBlockOverrideRow] = Field(default_factory=list)


class FlowBlockCatalogWriteBody(BaseModel):
    display_name: str = ""
    description: str = ""
    steps_json: list[dict[str, Any]] = Field(default_factory=list)
    version: str = "v1"
    enabled: bool = True
    key_ref: str = ""


@router.get("")
def list_flow_blocks(_sess: dict = Depends(current_session)):
    from mino_nexus.resources.case_resource_key_catalog import catalog_payload

    slots_by_block: dict[str, list[dict[str, Any]]] = {}
    for ent in catalog_payload().get("entries") or []:
        if not isinstance(ent, dict):
            continue
        bid = str(ent.get("block_id") or "").strip()
        if bid and isinstance(ent.get("slots"), list):
            slots_by_block[bid] = list(ent["slots"])
    items = []
    for row in list_catalog():
        bid = str(row.get("block_id") or "")
        items.append({
            "id": bid,
            "name": str(row.get("display_name") or bid),
            "enabled": bool(row.get("enabled", True)),
            "slots": slots_by_block.get(bid) or [],
        })
    return ok({"items": items})


@router.get("/catalog")
def get_flow_block_catalog(
    channel: str = "",
    _sess: dict = Depends(current_session),
):
    return ok({
        "items": list_catalog(channel=str(channel or "").strip()),
        "app_id": GLOBAL_APP_ID,
    })


@router.get("/catalog/{block_id}")
def get_flow_block_catalog_one(block_id: str, _sess: dict = Depends(current_session)):
    row = load_block_row(app_id=GLOBAL_APP_ID, block_id=str(block_id or "").strip())
    if not row:
        raise HTTPException(status_code=404, detail="block not found")
    return ok(row)


@router.put("/catalog/{block_id}")
def put_flow_block_catalog(
    block_id: str,
    body: FlowBlockCatalogWriteBody,
    _sess: dict = Depends(require_packs_writer),
):
    row = upsert_global_block(
        block_id=str(block_id or "").strip(),
        display_name=body.display_name,
        description=body.description,
        steps_json=list(body.steps_json or []),
        version=str(body.version or "v1"),
        enabled=bool(body.enabled),
        key_ref=str(body.key_ref or "").strip(),
    )
    if not row:
        raise HTTPException(status_code=400, detail="invalid block_id")
    return ok(row)


@router.get("/apps/{app_id}/overrides")
def get_app_flow_block_overrides(app_id: str, _sess: dict = Depends(current_session)):
    return ok({"app_id": app_id, "overrides": get_overrides(app_id)})


@router.put("/apps/{app_id}/overrides", dependencies=[Depends(app_maintainer)])
def put_app_flow_block_overrides(
    app_id: str,
    body: FlowBlockOverridesBody,
    sess: dict = Depends(current_session),
):
    rows = [r.model_dump() for r in (body.overrides or [])]
    saved = save_overrides(
        app_id,
        rows,
        updated_by=str(sess.get("username") or sess.get("user_id") or ""),
    )
    return ok({"app_id": app_id, "overrides": saved})
