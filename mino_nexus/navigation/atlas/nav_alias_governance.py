from __future__ import annotations

from typing import Any

APP_GOVERNANCE: dict[str, list[dict[str, Any]]] = {}


def apply_governance_to_doc(app_id: str, doc: dict[str, Any]) -> tuple[dict[str, Any], int]:
    return doc, 0


def upgrade_app_alias_governance(app_id: str | None = None) -> int:
    return 0
