"""只读逻辑块目录：解析目录行和默认键，不读取导航草稿或派发步骤。"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mino_nexus.models.nav_flow_block_catalog import NavFlowBlockCatalog

_BLOCK_META_PREFIX = "mino.block_meta.v1:"


def default_block_key_ref(block_id: str) -> str:
    bid = str(block_id or "").strip()
    slug = re.sub(r"[^\w]+", "_", bid).strip("_").lower()
    return f"operation.block.{slug or 'unknown'}"


def _pack_block_description(text: str, *, case_ids: list[str] | None = None) -> str:
    ids = [str(x).strip() for x in (case_ids or []) if str(x).strip()]
    if not ids:
        return str(text or "")
    import json

    return _BLOCK_META_PREFIX + json.dumps({"text": str(text or ""), "case_ids": ids}, ensure_ascii=False)


def _unpack_block_description(desc: str) -> tuple[str, list[str]]:
    raw = str(desc or "")
    if not raw.startswith(_BLOCK_META_PREFIX):
        return raw, []
    import json

    try:
        doc = json.loads(raw[len(_BLOCK_META_PREFIX) :])
    except json.JSONDecodeError:
        return raw, []
    if not isinstance(doc, dict):
        return raw, []
    return str(doc.get("text") or ""), [str(x) for x in (doc.get("case_ids") or []) if str(x).strip()]


# 文档 / catalog 示例里的短 id → 库内 block_id
BLOCK_ID_ALIASES: dict[str, str] = {
    "login_email": "fb.global.login",
    "email_web_login": "fb.global.login",
    "fb.global.login.email_web": "fb.global.login",
    "login": "fb.global.login",
}


def normalize_block_id(block_id: str) -> str:
    bid = str(block_id or "").strip()
    if not bid:
        return ""
    return BLOCK_ID_ALIASES.get(bid, bid)


def load_block_row(*, app_id: str, block_id: str) -> dict[str, Any] | None:
    from mino_nexus.core.database import SessionLocal
    from mino_nexus.models.nav_flow_block_catalog import GLOBAL_APP_ID, NavFlowBlockCatalog

    db = SessionLocal()
    try:
        app = str(app_id or "").strip()
        bid = normalize_block_id(block_id)
        if app and app != GLOBAL_APP_ID:
            row = (
                db.query(NavFlowBlockCatalog)
                .filter(NavFlowBlockCatalog.app_id == app, NavFlowBlockCatalog.block_id == bid)
                .first()
            )
            if row is not None and int(row.enabled or 0):
                return _row_dict(row)
        row = (
            db.query(NavFlowBlockCatalog)
            .filter(
                NavFlowBlockCatalog.app_id == GLOBAL_APP_ID,
                NavFlowBlockCatalog.block_id == bid,
            )
            .first()
        )
        if row is None or not int(row.enabled or 0):
            return None
        return _row_dict(row)
    finally:
        db.close()


def _row_dict(row: NavFlowBlockCatalog) -> dict[str, Any]:
    bid = str(row.block_id or "")
    ref = str(getattr(row, "key_ref", "") or "").strip() or default_block_key_ref(bid)
    desc_text, case_ids = _unpack_block_description(str(row.description or ""))
    return {
        "app_id": str(row.app_id or ""),
        "block_id": bid,
        "block_origin": str(row.block_origin or ""),
        "display_name": str(row.display_name or ""),
        "description": desc_text,
        "case_ids": case_ids,
        "steps_json": list(row.steps_json or []),
        "version": str(row.version or "v1"),
        "enabled": bool(int(row.enabled or 0)),
        "key_ref": ref,
        "dsl": f"【块:{bid}】" if bid else "",
    }


def list_catalog(*, app_id: str = "", channel: str = "") -> list[dict[str, Any]]:
    from mino_nexus.core.database import SessionLocal
    from mino_nexus.models.nav_flow_block_catalog import GLOBAL_APP_ID, NavFlowBlockCatalog

    db = SessionLocal()
    try:
        q = db.query(NavFlowBlockCatalog).filter(NavFlowBlockCatalog.enabled == 1)
        app = str(app_id or "").strip()
        if app and app != GLOBAL_APP_ID:
            q = q.filter(NavFlowBlockCatalog.app_id.in_([GLOBAL_APP_ID, app]))
        else:
            q = q.filter(NavFlowBlockCatalog.app_id == GLOBAL_APP_ID)
        rows = q.order_by(NavFlowBlockCatalog.block_id).all()
        out = [_row_dict(r) for r in rows]
        ch = str(channel or "").strip().lower()
        if ch:
            out = [r for r in out if _block_matches_channel(r, ch)]
        return out
    finally:
        db.close()


def _block_matches_channel(row: dict[str, Any], channel: str) -> bool:
    bid = str(row.get("block_id") or "")
    if bid.startswith("fb.global.login.") or bid in ("fb.global.login", "fb.global.system_dialog"):
        return True
    if channel == "web":
        return "email_web" in bid or ".web" in bid
    if channel in ("android", "ios"):
        return "email_web" not in bid
    return True
