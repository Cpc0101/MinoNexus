from __future__ import annotations

from typing import Any


def execute_target_page(execute: dict[str, Any] | None) -> str:
    exe = execute if isinstance(execute, dict) else {}
    return str(exe.get("target_page") or exe.get("target_tab") or "").strip()
