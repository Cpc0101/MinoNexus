"""Bounded execution pulses selected from durable SQLite scheduling claims."""
from mino_nexus.core.bounded_workers import BoundedWorkers
import hashlib
import json
import threading
import time

from mino_nexus.casework import run_store
from mino_nexus.core.execution_pulse import ExecutionYield, bind
from mino_nexus.core.log import SLog
from mino_nexus.platform.identity import execution_user
from mino_nexus.resources import run_reconciliation as queue

PULSE_SECONDS = 45.0
_WAKE = threading.Event()


def wake() -> None:
    """Promptly scan committed work; SQLite, not this signal, owns pending tasks."""
    _WAKE.set()


def _progress(doc):
    cases = [[case.get(key) for key in ("execution_unit_id", "report_run_id", "status",
        "summary_version", "last_event_seq", "reason_code", "resource_isolated")]
        for case in doc.get("cases") or []]
    value = [doc.get("status"), doc.get("cancel_requested"), cases, doc.get("resource_queue")]
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _execute(work, *, recovery_probe: bool = True):
    from mino_nexus.loop.case_exec import _run_in_background
    error = ""
    with execution_user(work["owner_user_id"]):
        try:
            deadline = time.monotonic() + PULSE_SECONDS
            with bind(lambda: time.monotonic() < deadline and queue.current(work), cursor=work["cursor"]):
                with run_store.locked():
                    run_store._LIVE.pop(work["task_id"], None)
                doc = run_store.get(work["task_id"]) or {}
                if run_store.task_is_live(doc):
                    from mino_nexus.casework.worker_checkpoint import current
                    legacy_script = (current(doc) is None and doc.get('execution_kind', 'case') == 'case'
                        and any(case.get('script_path') for case in doc.get('cases') or [])
                        and not any(entry.get('mode') == 'bundle' for entry in (doc.get('resource_queue') or {}).values()))
                    _run_in_background(run_id=work["task_id"], package=doc.get("package") or "",
                        playbook=doc.get("playbook") or {}, provider_id=doc.get("provider_id") or "",
                        recovery=legacy_script, recovery_probe=recovery_probe)
        except ExecutionYield:
            pass
        except Exception as exc:
            error = type(exc).__name__
            SLog.w("RunReconciler", f"pulse pending task={work['task_id']} error={error}")
        doc = run_store.get(work["task_id"]) or {}
        queue.finish(work, progress_hash=_progress(doc), error=error)


def reconcile_now(task_id):
    """Initial kickoff uses the same durable claim as scheduled/recovered pulses."""
    queue.schedule(task_id)
    work = queue.claim(task_id=task_id)
    if work is not None:
        _execute(work, recovery_probe=False)


class RunReconciler:
    def __init__(self, workers=4):
        self.workers = workers
        self._pool = BoundedWorkers("run-reconcile", workers)
        self._stop = threading.Event()
        self._guard = threading.Lock()
        self._jobs = {}
        self._thread = None

    def tick(self):
        with self._guard:
            now = time.monotonic()
            for future, (work, renewal) in list(self._jobs.items()):
                if future.done():
                    self._jobs.pop(future)
                    try:
                        future.result()
                    except Exception as exc:
                        SLog.w("RunReconciler", f"pulse failed task={work['task_id']} error={type(exc).__name__}")
                elif now >= renewal:
                    queue.renew(work)
                    self._jobs[future] = (work, now + queue.CLAIM_SECONDS / 3)
            while not self._stop.is_set() and len(self._jobs) < self.workers:
                work = queue.claim()
                if work is None:
                    break
                try:
                    future = self._pool.submit(_execute, work, label="run-pulse")
                except BaseException:
                    queue.finish(work, error="worker_submit_failed")
                    raise
                self._jobs[future] = (work, now + queue.CLAIM_SECONDS / 3)
                future.add_done_callback(lambda _: wake())

    def _loop(self):
        while not self._stop.is_set():
            _WAKE.clear()
            try:
                self.tick()
            except Exception as exc:
                SLog.w("RunReconciler", f"queue tick pending: {type(exc).__name__}")
            if not self._stop.is_set():
                _WAKE.wait(.25)

    def start(self):
        self._thread = threading.Thread(target=self._loop, name="run-reconciliation", daemon=True)
        self._thread.start()
        return self

    def close(self, timeout: float = 2.0):
        self._stop.set()
        wake()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self._pool.close()
        deadline = time.monotonic() + max(0.0, timeout)
        while not self._pool.drained and time.monotonic() < deadline:
            time.sleep(0.025)
        return (self._thread is None or not self._thread.is_alive()) and self._pool.drained

    @property
    def active_count(self):
        with self._guard:
            return sum(not future.done() for future in self._jobs)
