"""Bounded, coalesced last-use telemetry; never participates in authentication."""
from threading import Lock

from sqlalchemy import bindparam, or_, update


class TokenUsage:
    def __init__(self, limit=4096, interval_sec=60):
        self._lock = Lock()
        self._pending = {}
        self._limit = limit
        self._interval = interval_sec

    def observe(self, token_hash, persisted_at, now):
        if now - int(persisted_at or 0) < self._interval:
            return
        with self._lock:
            if token_hash in self._pending or len(self._pending) < self._limit:
                self._pending[token_hash] = max(now, self._pending.get(token_hash, 0))

    def flush(self, table):
        from mino_nexus.core.database import session_scope

        with self._lock:
            pending, self._pending = self._pending, {}
        if not pending:
            return
        stamp = bindparam("usage_timestamp")
        seen = table.c.last_used_at
        statement = update(table).where(
            table.c.token_hash == bindparam("usage_hash"),
            or_(seen.is_(None), seen < stamp),
        ).values(last_used_at=stamp)
        try:
            with session_scope() as db:
                db.execute(statement, [{"usage_hash": key, "usage_timestamp": value}
                                       for key, value in pending.items()])
        except Exception:
            for key, value in pending.items():
                self.observe(key, 0, value)
            raise
