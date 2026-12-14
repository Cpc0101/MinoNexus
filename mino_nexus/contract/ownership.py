from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

_user: ContextVar[str] = ContextVar("execution_user", default="")


def current_user_id() -> str:
    return _user.get()


def require_user_id(user_id: str | None = None) -> str:
    uid = str(user_id or current_user_id()).strip()
    if not uid:
        raise PermissionError("缺少执行账号，已拒绝执行")
    if current_user_id() and uid != current_user_id():
        raise PermissionError("执行账号不匹配")
    return uid


@contextmanager
def execution_user(user_id: str) -> Iterator[str]:
    uid = require_user_id(user_id)
    token = _user.set(uid)
    try:
        yield uid
    finally:
        _user.reset(token)


def bind_user(user_id: str) -> object:
    return _user.set(str(user_id or ""))


def reset_user(token: object) -> None:
    _user.reset(token)  # type: ignore[arg-type]
