from __future__ import annotations

from typing import Any

from mino_nexus.catalog.flow_block_resolution import dispatchable_block_ids  # noqa: F401

TAG = "block_dispatch"


def recovery_block_ids() -> list[str]:
    from mino_nexus.catalog.flow_block_seed import RECOVERY_RULE_BLOCKS

    return sorted(set(RECOVERY_RULE_BLOCKS.values()))


def is_block_dispatchable(block_id: str, *, app_id: str = "") -> bool:
    from mino_nexus.catalog.flow_block_rows import load_block_row

    row = load_block_row(app_id=str(app_id or ""), block_id=str(block_id or ""))
    return bool(row and row.get("enabled") and row.get("steps_json"))


def resolve_block_steps(block_id: str, *, app_id: str = "") -> list[dict[str, Any]]:
    from mino_nexus.catalog.flow_block_resolution import resolve_effective_steps

    return list(resolve_effective_steps(app_id=str(app_id or ""), block_id=str(block_id or "")) or [])


def run_block(
    block_id: str,
    *,
    ctx: Any,
    router: Any,
    run_id: str = "",
    purpose: str = "plan_action",
    target_package: str = "",
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from mino_nexus.loop.event_interpreter import run_block as _run_block

    out = _run_block(block_id, ctx=ctx, router=router, run_id=run_id, purpose=purpose,
                     target_package=target_package, params=params)
    out.setdefault("block_id", str(block_id or ""))
    return out
