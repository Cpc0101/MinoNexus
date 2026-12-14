from __future__ import annotations

from typing import Any

from mino_nexus.catalog.flow_block_rows import list_catalog, load_block_row, normalize_block_id


def get_overrides(app_id: str) -> list[dict[str, Any]]:
    app = str(app_id or "").strip()
    if not app:
        return []
    from mino_nexus.resources.nav_fsm_reader import load, read_draft

    try:
        doc = read_draft(app) or load(app, version="v1") or {}
    except Exception:  # noqa: BLE001 - 覆盖校准不可读不能拖垮块目录
        doc = {}
    meta = doc.get("meta") if isinstance(doc.get("meta"), dict) else {}
    raw = meta.get("flow_block_overrides")
    if not isinstance(raw, list):
        return []
    return [x for x in raw if isinstance(x, dict)]


def resolve_effective_steps(*, app_id: str, block_id: str) -> list[dict[str, Any]]:
    from mino_nexus.models.nav_flow_block_catalog import GLOBAL_APP_ID

    app = str(app_id or "").strip()
    base = load_block_row(app_id=GLOBAL_APP_ID, block_id=normalize_block_id(block_id))
    if not base and app and app != GLOBAL_APP_ID:
        own = load_block_row(app_id=app, block_id=normalize_block_id(block_id))
        if own and str(own.get("app_id") or "") == app:
            return [dict(s) for s in (own.get("steps_json") or []) if isinstance(s, dict)]
    if not base:
        return []
    steps = [dict(s) for s in (base.get("steps_json") or []) if isinstance(s, dict)]
    skip: set[str] = set()
    for ov in get_overrides(app_id):
        if str(ov.get("global_block_id") or "") != block_id:
            continue
        for sid in ov.get("skip_step_ids") or []:
            skip.add(str(sid))
        repl = ov.get("steps")
        if isinstance(repl, list) and repl:
            steps = [dict(s) for s in repl if isinstance(s, dict)]
    if skip:
        steps = [s for s in steps if str(s.get("id") or "") not in skip]
    return steps


def dispatchable_block_ids(*, app_id: str = "") -> list[str]:
    out: list[str] = []
    for row in list_catalog(app_id=str(app_id or "")):
        bid = str(row.get("block_id") or "").strip()
        if not bid or bid in out:
            continue
        try:
            steps = resolve_effective_steps(app_id=str(app_id or ""), block_id=bid)
        except Exception:  # noqa: BLE001 - 单个坏块不能清空整个菜单
            continue
        if steps:
            out.append(bid)
    return sorted(out)
