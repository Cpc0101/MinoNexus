"""Startup recovery for persistent queue entries and existing Scout dispatches."""
from mino_nexus.casework import run_store
from mino_nexus.core.log import SLog
from mino_nexus.platform.identity import execution_user
from mino_nexus.resources.scout_record_store import resumable_task_ids


def start_recovered_runs():
    """Queue original task identities without creating a waiting thread per task."""
    from mino_nexus.resources.run_reconciliation import schedule, get

    checked = run_store.reconcile_stale_running_runs()
    workers = {}
    for run_id in dict.fromkeys([*checked, *resumable_task_ids()]):
        doc = run_store.get(run_id)
        if not run_store.task_is_live(doc) or not doc.get("owner_user_id"):
            continue
        with execution_user(doc["owner_user_id"]):
            schedule(run_id, wake=True)
            workers[run_id] = get(run_id)
    if workers:
        SLog.i("RunRecovery", f"恢复 {len(workers)} 个原任务的持久续接点")
    return workers
