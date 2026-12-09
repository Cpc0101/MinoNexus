"""Startup recovery for persistent queue entries and existing Scout dispatches."""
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


def tick():
    """Bounded read scan; owned_job arbitrates with live and concurrent workers."""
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
        with execution_user(owner):
            worker = user_thread(target=_run_in_background, kwargs=dict(run_id=rid,
                package=doc.get('package') or '', playbook=doc.get('playbook') or {},
                provider_id=doc.get('provider_id') or ''), daemon=True, name='reconcile-' + rid)
            workers[rid] = worker
            worker.start()
    return workers
