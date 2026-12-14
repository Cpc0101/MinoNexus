from __future__ import annotations

import threading
from contextvars import copy_context

from mino_nexus.contract.ownership import (  # noqa: F401 — re-export
    current_user_id,
    execution_user,
    require_user_id,
)


def user_thread(*, target, args=(), kwargs=None, **options) -> threading.Thread:
    require_user_id()
    context = copy_context()
    return threading.Thread(target=context.run, args=(target, *args), kwargs=kwargs or {}, **options)
