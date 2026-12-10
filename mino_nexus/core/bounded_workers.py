"""Independent thread admission; a timed-out await never frees a running worker."""
from __future__ import annotations

import asyncio
from concurrent.futures import Future
from queue import SimpleQueue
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
        if workers < 1:
            raise ValueError("worker capacity must be positive")
        self.name = name
        self._capacity = workers
        self._queue = SimpleQueue()
        self._threads = []
        self._inflight = 0
        self._closed = False
        self._lock = threading.Lock()
        self._active: dict[str, tuple[int, float, str]] = {}

    def _serve(self):
        while (item := self._queue.get()) is not None:
            future, callback = item
            if not future.set_running_or_notify_cancel():
                with self._lock:
                    self._inflight -= 1
                del item, future, callback
                continue
            try:
                value = callback()
            except BaseException as exc:
                with self._lock:
                    self._inflight -= 1
                future.set_exception(exc)
            else:
                with self._lock:
                    self._inflight -= 1
                future.set_result(value)
                del value
            finally:
                # The idle thread must not retain the previous call's context/result.
                del item, future, callback

    def _submit(self, callback):
        with self._lock:
            if self._closed or self._inflight >= self._capacity:
                raise WorkerOverloaded(self.name)
            if self._inflight == len(self._threads):
                thread = threading.Thread(target=self._serve, daemon=True,
                    name=f"{self.name}-{len(self._threads)}")
                thread.start()
                self._threads.append(thread)
            future = Future()
            self._inflight += 1
            self._queue.put((future, callback))
            return future

    def submit(self, fn, *args, label: str):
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

        return self._submit(invoke)

    async def run(self, fn, *args, timeout: float, label: str):
        submitted = self.submit(fn, *args, label=label)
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
        with self._lock:
            if not self._closed:
                self._closed = True
                for _ in self._threads:
                    self._queue.put(None)

    @property
    def drained(self):
        with self._lock:
            return not self._inflight

    def stats(self) -> dict:
        now = time.monotonic()
        with self._lock:
            oldest = max((now - started for _, started, _ in self._active.values()), default=0.0)
            return {
                "name": self.name,
                "capacity": self._capacity,
                "inflight": self._inflight,
                "active": len(self._active),
                "oldest_active_sec": round(oldest, 3),
            }


async def drain_pools(pools, *, timeout=5.0):
    for pool in pools:
        pool.close()
    deadline = time.monotonic() + timeout
    while not all(pool.drained for pool in pools):
        if time.monotonic() >= deadline:
            for pool in pools:
                pool.log_stacks()
            return False
        await asyncio.sleep(.025)
    return True
