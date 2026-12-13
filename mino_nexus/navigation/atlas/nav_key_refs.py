"""导航键默认引用：纯 slug 规则，主键真源仍在 casework。"""
from __future__ import annotations

import re

from mino_nexus.catalog.flow_block_rows import default_block_key_ref  # noqa: F401


def default_screen_key_ref(state_id: str) -> str:
    sid = str(state_id or "").strip()
    slug = re.sub(r"[^\w]+", "_", sid).strip("_").lower()
    return f"operation.nav.{slug or 'unknown'}"
