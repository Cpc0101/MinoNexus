"""Best-effort cross-thread invalidation for bounded, loop-local waiters."""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import contextmanager
from contextvars import Context
from dataclasses import dataclass, field
import threading

MAX_WAITERS = 128
MAX_OWNER_WAITERS = 32


class WaitCapacity(RuntimeError):
    pass


@dataclass
class _LoopWaiters:
    events: set[asyncio.Event] = field(default_factory=set)
    scheduled: bool = False


class WaitSignals:
    def __init__(self):
        self._lock = threading.Lock()
        self._topics: dict[tuple, dict[asyncio.AbstractEventLoop, _LoopWaiters]] = {}
        self._owners = Counter()
        self._active = 0

    @contextmanager
    def subscribe(self, owner: str, *topics: tuple):
        topics = tuple(dict.fromkeys(topics))
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        with self._lock:
            if self._active >= MAX_WAITERS or self._owners[owner] >= MAX_OWNER_WAITERS:
                raise WaitCapacity("wait_capacity_exhausted")
            self._active += 1
            self._owners[owner] += 1
            for topic in topics:
                self._topics.setdefault(topic, {}).setdefault(loop, _LoopWaiters()).events.add(event)
        try:
            yield event
        finally:
            with self._lock:
                self._active -= 1
                self._owners[owner] -= 1
                if not self._owners[owner]:
                    del self._owners[owner]
                for topic in topics:
                    loops = self._topics[topic]
                    bucket = loops[loop]
                    bucket.events.discard(event)
                    if not bucket.events:
                        del loops[loop]
                    if not loops:
                        del self._topics[topic]

    def publish(self, topic: tuple):
        with self._lock:
            schedule = [(loop, bucket) for loop, bucket in self._topics.get(topic, {}).items()
                        if not bucket.scheduled]
            for _, bucket in schedule:
                bucket.scheduled = True
        for loop, bucket in schedule:
            try:
                loop.call_soon_threadsafe(self._signal, bucket, context=Context())
            except RuntimeError:  # A terminated loop has no active receiver.
                with self._lock:
                    bucket.scheduled = False

    def _signal(self, bucket):
        with self._lock:
            bucket.scheduled = False
            events = tuple(bucket.events)
        for event in events:
            event.set()


signals = WaitSignals()
