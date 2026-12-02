"""Independent thread admission; a timed-out await never frees a running worker."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextvars
import logging
import sys
import threading
import time
import traceback
from uuid import uuid4


def _stack_locations(frame):
    stack = traceback.extract_stack(frame, limit=24) if frame is not None else []
    return " > ".join(f"{row.filename}:{row.lineno}:{row.name}" for row in stack)


def log_default_worker_stacks():
    frames = sys._current_frames()
    workers = [thread for thread in threading.enumerate() if thread.name.startswith("asyncio_")]
    logger = logging.getLogger(__name__)
    logger.warning("callback_worker_timeout default_workers=%s", len(workers))
    for worker in workers[:32]:
        logger.warning("callback_worker_stack thread=%s stack=%s", worker.name,
                       _stack_locations(frames.get(worker.ident)))


class WorkerOverloaded(RuntimeError):
    pass


class WorkerDeadline(TimeoutError):
    pass


class BoundedWorkers:
    def __init__(self, name: str, workers: int):
        self.name = name
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=name)
        self._slots = threading.BoundedSemaphore(workers)
        self._lock = threading.Lock()
        self._active: dict[str, tuple[int, float, str]] = {}

    async def run(self, fn, *args, timeout: float, label: str):
        if not self._slots.acquire(blocking=False):
            raise WorkerOverloaded(self.name)
        context = contextvars.copy_context()
        call_id = uuid4().hex

        def invoke():
            with self._lock:
                self._active[call_id] = (threading.get_ident(), time.monotonic(), label)
            try:
                return context.run(fn, *args)
            finally:
                with self._lock:
                    self._active.pop(call_id, None)

        try:
            submitted = self._executor.submit(invoke)
        except BaseException:
            self._slots.release()
            raise
        submitted.add_done_callback(lambda _: self._slots.release())
        wrapped = asyncio.wrap_future(submitted)
        # Client cancellation/deadline leaves the thread and its admission intact.
        wrapped.add_done_callback(lambda future: None if future.cancelled() else future.exception())
        try:
            return await asyncio.wait_for(asyncio.shield(wrapped), timeout)
        except asyncio.TimeoutError as exc:
            if wrapped.done():
                # A worker's own TimeoutError is not an admission deadline.
                return wrapped.result()
            self.log_stacks()
            raise WorkerDeadline(self.name) from exc

    def log_stacks(self):
        with self._lock:
            active = list(self._active.items())
        frames = sys._current_frames()
        logger = logging.getLogger(__name__)
        for call_id, (thread_id, started, label) in active:
            frame = frames.get(thread_id)
            # No source text, locals, arguments, credentials or payloads.
            locations = _stack_locations(frame)
            logger.warning("worker_deadline pool=%s call=%s operation=%s elapsed=%.3f stack=%s",
                           self.name, call_id, label, time.monotonic() - started, locations)

    def close(self):
        self._executor.shutdown(wait=False, cancel_futures=True)
