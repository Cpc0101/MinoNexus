"""Startup recovery for persistent queue entries and existing Scout dispatches."""
from collections import OrderedDict
from threading import Lock
from time import monotonic as _clock

from mino_nexus.casework import run_store
from mino_nexus.core.log import SLog
from mino_nexus.platform.identity import execution_user, user_thread
from mino_nexus.resources.scout_record_store import resumable_task_ids


def start_recovered_runs():
    """Start one coordinator per persisted task, never bulk-release its live resources."""
    from mino_nexus.loop.case_exec import _run_in_background

    checked = []
    for state in ('running', 'queued'):
        offset = 0
        while True:
            page = run_store._fetch_payloads(limit=80, offset=offset, status=state)
            if not page:
                break
            checked.extend(doc['run_id'] for doc in page)
            offset += len(page)
    workers = {}
    for run_id in dict.fromkeys([*checked, *resumable_task_ids()]):
        doc = run_store.get(run_id)
        if not run_store.task_is_live(doc) or not doc.get("owner_user_id"):
            continue
        with execution_user(doc["owner_user_id"]):
            thread = user_thread(target=_run_in_background, kwargs={"run_id": run_id, "package": doc.get("package") or "",
                "playbook": doc.get("playbook") or {}, "provider_id": doc.get("provider_id") or "", "recovery": True},
                daemon=True, name="recovered-" + run_id)
            workers[run_id] = thread
            thread.start()
    if workers:
        SLog.i("RunRecovery", f"恢复 {len(workers)} 个原跑批协调器")
    return workers


_cursor = 0
_scheduler_guard = Lock()
_inflight = set()
_backoff = OrderedDict()
MAX_RECOVERY_WORKERS = 2
BACKOFF_CAP = 512


def _scheduled(doc):
    from mino_nexus.loop.case_exec import _run_in_background
    rid = doc['run_id']
    try:
        _run_in_background(run_id=rid, package=doc.get('package') or '',
                           playbook=doc.get('playbook') or {}, provider_id=doc.get('provider_id') or '',
                           recovery=True, recovery_probe=True)
    finally:
        with _scheduler_guard:
            _inflight.discard(rid)
            attempt = min(6, _backoff.get(rid, (0, 0))[0] + 1)
            _backoff[rid] = (attempt, _clock() + min(60, 2 ** attempt))
            _backoff.move_to_end(rid)
            while len(_backoff) > BACKOFF_CAP:
                _backoff.popitem(last=False)


def tick():
    """Read-only bounded scan; at most two nonblocking recovery claims in flight."""
    global _cursor
    from mino_nexus.casework.worker_checkpoint import current
    from mino_nexus.casework.job_owner import owned_job_active
    from mino_nexus.loop.case_exec import _run_in_background
    rows = []
    for state in ('running', 'queued'):
        rows.extend(run_store._fetch_payloads(limit=40, offset=_cursor, status=state))
    _cursor = _cursor + 40 if len(rows) >= 40 else 0
    workers = {}
    for doc in rows:
        rid, owner = doc['run_id'], doc.get('owner_user_id')
        if not owner or not current(doc) or owned_job_active(_run_in_background, owner, rid):
            continue
        with _scheduler_guard:
            if len(_inflight) >= MAX_RECOVERY_WORKERS:
                break
            if rid in _inflight or _backoff.get(rid, (0, 0))[1] > _clock():
                continue
            _inflight.add(rid)
            try:
                with execution_user(owner):
                    worker = user_thread(target=_scheduled, args=(doc,), daemon=True, name='reconcile-' + rid)
                    workers[rid] = worker
                    worker.start()
            except BaseException:
                _inflight.discard(rid)
                raise
    return workers
