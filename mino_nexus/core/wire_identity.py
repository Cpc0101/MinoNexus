from __future__ import annotations

import threading
import time

from mino_nexus.core.protocol import Execute

_LOCK = threading.RLock()
_AUXILIARY_STEP = -(time.time_ns() // 1000)


def next_auxiliary_step_idx(run_id: str = "") -> int:
    global _AUXILIARY_STEP
    with _LOCK:
        _AUXILIARY_STEP -= 1
        return _AUXILIARY_STEP


def assign_execute_identity(request: Execute) -> None:
    global _AUXILIARY_STEP
    with _LOCK:
        if not request.run_id and request.device_hint.get("execution_mode") == "v5":
            raise ValueError("V5 EXECUTE 缺少 run_id")
        if request.step_idx == -1:
            request.step_idx = next_auxiliary_step_idx(request.run_id)
        elif request.step_idx < -1:
            _AUXILIARY_STEP = min(request.step_idx, _AUXILIARY_STEP)
