"""Reuse a lock for a key while any borrower still holds a strong reference."""
from threading import Lock, RLock
from weakref import WeakValueDictionary


class KeyedLocks:
    def __init__(self):
        self._guard = Lock()
        self._locks = WeakValueDictionary()

    def get(self, key):
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = RLock()
                self._locks[key] = lock
            return lock

    def __len__(self):
        with self._guard:
            return len(self._locks)
