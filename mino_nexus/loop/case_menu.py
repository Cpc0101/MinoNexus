from __future__ import annotations

from typing import Any

from mino_nexus.catalog.skill_channel import canonical_cap


def case_menu_ids(ctx: Any, phase: str) -> set[str]:
    from mino_nexus.runtime.menu import available_menu_brief

    if ctx is None:
        return set()
    extra: list[str] = []
    if getattr(ctx, "allow_model_recovery", False):
        pass
    rows = available_menu_brief(
        ctx,
        audience="case",
        phase=str(phase or "do"),
        platform=str(getattr(ctx, "platform", "") or ""),
        extra_ids=extra,
    )
    return {canonical_cap(str(row.get("id") or "")) for row in rows if str(row.get("id") or "").strip()}
