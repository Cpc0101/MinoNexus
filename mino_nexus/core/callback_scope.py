"""Optional callback transaction fence; ordinary requests have no transport scope."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar

_factory = ContextVar("callback_transaction_fence", default=None)
_connection = ContextVar("authenticated_callback_connection", default=None)


@contextmanager
def bind_callback_scope(factory, *, connection=None):
    token = _factory.set(factory)
    binding = _connection.set(connection)
    try:
        yield
    finally:
        _connection.reset(binding)
        _factory.reset(token)


def current_connection():
    return _connection.get()


def callback_boundary():
    factory = _factory.get()
    return factory() if factory is not None else nullcontext()


def require_callback_current():
    with callback_boundary():
        pass
