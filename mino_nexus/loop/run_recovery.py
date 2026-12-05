"""Startup recovery for persistent queue entries and existing Scout dispatches."""
from mino_nexus.casework import run_store
from mino_nexus.core.log import SLog
from mino_nexus.platform.identity import execution_user, user_thread
from mino_nexus.resources.scout_record_store import resumable_task_ids


def start_recovered_runs():
    """Start one coordinator per persisted task, never bulk-release its live resources."""
    from mino_nexus.loop.case_exec import _run_in_background

    checked = run_store.reconcile_stale_running_runs()
    workers = {}
    for run_id in dict.fromkeys([*checked, *resumable_task_ids()]):
        doc = run_store.get(run_id)
        if not run_store.task_is_live(doc) or not doc.get("owner_user_id"):
            continue
        with execution_user(doc["owner_user_id"]):
            thread = user_thread(target=_run_in_background, kwargs={"run_id": run_id, "package": doc.get("package") or "",
                "playbook": doc.get("playbook") or {}, "provider_id": doc.get("provider_id") or ""},
                daemon=True, name="recovered-" + run_id)
            workers[run_id] = thread
            thread.start()
    if workers:
        SLog.i("RunRecovery", f"恢复 {len(workers)} 个原跑批协调器")
    return workers
