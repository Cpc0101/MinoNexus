from __future__ import annotations

import uuid
from datetime import datetime


def prefixed(prefix: str, hex_len: int = 0) -> str:
    body = uuid.uuid4().hex if hex_len <= 0 else uuid.uuid4().hex[:hex_len]
    return f"{prefix}{body}"


def serial(existing: list[str], prefix: str) -> str:
    highest = 0
    width = len(prefix)
    for raw in existing:
        text = str(raw or "")
        tail = text[width:] if text.startswith(prefix) else ""
        if tail.isdigit():
            highest = max(highest, int(tail))
    number = highest + 1
    body = f"{number:03d}" if number < 1000 else str(number)
    return prefix + body


def task_id(when: datetime | None = None) -> str:
    when = when or datetime.now()
    return "CR" + when.strftime("%y%m%d%H%M%S") + f"{when.microsecond // 1000:03d}"
