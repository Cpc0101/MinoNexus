from __future__ import annotations

from typing import Any, Callable

_sinks: list[Callable[[dict], None]] = []


def register_event_sink(sink: Callable[[dict], None]) -> None:
    if sink not in _sinks:
        _sinks.append(sink)


def publish_event(payload: dict[str, Any]) -> None:
    for sink in tuple(_sinks):
        sink(payload)
