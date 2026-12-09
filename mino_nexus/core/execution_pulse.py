"""Cooperative yield and lease checks shared by bounded execution pulses."""
from contextlib import contextmanager
from contextvars import ContextVar

_pulse = ContextVar("execution_pulse", default=None)
GROUPS_PER_PULSE = 4


class ExecutionYield(BaseException):
    """Unwind a pulse without turning a wait or retired claim into a case failure."""


@contextmanager
def bind(check, *, cursor=0):
    token = _pulse.set((check, cursor))
    try:
        yield
    finally:
        _pulse.reset(token)


def require_current():
    pulse = _pulse.get()
    if pulse is not None and not pulse[0]():
        raise ExecutionYield("reconciliation_claim_retired")


def yield_wait():
    require_current()
    if _pulse.get() is not None:
        raise ExecutionYield("execution_wait_pending")


def active():
    return _pulse.get() is not None


def cursor():
    pulse = _pulse.get()
    return pulse[1] if pulse else 0
