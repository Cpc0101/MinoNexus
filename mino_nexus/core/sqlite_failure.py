"""Bounded SQLite failure coordinates without SQL, parameters or frame locals."""
from __future__ import annotations

import sqlite3

from sqlalchemy.exc import TimeoutError as PoolTimeout


def failure_coordinates(exc: BaseException) -> str:
    original = getattr(exc, 'orig', exc)
    if not isinstance(original, sqlite3.Error):
        return ''
    code = getattr(original, 'sqlite_errorcode', None)
    code = str(code) if type(code) is int else 'unknown'
    locations = []
    frame = exc.__traceback__
    while frame is not None:
        path = frame.tb_frame.f_code.co_filename.replace('\\', '/')
        if '/mino_nexus/' in path:
            suffix = path.rsplit('/mino_nexus/', 1)[1]
            # Coordinates are source filenames only; never arbitrary filenames,
            # source lines, exception text, SQL, locals or execution identities.
            if suffix != 'core/sqlite_writer_observation.py' and all(part.isidentifier() for part in suffix.removesuffix('.py').split('/')) and suffix.endswith('.py'):
                locations.append(f'{suffix}:{frame.tb_lineno}')
        frame = frame.tb_next
    return f'sqlite_code={code} locations={",".join(reversed(locations[-2:])) or "unknown"} holder=unknown'


def is_busy(exc: BaseException) -> bool:
    original = getattr(exc, 'orig', exc)
    code = getattr(original, 'sqlite_errorcode', None)
    return isinstance(original, sqlite3.Error) and type(code) is int and code & 255 in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}



def is_contention(exc: BaseException) -> bool:
    return isinstance(exc, PoolTimeout) or is_busy(exc)
