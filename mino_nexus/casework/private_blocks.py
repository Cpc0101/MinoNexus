"""应用私有逻辑块的写入口。静态挖掘和反向指标由知识层提供。"""
from __future__ import annotations

from typing import Any

from mino_nexus.knowledge.private_block_metrics import (
    MAX_SEQUENCE, MIN_SEQUENCE, describe, reverse_metrics,  # noqa: F401
    MIN_CASES, SCHEMA, mine_private_blocks,
)


def seed_private_blocks(project_id: str, app_id: str, *, min_cases: int = MIN_CASES) -> dict[str, Any]:
    """把候选写入块目录（block_origin=app），已存在则更新步骤。"""
    from mino_nexus.navigation.atlas.nav_flow_block_catalog import upsert_app_block

    got = mine_private_blocks(project_id, app_id, min_cases=min_cases)
    written = []
    for row in got["candidates"]:
        saved = upsert_app_block(app_id=str(app_id or ""), block_id=row["block_id"],
                                 display_name=row["display_name"], description=row["description"],
                                 steps_json=row["steps"], version="v1", enabled=True,
                                 block_origin="app", case_ids=list(row.get("case_ids") or []))
        if saved:
            written.append({"block_id": row["block_id"], "case_count": row["case_count"],
                            "steps": len(row["steps"])})
    return {**got, "written": written, "written_count": len(written)}


def clear_private_blocks(project_id: str, app_id: str) -> dict[str, Any]:
    """清空 App 私有块，保留全局骨架；重新 seed 时避免旧候选堆积。"""
    from mino_nexus.navigation.atlas.nav_flow_block_catalog import delete_app_blocks

    removed = delete_app_blocks(str(app_id or ""), prefix="fb.app.")
    return {"schema": SCHEMA, "app_id": str(app_id or ""), "removed": removed}
