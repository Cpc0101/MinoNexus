from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
import os
import threading
from pathlib import Path
from weakref import WeakSet
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.orm import Session, declarative_base, sessionmaker
from sqlalchemy.pool import QueuePool

from mino_nexus.core.paths import data_dir

DB_PATH = data_dir() / "mino.db"
SQLALCHEMY_DATABASE_URL = f"sqlite:///{DB_PATH}"


POOL_SIZE = 32
POOL_MAX_OVERFLOW = 32
POOL_TIMEOUT_SEC = 15.0
SQLITE_BUSY_TIMEOUT_MS = 30000
WAL_CHECKPOINT_TIMEOUT_SEC = 1.0
DATABASE_CLOSE_TIMEOUT_SEC = 3.0

_ENGINES = WeakSet()


def _set_sqlite_connection(dbapi_connection, connection_record):
    with closing(dbapi_connection.cursor()) as cursor:
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        mode = cursor.execute("PRAGMA journal_mode").fetchone()[0]
        if mode != "wal":
            mode = cursor.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if mode != "wal":
            raise RuntimeError("sqlite_wal_unavailable")
        cursor.execute("PRAGMA synchronous=NORMAL")
    connection_record.info["pid"] = os.getpid()


_BUSY_TIMEOUT_ON_RETURN = "mino_busy_timeout_on_return"


def override_sqlite_busy_timeout(connection, milliseconds: int) -> None:
    if type(milliseconds) is not int or not 0 <= milliseconds <= 2147483647:
        raise ValueError("sqlite_busy_timeout_invalid")
    info = connection.info
    if _BUSY_TIMEOUT_ON_RETURN not in info:
        info[_BUSY_TIMEOUT_ON_RETURN] = connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
    connection.exec_driver_sql(f"PRAGMA busy_timeout={milliseconds}")


def _restore_sqlite_busy_timeout(dbapi_connection, connection_record, reset_state):
    if connection_record is None or reset_state.terminate_only:
        return
    milliseconds = connection_record.info.pop(_BUSY_TIMEOUT_ON_RETURN, None)
    if milliseconds is not None:
        with closing(dbapi_connection.cursor()) as cursor:
            cursor.execute(f"PRAGMA busy_timeout={milliseconds}")


def _guard_sqlite_process(dbapi_connection, connection_record, connection_proxy):
    if connection_record.info.get("pid") != os.getpid():
        connection_record.dbapi_connection = connection_proxy.dbapi_connection = None
        raise DisconnectionError("sqlite_connection_belongs_to_another_process")


def _after_fork():
    for item in tuple(_ENGINES):
        item.dispose(close=False)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def _build_engine(*, pool_size=None, max_overflow=None, pool_timeout=None):
    url = f"sqlite:///{data_dir() / 'mino.db'}"
    from mino_nexus.core.sqlite_writer_observation import configured_factory
    arguments = {"check_same_thread": False, "timeout": SQLITE_BUSY_TIMEOUT_MS / 1000.0}
    try:
        factory = configured_factory()
    except Exception:
        factory = None
    if factory is not None:
        arguments["factory"] = factory
    eng = create_engine(
        url,
        connect_args=arguments,
        poolclass=QueuePool,
        pool_size=POOL_SIZE if pool_size is None else pool_size,
        max_overflow=POOL_MAX_OVERFLOW if max_overflow is None else max_overflow,
        pool_timeout=POOL_TIMEOUT_SEC if pool_timeout is None else pool_timeout,
        pool_use_lifo=True,
    )
    event.listen(eng, "connect", _set_sqlite_connection)
    event.listen(eng, "checkout", _guard_sqlite_process)
    event.listen(eng, "reset", _restore_sqlite_busy_timeout)
    _ENGINES.add(eng)
    return eng


def dedicated_writer_engine():
    return _build_engine(pool_size=1, max_overflow=0, pool_timeout=.2)


engine = _build_engine()


def _build_auth_reader():
    reader = _build_engine(pool_size=4, max_overflow=4, pool_timeout=3.0)
    @event.listens_for(reader, "connect")
    def read_only(connection, _):
        with closing(connection.cursor()) as cursor:
            cursor.execute("PRAGMA query_only=ON")
    return reader


auth_reader = _build_auth_reader()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

_model_loader = None


def register_model_loader(fn) -> None:
    global _model_loader
    _model_loader = fn


def _load_models() -> None:
    if _model_loader is None:
        raise RuntimeError("models_not_registered：入口需先 import mino_nexus.models")
    _model_loader()

_ready = False
_booting = False
_boot_lock = threading.RLock()


def get_db() -> Iterator[Session]:
    ensure_db()
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope(*, immediate: bool = False) -> Iterator[Session]:
    from mino_nexus.core.callback_scope import callback_boundary, require_callback_current
    with callback_boundary():
        ensure_db()
        db = SessionLocal()
        try:
            if immediate:
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            yield db
            require_callback_current()
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()


_schema_lock = threading.Lock()


def ensure_store_schema(ready: set[str], migrate) -> None:
    ensure_db()
    with _schema_lock:
        path = Path(engine.url.database or ":memory:").resolve()
        try:
            stat = path.stat()
            key = f"{path}:{id(engine.pool)}:{stat.st_dev}:{stat.st_ino}"
        except FileNotFoundError:
            key = None
        if key in ready:
            return
        with session_scope(immediate=True) as db:
            migrate(db)
        ready.clear()
        if key:
            ready.add(key)


_bootstrap_hook = None


def register_bootstrap(fn) -> None:
    global _bootstrap_hook
    _bootstrap_hook = fn


def ensure_db() -> None:
    if not _ready:
        with _boot_lock:
            _initialize_db()


def _initialize_db() -> None:
    global _ready, _booting
    if _ready or _booting:
        return
    _booting = True
    try:
        _load_models()

        from mino_nexus.core.schema_contract import initialize_current_schema
        initialize_current_schema(engine, Base.metadata)
        if _bootstrap_hook is None:
            raise RuntimeError("bootstrap_not_registered：入口需先 import mino_nexus.startup")

        _bootstrap_hook()
        _ready = True
    finally:
        _booting = False


def checkpoint_wal():
    import sqlite3

    with closing(sqlite3.connect(DB_PATH, timeout=WAL_CHECKPOINT_TIMEOUT_SEC)) as db:
        return db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0


def close_database() -> bool:
    engine.dispose()
    auth_reader.dispose()
    return checkpoint_wal()


async def close_database_on_shutdown() -> bool:
    loop = asyncio.get_running_loop()
    result = loop.create_future()

    def complete(value, error):
        if result.done():
            return
        if error is None:
            result.set_result(value)
        else:
            result.set_exception(error)

    def close():
        try:
            value, error = close_database(), None
        except Exception as exc:
            value, error = False, exc
        try:
            loop.call_soon_threadsafe(complete, value, error)
        except RuntimeError:
            pass

    threading.Thread(target=close, name="sqlite-close", daemon=True).start()
    async with asyncio.timeout(DATABASE_CLOSE_TIMEOUT_SEC):
        return await result


def rebind_sqlite_to_data_dir() -> None:
    global engine, auth_reader, SessionLocal, DB_PATH, SQLALCHEMY_DATABASE_URL, _ready, _booting
    with _boot_lock:
        try:
            engine.dispose()
            auth_reader.dispose()
        except Exception:
            pass
        DB_PATH = data_dir() / "mino.db"
        SQLALCHEMY_DATABASE_URL = f"sqlite:///{DB_PATH}"
        engine = _build_engine()
        auth_reader = _build_auth_reader()
        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        _ready = False
        _booting = False
