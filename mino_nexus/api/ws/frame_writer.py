"""One bounded outbound frame stream per accepted WebSocket."""
from __future__ import annotations

import asyncio

SEND_TIMEOUT_SEC = 12.0
CLOSE_TIMEOUT_SEC = 2.0
MAX_PENDING_FRAMES = 64


class FrameUnavailable(ConnectionError):
    pass


class FrameWriter:
    def __init__(self, socket):
        self._socket = socket
        self._lock = asyncio.Lock()
        self._pending = set()
        self._stopped = False
        self._close_task = None

    async def send(self, raw, *, current=None):
        if self._stopped or len(self._pending) >= MAX_PENDING_FRAMES:
            raise FrameUnavailable("websocket_writer_unavailable")

        async def write():
            async with asyncio.timeout(SEND_TIMEOUT_SEC):
                async with self._lock:
                    if self._stopped or (current is not None and not current()):
                        raise FrameUnavailable("websocket_session_retired")
                    await self._socket.send_text(raw)

        task = asyncio.create_task(write())
        self._pending.add(task)
        try:
            await task
        except asyncio.CancelledError:
            if self._stopped:
                raise FrameUnavailable("websocket_session_retired") from None
            raise
        finally:
            self._pending.discard(task)

    def stop(self):
        self._stopped = True
        for task in tuple(self._pending):
            task.cancel()

    async def close(self, *, code, reason):
        if self._close_task is None:
            self.stop()

            async def close_frame():
                try:
                    async with asyncio.timeout(CLOSE_TIMEOUT_SEC):
                        async with self._lock:
                            await self._socket.close(code=code, reason=reason)
                except Exception:
                    # The transport may already be gone or ASGI may have closed it.
                    pass

            self._close_task = asyncio.create_task(close_frame())
        await asyncio.shield(self._close_task)
