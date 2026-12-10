"""A bounded, single-worker timer with no pending executor queue."""
from __future__ import annotations

from dataclasses import dataclass, field
from math import inf
from threading import Condition, Event, Thread, current_thread
from time import monotonic
from typing import Callable


@dataclass(eq=False)
class Deadline:
    callback: Callable
    due: float
    priority: float
    order: int
    cancelled: Event = field(default_factory=Event)


class DeadlineWorker:
    def __init__(self, name: str, capacity: int):
        self._name = name
        self._capacity = capacity
        self._condition = Condition()
        self._entries: set[Deadline] = set()
        self._thread = None
        self._running = None
        self._sequence = 0
        self._stopping = False

    def start(self):
        with self._condition:
            self._stopping = False

    def reserve(self, callback, *, delay=inf, priority=0):
        with self._condition:
            if self._stopping or len(self._entries) >= self._capacity:
                return None
            self._sequence += 1
            entry = Deadline(callback, monotonic() + delay, priority, self._sequence)
            self._entries.add(entry)
            self._condition.notify()
            if self._thread is None:
                try:
                    self._thread = Thread(target=self._run, name=self._name, daemon=True)
                    self._thread.start()
                except RuntimeError:
                    self._thread = None
                    self._entries.remove(entry)
                    return None
            return entry

    def arm(self, entry, *, delay=0, priority=0):
        with self._condition:
            if entry not in self._entries:
                return False
            entry.due, entry.priority = monotonic() + delay, priority
            self._condition.notify()
            return True

    def revoke(self, entry):
        entry.cancelled.set()
        self.detach(entry)

    def detach(self, entry):
        """Remove timer admission; an already running callback may finish its fenced closeout."""
        with self._condition:
            self._entries.discard(entry)
            self._condition.notify()

    def close(self, timeout=1.0):
        with self._condition:
            self._stopping = True
            for entry in self._entries:
                entry.cancelled.set()
            if self._running is not None:
                self._running.cancelled.set()
            self._entries.clear()
            worker = self._thread
            self._condition.notify_all()
        if worker is not None and worker is not current_thread():
            worker.join(timeout)
        return worker is None or not worker.is_alive()

    def _run(self):
        try:
            while True:
                with self._condition:
                    while True:
                        if self._stopping or not self._entries:
                            self._thread = None
                            return
                        now = monotonic()
                        entry = min((item for item in self._entries if item.due <= now),
                                    key=lambda item: (item.priority, item.due, item.order), default=None)
                        if entry is not None:
                            entry.due = inf
                            self._running = entry
                            break
                        due = min(item.due for item in self._entries)
                        self._condition.wait(None if due == inf else max(0.0, due - now))
                if not entry.cancelled.is_set():
                    try:
                        entry.callback(entry)
                    except Exception:
                        import logging
                        logging.getLogger(__name__).exception("%s timer failed", self._name)
                        self.revoke(entry)
                with self._condition:
                    self._running = None
        finally:
            with self._condition:
                if self._thread is current_thread():
                    self._thread = None
