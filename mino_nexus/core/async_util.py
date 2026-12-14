from __future__ import annotations

import asyncio
import math
import time
from typing import Optional

_MAIN_LOOP: Optional[asyncio.AbstractEventLoop] = None
DEFAULT_SYNC_TIMEOUT_SEC = 3600.0


def set_main_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _MAIN_LOOP
    _MAIN_LOOP = loop


def run_sync(coro, *, timeout: float = DEFAULT_SYNC_TIMEOUT_SEC):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        if not math.isfinite(timeout) or timeout <= 0:
            coro.close()
            raise ValueError("sync_timeout_invalid")
        deadline = time.monotonic() + timeout
        started = False
        async def bounded():
            nonlocal started
            started = True
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("sync_bridge_deadline_exceeded")
                async with asyncio.timeout(remaining):
                    return await coro
            finally:
                coro.close()

        main = _MAIN_LOOP
        if main is not None and main.is_running():
            wrapper = bounded()
            try:
                fut = asyncio.run_coroutine_threadsafe(wrapper, main)
            except BaseException:
                wrapper.close()
                coro.close()
                raise
            try:
                return fut.result(timeout=max(0.0, deadline - time.monotonic()))
            except TimeoutError:
                fut.cancel()
                def close_unstarted():
                    if not started:
                        coro.close()
                main.call_soon_threadsafe(close_unstarted)
                raise
        return asyncio.run(bounded())
    coro.close()
    raise RuntimeError(
        "当前线程已有事件循环：请改用 dispatch_async / observe_async，"
        "不要在协程里调用同步壳"
    )
