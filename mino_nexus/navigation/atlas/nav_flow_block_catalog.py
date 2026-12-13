"""解析通用逻辑块 + 应用 override。"""
from __future__ import annotations

from typing import Any

from mino_nexus.catalog.flow_block_resolution import get_overrides, resolve_effective_steps  # noqa: F401
from mino_nexus.catalog.flow_block_rows import (
    BLOCK_ID_ALIASES, list_catalog, load_block_row,  # noqa: F401
    _pack_block_description, _row_dict, normalize_block_id,
)
from mino_nexus.models.nav_flow_block_catalog import GLOBAL_APP_ID, NavFlowBlockCatalog


def save_overrides(app_id: str, overrides: list[dict[str, Any]], *, updated_by: str = "") -> list[dict[str, Any]]:
    app = str(app_id or "").strip()
    if not app:
        return []
    clean = [x for x in overrides if isinstance(x, dict)]
    from mino_nexus.navigation.atlas import nav_calibration_store as calib

    doc = calib.read_draft(app) or {}
    meta = dict(doc.get("meta") or {})
    meta["flow_block_overrides"] = clean
    doc["meta"] = meta
    calib.save_draft(app, doc, updated_by=updated_by or "flow_block_overrides")
    return clean


def is_global_display_flow_block(block: dict[str, Any]) -> bool:
    bid = str(block.get("flow_block_id") or "").strip()
    origin = str(block.get("block_origin") or "").strip()
    if origin == "global_catalog":
        return True
    if bid.startswith("fb.global."):
        return True
    return False


def strip_global_flow_blocks_from_doc(doc: dict[str, Any] | None) -> dict[str, Any]:
    """Studio 架构图：去掉通用逻辑块分段，避免与应用 flow_blocks 混淆。"""
    if not isinstance(doc, dict):
        return {}
    out = dict(doc)
    meta = dict(out.get("meta") or {})
    blocks = meta.get("flow_blocks")
    if isinstance(blocks, list):
        kept = [b for b in blocks if isinstance(b, dict) and not is_global_display_flow_block(b)]
        meta["flow_blocks"] = kept
        if kept:
            meta["flow_block_display_count"] = len(
                [b for b in kept if len(b.get("state_ids") or []) >= 2]
            )
        else:
            meta.pop("flow_block_display_count", None)
    layout = meta.get("studio_layout")
    if isinstance(layout, dict):
        states = layout.get("states")
        if isinstance(states, dict):
            for sid, pos in list(states.items()):
                if not isinstance(pos, dict):
                    continue
                bid = str(pos.get("flow_block_id") or "")
                if bid.startswith("fb.global."):
                    pos = dict(pos)
                    pos["flow_block_id"] = ""
                    states[sid] = pos
    out["meta"] = meta
    return out


def upsert_global_block(
    *,
    block_id: str,
    display_name: str = "",
    description: str = "",
    steps_json: list[dict[str, Any]] | None = None,
    version: str = "v1",
    enabled: bool = True,
    key_ref: str = "",
) -> dict[str, Any]:
    raise ValueError("logic_write_stopped")
    from mino_nexus.core.database import SessionLocal

    from mino_nexus.navigation.atlas.nav_key_refs import default_block_key_ref

    bid = str(block_id or "").strip()
    if not bid:
        return {}
    resolved_ref = str(key_ref or "").strip() or default_block_key_ref(bid)
    db = SessionLocal()
    try:
        row = (
            db.query(NavFlowBlockCatalog)
            .filter(
                NavFlowBlockCatalog.app_id == GLOBAL_APP_ID,
                NavFlowBlockCatalog.block_id == bid,
            )
            .first()
        )
        if row is None:
            row = NavFlowBlockCatalog(
                app_id=GLOBAL_APP_ID,
                block_id=bid,
                block_origin="global_catalog",
                display_name=display_name or bid,
                description=description or "",
                steps_json=list(steps_json or []),
                version=version,
                enabled=1 if enabled else 0,
                key_ref=resolved_ref,
            )
            db.add(row)
        else:
            if display_name:
                row.display_name = display_name
            if description:
                row.description = description
            if steps_json is not None:
                row.steps_json = list(steps_json)
            if version:
                row.version = version
            row.enabled = 1 if enabled else 0
            if key_ref or not str(getattr(row, "key_ref", "") or "").strip():
                row.key_ref = resolved_ref
        db.commit()
        db.refresh(row)
        return _row_dict(row)
    finally:
        db.close()


def upsert_app_block(
    *,
    app_id: str,
    block_id: str,
    display_name: str = "",
    description: str = "",
    steps_json: list[dict[str, Any]] | None = None,
    version: str = "v1",
    enabled: bool = True,
    key_ref: str = "",
    block_origin: str = "app",
    case_ids: list[str] | None = None,
) -> dict[str, Any]:
    """App 私有块：从用例拓扑沉淀，不进 global 骨架。"""
    raise ValueError("logic_write_stopped")
    from mino_nexus.core.database import SessionLocal
    from mino_nexus.navigation.atlas.nav_key_refs import default_block_key_ref

    app = str(app_id or "").strip()
    bid = normalize_block_id(block_id)
    if not app or app == GLOBAL_APP_ID or not bid:
        return {}
    resolved_ref = str(key_ref or "").strip() or default_block_key_ref(bid)
    packed_desc = _pack_block_description(description, case_ids=case_ids)
    db = SessionLocal()
    try:
        row = (
            db.query(NavFlowBlockCatalog)
            .filter(NavFlowBlockCatalog.app_id == app, NavFlowBlockCatalog.block_id == bid)
            .first()
        )
        if row is None:
            row = NavFlowBlockCatalog(
                app_id=app, block_id=bid, block_origin=block_origin,
                display_name=display_name or bid, description=packed_desc,
                steps_json=list(steps_json or []), version=version,
                enabled=1 if enabled else 0, key_ref=resolved_ref,
            )
            db.add(row)
        else:
            if display_name:
                row.display_name = display_name
            if description or case_ids:
                row.description = packed_desc
            if steps_json is not None:
                row.steps_json = list(steps_json)
            if version:
                row.version = version
            if block_origin:
                row.block_origin = block_origin
            row.enabled = 1 if enabled else 0
            if key_ref or not str(getattr(row, "key_ref", "") or "").strip():
                row.key_ref = resolved_ref
        db.commit()
        db.refresh(row)
        return _row_dict(row)
    finally:
        db.close()


def delete_app_blocks(app_id: str, *, prefix: str = "fb.app.") -> int:
    """删除某个 App 的私有块（从用例拓扑重新沉淀时用）。"""
    from mino_nexus.core.database import SessionLocal
    from mino_nexus.models.nav_flow_block_catalog import NavFlowBlockCatalog

    app = str(app_id or "").strip()
    if not app:
        return 0
    db = SessionLocal()
    try:
        q = db.query(NavFlowBlockCatalog).filter(
            NavFlowBlockCatalog.app_id == app,
            NavFlowBlockCatalog.block_origin == "app",
        )
        if prefix:
            q = q.filter(NavFlowBlockCatalog.block_id.like(prefix + "%"))
        rows = q.all()
        for row in rows:
            db.delete(row)
        db.commit()
        return len(rows)
    finally:
        db.close()
