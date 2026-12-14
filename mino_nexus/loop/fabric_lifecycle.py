from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import threading
import time
from uuid import uuid4

from mino_nexus.casework import fabric_run_store as store
from mino_nexus.core.database import is_sqlite
from mino_nexus.loop.fabric_params import (
    TERMINAL,
    RunConflict,
    acquire_account_lease,
    build_job_env,
    build_job_spec,
    normalize_run_payload,
    read_run_account,
    redact_text,
    release_account_lease,
    run_secret_values,
)
from mino_nexus.loop.fabric_settlement import (
    build_terminal_update,
    is_clean_terminal,
    normalize_state,
    on_run_settled,
)
from mino_nexus.resources import ccg_fabric as fabric

logger = logging.getLogger(__name__)

_JOB_STATES = {
    "succeeded": "passed", "success": "passed", "passed": "passed", "completed": "passed",
    "failed": "failed", "error": "failed", "timed_out": "timed_out", "timeout": "timed_out",
    "cancelled": "cancelled", "canceled": "cancelled",
}


def _settings() -> tuple[int, float, float, bool]:
    ttl = int(os.environ.get("CCG_FABRIC_LEASE_TTL", "90"))
    poll = float(os.environ.get("CCG_FABRIC_POLL_INTERVAL", "2"))
    if ttl <= 0 or not math.isfinite(poll) or poll <= 0:
        raise ValueError("Fabric lease TTL and poll interval must be positive")
    reconcile_raw = (os.environ.get("CCG_FABRIC_RECONCILE_INTERVAL") or "").strip()
    callback_mode = os.environ.get("CCG_FABRIC_CALLBACK_MODE") == "1"
    if reconcile_raw:
        reconcile = float(reconcile_raw)
        if not math.isfinite(reconcile) or reconcile <= 0:
            raise ValueError("Fabric reconcile interval must be positive")
        callback_first = True
    elif callback_mode:
        reconcile = max(poll, 15.0)
        callback_first = True
    else:
        reconcile = poll
        callback_first = False
    return ttl, poll, reconcile, callback_first


def _is_auto_pool_device(device_id: str) -> bool:
    cleaned = str(device_id or "").strip().lower()
    return cleaned == "web-auto" or cleaned.endswith(":web-auto")


def _should_queue_lease_error(exc: fabric.FabricError, payload: dict) -> bool:
    if exc.status_code == 429:
        return True
    if exc.status_code == 409 and _is_auto_pool_device(str(payload.get("device_id") or "")):
        return True
    if (
        exc.status_code == 409
        and str(payload.get("platform") or "").strip().lower() == "web"
        and os.environ.get("CCG_FABRIC_QUEUE_ON_BUSY") == "1"
    ):
        return True
    return False


def _queue_poll_interval() -> float:
    raw = (os.environ.get("CCG_FABRIC_QUEUE_POLL_INTERVAL") or "").strip()
    if raw:
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            raise ValueError("Fabric queue poll interval must be positive")
        return val
    return 3.0


def _queue_timeout_seconds(run_timeout: int) -> float:
    raw = (os.environ.get("CCG_FABRIC_QUEUE_TIMEOUT") or "").strip()
    if raw:
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            raise ValueError("Fabric queue timeout must be positive")
        return val
    return float(max(60, run_timeout))


def _remote_id(response, key: str) -> str:
    if isinstance(response, dict):
        nested = response.get(key.removesuffix("_id"))
        if isinstance(nested, dict):
            response = nested
        value = response.get(key) or response.get("id")
        if isinstance(value, str) and value.strip():
            return value
    raise fabric.FabricError(502, "fabric_invalid_response", f"Fabric response is missing {key}")


def release_fabric_lease(lease_id: str | None, *, notify: bool = True) -> None:
    if not lease_id:
        return
    try:
        fabric.release_lease(lease_id)
    except fabric.FabricError as exc:
        if exc.status_code not in {404, 410}:
            logger.warning("Fabric lease release failed for %s (HTTP %s)", lease_id, exc.status_code)
    except Exception:
        logger.warning("Fabric lease release failed for %s", lease_id)
    if notify:
        _reconciler.notify_slot_released()


def extract_job(response) -> dict:
    job = response.get("job", response) if isinstance(response, dict) else None
    return job if isinstance(job, dict) else {}


def parse_job_state(job: dict) -> str | None:
    return _JOB_STATES.get(normalize_state(job.get("status") or job.get("state")))


def request_remote_stop(job_id: str) -> bool:
    job = extract_job(fabric.cancel_job(job_id))
    if job.get("status") or job.get("state"):
        return bool(parse_job_state(job))
    try:
        return bool(parse_job_state(extract_job(fabric.get_job(job_id))))
    except fabric.FabricError:
        logger.warning("Fabric cancellation pending for %s", job_id)
        return False


def cancel_remote_job(job_id: str) -> bool:
    try:
        return request_remote_stop(job_id)
    except Exception:
        logger.warning("Fabric job cleanup could not cancel %s", job_id)
        return False


def _check_replay(run: dict, request_digest: str) -> dict:
    if run["request_digest"] != request_digest:
        raise RunConflict("client_request_id already belongs to a different request")
    return run


def finish_cancel(run_id: str, lease_id: str | None, *, remote_confirmed: bool = True) -> dict | None:
    updated = store.update_run(run_id, expected_status="cancelling", status="cancelled", finished_at=store.now())
    if updated:
        release_fabric_lease(lease_id, notify=False)
        on_run_settled(updated, release_account=remote_confirmed)
        if lease_id or updated.get("account_id"):
            _reconciler.notify_slot_released()
    return updated


def _fail_start(run_id: str, message: str, *, release_account: bool = True) -> None:
    changes = dict(status="failed", error_message=message, finished_at=store.now())
    updated = store.update_run(run_id, expected_status="starting", **changes)
    if updated is None:
        updated = store.update_run(run_id, expected_status="running", **changes)
    if updated is not None:
        on_run_settled(updated, release_account=release_account)


@dataclass
class _TrackedRun:
    run_id: str
    lease_id: str | None
    job_id: str
    secret_values: tuple[str, ...]
    ttl: int
    poll_interval: float
    fast_interval: float
    expiry: float
    renew_at: float
    deadline: float
    next_poll_at: float
    needs_initial_cancel: bool = False
    last_heartbeat_at: float = 0.0


@dataclass
class _QueuedRun:
    run_id: str
    owner_user_id: str
    payload: dict
    public_base_url: str
    token: str
    enqueued_at: float
    queue_deadline: float
    last_reason: str = ""


class FabricReconciler:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tracked: dict[str, _TrackedRun] = {}
        self._queued: dict[str, _QueuedRun] = {}
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._generation = 0
        self._discover_interval = 0.0
        self._next_discover_at = 0.0
        self._next_queue_at = 0.0

    def _ensure_thread_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        thread = threading.Thread(target=self._run_loop, name="fabric-reconciler", daemon=True)
        self._thread = thread
        thread.start()

    def start(self, *, discover_interval: float = 0.0) -> None:
        with self._lock:
            self._discover_interval = max(0.0, float(discover_interval))
            self._next_discover_at = time.monotonic() + self._discover_interval if self._discover_interval > 0 else 0.0
            self._generation += 1
            if self._discover_interval > 0 or self._tracked or self._queued:
                self._ensure_thread_locked()
            self._wake.set()

    def stop(self, timeout: float = 3.0) -> None:
        with self._lock:
            self._stop.set()
            self._discover_interval = 0.0
            self._generation += 1
            self._wake.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None

    def enqueue(self, entry: _QueuedRun, *, immediate: bool = False) -> None:
        now = time.monotonic()
        q_poll = _queue_poll_interval()
        with self._lock:
            self._queued[entry.run_id] = entry
            target_at = now if immediate else now + q_poll
            if self._next_queue_at <= 0 or target_at < self._next_queue_at:
                self._next_queue_at = target_at
            self._generation += 1
            self._ensure_thread_locked()
            self._wake.set()

    def unqueue(self, run_id: str) -> None:
        with self._lock:
            self._queued.pop(run_id, None)
            self._generation += 1
            self._wake.set()

    def notify_slot_released(self) -> None:
        with self._lock:
            if self._queued:
                self._next_queue_at = 0.0
                self._generation += 1
                self._ensure_thread_locked()
                self._wake.set()

    def track(
        self,
        run: dict,
        secret_values: str | list[str] | tuple[str, ...],
        ttl: int,
        poll: float,
        reconcile: float,
        timeout: float,
        lease_acquired: float,
        *,
        immediate_poll: bool = False,
        callback_first: bool = False,
    ) -> None:
        run_id = run["run_id"]
        secrets_tuple = (secret_values,) if isinstance(secret_values, str) else tuple(secret_values or ())
        now = time.monotonic()
        fast_interval = min(poll, ttl / 4)
        cancelling = run.get("status") == "cancelling"
        poll_interval = fast_interval if cancelling else (reconcile if callback_first else fast_interval)
        if immediate_poll or cancelling or not callback_first:
            next_poll_at = now
        else:
            next_poll_at = now + poll_interval
        with self._lock:
            existing = self._tracked.get(run_id)
            if existing is not None:
                if cancelling:
                    existing.poll_interval = min(existing.poll_interval, fast_interval)
                    existing.next_poll_at = now
                if secrets_tuple and not existing.secret_values:
                    existing.secret_values = secrets_tuple
                self._generation += 1
                self._ensure_thread_locked()
                self._wake.set()
                return
            self._tracked[run_id] = _TrackedRun(
                run_id=run_id,
                lease_id=run.get("fabric_lease_id"),
                job_id=run["fabric_job_id"],
                secret_values=secrets_tuple,
                ttl=ttl,
                poll_interval=poll_interval,
                fast_interval=fast_interval,
                expiry=lease_acquired + ttl,
                renew_at=lease_acquired + ttl / 2,
                deadline=now + timeout + poll,
                next_poll_at=next_poll_at,
                needs_initial_cancel=cancelling,
            )
            self._generation += 1
            self._ensure_thread_locked()
            self._wake.set()

    def untrack(self, run_id: str) -> tuple[str, ...]:
        with self._lock:
            entry = self._tracked.pop(run_id, None)
            self._generation += 1
            self._wake.set()
            return entry.secret_values if entry else ()

    def peek_secrets(self, run_id: str) -> tuple[str, ...]:
        with self._lock:
            entry = self._tracked.get(run_id)
            return entry.secret_values if entry else ()

    def note_heartbeat(self, run_id: str) -> None:
        now = time.monotonic()
        with self._lock:
            entry = self._tracked.get(run_id)
            if entry is not None:
                entry.last_heartbeat_at = now
                entry.next_poll_at = max(entry.next_poll_at, now + entry.poll_interval)
                self._generation += 1
                self._wake.set()

    def stats(self) -> dict:
        with self._lock:
            return {
                "tracked_runs": len(self._tracked),
                "queued_runs": len(self._queued),
                "thread_alive": bool(self._thread and self._thread.is_alive()),
                "discover_interval": self._discover_interval,
            }

    def _discover_untracked_runs(self) -> None:
        if not fabric.is_configured():
            return
        try:
            in_flight = store.list_in_flight_runs()
        except Exception:
            logger.debug("Fabric reconciler discovery query failed", exc_info=True)
            return
        for run in in_flight:
            if run["status"] in ("running", "cancelling") and run.get("fabric_job_id"):
                with self._lock:
                    already = run["run_id"] in self._tracked
                if not already:
                    _resume_run(run, immediate_poll=True)

    def _next_wait_locked(self) -> float:
        now = time.monotonic()
        earliest: float | None = None
        for entry in self._tracked.values():
            if entry.needs_initial_cancel:
                return 0.0
            candidates = [entry.next_poll_at, entry.expiry, entry.deadline]
            if entry.lease_id:
                candidates.append(entry.renew_at)
            due = min(candidates)
            if earliest is None or due < earliest:
                earliest = due
        if self._queued:
            if self._next_queue_at <= now:
                return 0.0
            q_due = min([self._next_queue_at, *(q.queue_deadline for q in self._queued.values())])
            if earliest is None or q_due < earliest:
                earliest = q_due
        if self._discover_interval > 0:
            if earliest is None or self._next_discover_at < earliest:
                earliest = self._next_discover_at
        if earliest is None:
            return 0.0
        return max(0.005, min(earliest - now, 5.0))

    def _dispatch_queued_entry(self, entry: _QueuedRun) -> str:
        payload = entry.payload
        run_id = entry.run_id
        ttl, poll, reconcile, callback_first = _settings()
        timeout = int(payload["timeout_seconds"])

        account_secrets: list[str] = []
        account_leased = False
        if payload.get("account_id"):
            try:
                account_secrets = acquire_account_lease(
                    payload["project_id"], payload["account_id"], run_id, payload, timeout,
                )
                account_leased = True
            except RunConflict as exc:
                reason = redact_text(str(exc), ())
                if reason != entry.last_reason:
                    entry.last_reason = reason
                    store.update_run(run_id, expected_status="queued", error_message=reason)
                return "keep_unblocked"
            except ValueError as exc:
                updated = store.update_run(
                    run_id, expected_status="queued", status="failed",
                    error_message=str(exc), finished_at=store.now(),
                )
                if updated:
                    on_run_settled(updated, release_account=True)
                return "done"

        secret_values = [entry.token, *account_secrets]
        lease_id = job_id = None
        handed_off = False
        failure = None
        try:
            lease = fabric.acquire_lease(payload["device_id"], entry.owner_user_id, ttl, run_id)
            lease_id = _remote_id(lease, "lease_id")
            sn = (lease["lease"] if isinstance(lease.get("lease"), dict) else lease).get("sn")
            device_sn = sn.strip() if isinstance(sn, str) and sn.strip() else payload["device_id"]
            job_spec = build_job_spec(run_id, payload, device_sn)
            lease_acquired = time.monotonic()

            promoted = store.update_run(
                run_id,
                expected_status="queued",
                status="starting",
                fabric_lease_id=lease_id,
                error_message=None,
            )
            if promoted is None:
                return "done"

            env = build_job_env(entry.public_base_url, run_id, entry.token, payload)
            job_id = _remote_id(fabric.start_job(lease_id, run_id, env, timeout, **job_spec), "job_id")
            run = store.update_run(run_id, expected_status="starting", status="running", fabric_job_id=job_id)
            if run is None:
                run = store.update_run(run_id, expected_status="cancelling", fabric_job_id=job_id)
                if run is None:
                    current = store.get_run(run_id)
                    if current and current["status"] in TERMINAL:
                        release_fabric_lease(lease_id)
                        handed_off = True
                    return "done"
            self.track(
                run,
                secret_values,
                ttl,
                poll,
                reconcile,
                timeout,
                lease_acquired,
                immediate_poll=not callback_first,
                callback_first=callback_first,
            )
            handed_off = True
            return "done"
        except fabric.FabricError as exc:
            if lease_id is None and job_id is None and _should_queue_lease_error(exc, payload):
                if account_leased:
                    release_account_lease(payload["project_id"], run_id)
                    account_leased = False
                reason = redact_text(exc.message, secret_values)
                if reason != entry.last_reason:
                    entry.last_reason = reason
                    store.update_run(run_id, expected_status="queued", error_message=reason)
                handed_off = True
                return "block_target"
            failure = redact_text(exc.message, secret_values)
            if lease_id is None:
                if account_leased:
                    release_account_lease(payload["project_id"], run_id)
                    account_leased = False
                updated = store.update_run(
                    run_id, expected_status="queued", status="failed",
                    error_message=failure, finished_at=store.now(),
                )
                if updated:
                    on_run_settled(updated, release_account=True)
                handed_off = True
                return "done"
            return "done"
        except Exception:
            logger.exception("Queued Fabric run dispatch failed for %s", run_id)
            failure = "Failed to dispatch queued Fabric run"
            if lease_id is None:
                if account_leased:
                    release_account_lease(payload["project_id"], run_id)
                    account_leased = False
                updated = store.update_run(
                    run_id, expected_status="queued", status="failed",
                    error_message=failure, finished_at=store.now(),
                )
                if updated:
                    on_run_settled(updated, release_account=True)
                handed_off = True
            return "done"
        finally:
            if not handed_off:
                remote_stopped = not job_id or cancel_remote_job(job_id)
                if lease_id and remote_stopped:
                    if not finish_cancel(run_id, lease_id, remote_confirmed=True):
                        release_fabric_lease(lease_id)
                if failure is not None:
                    _fail_start(run_id, failure, release_account=remote_stopped)
                elif account_leased and remote_stopped:
                    release_account_lease(payload["project_id"], run_id)

    def _drain_queue(self) -> None:
        with self._lock:
            queued_entries = list(self._queued.values())
            self._next_queue_at = time.monotonic() + _queue_poll_interval()
        if not queued_entries:
            return
        blocked_targets: set[str] = set()
        for entry in queued_entries:
            if self._stop.is_set():
                break
            run = store.get_run(entry.run_id)
            if not run or run["status"] != "queued":
                with self._lock:
                    self._queued.pop(entry.run_id, None)
                continue
            if time.monotonic() >= entry.queue_deadline:
                updated = store.update_run(
                    entry.run_id,
                    expected_status="queued",
                    status="timed_out",
                    error_message="Timed out waiting in Fabric queue for an available slot",
                    finished_at=store.now(),
                )
                if updated:
                    on_run_settled(updated, release_account=True)
                with self._lock:
                    self._queued.pop(entry.run_id, None)
                continue
            target = str(entry.payload.get("device_id") or "")
            if target in blocked_targets or not fabric.is_configured():
                continue
            outcome = self._dispatch_queued_entry(entry)
            if outcome == "done":
                with self._lock:
                    self._queued.pop(entry.run_id, None)
            elif outcome == "block_target":
                blocked_targets.add(target)

    def _reconcile_one(self, entry: _TrackedRun) -> bool:
        run_id = entry.run_id
        run = store.get_run(run_id)
        if not run or run["status"] not in ("running", "cancelling"):
            return True

        if entry.needs_initial_cancel:
            entry.needs_initial_cancel = False
            if run["status"] == "cancelling" and cancel_remote_job(entry.job_id):
                finish_cancel(run_id, entry.lease_id, remote_confirmed=True)
                return True

        cancelling = run["status"] == "cancelling"
        now = time.monotonic()
        if now >= entry.next_poll_at:
            try:
                job = extract_job(fabric.get_job(entry.job_id))
                state = parse_job_state(job)
                if state:
                    if cancelling:
                        finish_cancel(run_id, entry.lease_id, remote_confirmed=True)
                    else:
                        updated = store.update_run(
                            run_id,
                            expected_status="running",
                            **build_terminal_update(run_id, job, state, entry.secret_values),
                        )
                        if updated:
                            release_fabric_lease(entry.lease_id, notify=False)
                            on_run_settled(updated, release_account=is_clean_terminal(updated))
                            _reconciler.notify_slot_released()
                        else:
                            finish_cancel(run_id, entry.lease_id, remote_confirmed=True)
                    return True
            except fabric.FabricError as exc:
                logger.warning("Fabric job poll failed for %s (HTTP %s)", run_id, exc.status_code)
            step = entry.fast_interval if cancelling else entry.poll_interval
            entry.next_poll_at = time.monotonic() + step

        now = time.monotonic()
        if cancelling:
            if now >= entry.expiry:
                finish_cancel(run_id, entry.lease_id, remote_confirmed=False)
                return True
        elif now >= entry.expiry or now >= entry.deadline:
            status = "timed_out" if now >= entry.deadline else "failed"
            message = "Fabric job deadline expired" if status == "timed_out" else "Fabric lease renewal expired"
            updated = store.update_run(
                run_id,
                expected_status="running",
                status=status,
                error_message=message,
                finished_at=store.now(),
            )
            if updated:
                if cancel_remote_job(entry.job_id) or now >= entry.expiry:
                    release_fabric_lease(entry.lease_id)
                on_run_settled(updated, release_account=False)
                return True
        elif entry.lease_id and now >= entry.renew_at:
            try:
                fabric.renew_lease(entry.lease_id, entry.ttl)
                now = time.monotonic()
                entry.expiry = now + entry.ttl
                entry.renew_at = now + entry.ttl / 2
            except fabric.FabricError as exc:
                logger.warning("Fabric lease renewal failed for %s (HTTP %s)", run_id, exc.status_code)
                entry.renew_at = time.monotonic() + entry.fast_interval
        return False

    def _run_loop(self) -> None:
        while True:
            with self._lock:
                if self._stop.is_set():
                    self._thread = None
                    return
                gen_before = self._generation
                entries = list(self._tracked.values())
                discover_due = (
                    self._discover_interval > 0
                    and time.monotonic() >= self._next_discover_at
                )
                if discover_due:
                    self._next_discover_at = time.monotonic() + self._discover_interval

            if discover_due:
                self._discover_untracked_runs()
                with self._lock:
                    entries = list(self._tracked.values())

            for entry in entries:
                if self._stop.is_set():
                    break
                try:
                    done = self._reconcile_one(entry)
                except Exception:
                    logger.exception("Fabric reconciler failed for run %s", entry.run_id)
                    done = True
                    updated = store.update_run(
                        entry.run_id,
                        expected_status="running",
                        status="failed",
                        error_message="Fabric job monitoring failed",
                        finished_at=store.now(),
                    )
                    if updated:
                        if cancel_remote_job(entry.job_id):
                            release_fabric_lease(entry.lease_id)
                        on_run_settled(updated, release_account=False)
                if done:
                    with self._lock:
                        self._tracked.pop(entry.run_id, None)

            with self._lock:
                now_q = time.monotonic()
                queue_due = bool(self._queued) and (
                    now_q >= self._next_queue_at
                    or any(now_q >= q.queue_deadline for q in self._queued.values())
                )
            if queue_due and not self._stop.is_set():
                self._drain_queue()

            with self._lock:
                if self._stop.is_set():
                    self._thread = None
                    return
                if not self._tracked and not self._queued and self._discover_interval <= 0:
                    self._thread = None
                    return
                if self._generation != gen_before:
                    continue
                self._wake.clear()
                wait_s = self._next_wait_locked()
            if wait_s > 0:
                self._wake.wait(timeout=wait_s)


_reconciler = FabricReconciler()


def start_reconciler(*, discover_interval: float | None = None) -> None:
    if discover_interval is None:
        raw = (os.environ.get("CCG_FABRIC_DISCOVERY_INTERVAL") or "").strip()
        if raw:
            discover_interval = float(raw)
        else:
            discover_interval = 0.0 if is_sqlite() else 15.0
    _reconciler.start(discover_interval=discover_interval)


def stop_reconciler(timeout: float = 3.0) -> None:
    _reconciler.stop(timeout=timeout)


def reconciler_stats() -> dict:
    return _reconciler.stats()


def verify_callback_signature(raw_body: bytes, signature: str, timestamp: str) -> bool:
    secret = (os.environ.get("CCG_FABRIC_CALLBACK_SECRET") or "").strip()
    sig = str(signature or "").strip()
    ts = str(timestamp or "").strip()
    if not secret or not sig or not ts:
        return False
    try:
        ts_val = int(ts)
    except ValueError:
        return False
    max_skew = int(os.environ.get("CCG_FABRIC_CALLBACK_MAX_SKEW_SECONDS", "300"))
    if abs(time.time() - ts_val) > max(1, max_skew):
        return False
    if sig.lower().startswith("sha256="):
        sig = sig[7:].strip()
    if not sig:
        return False
    signing_input = f"{ts}.".encode("utf-8") + raw_body
    expected = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.lower(), sig.lower())


def handle_job_callback(run_id: str, payload: dict) -> dict:
    run = store.get_run(run_id)
    if run is None:
        raise LookupError("Fabric run not found")
    callback_job_id = str(payload.get("job_id") or "").strip()
    if callback_job_id and run.get("fabric_job_id") and callback_job_id != run["fabric_job_id"]:
        raise RunConflict("Callback job_id does not match Fabric run")
    if run["status"] == "queued":
        raise RunConflict("Fabric run is still queued and has not started")
    if run["status"] in TERMINAL:
        _reconciler.untrack(run_id)
        return {"run": run, "settled": False, "already_settled": True}

    state = parse_job_state(payload)
    if not state:
        _reconciler.note_heartbeat(run_id)
        return {"run": run, "settled": False, "already_settled": False}

    secret_values = _reconciler.peek_secrets(run_id) or tuple(run_secret_values(run))
    status = run["status"]
    updated: dict | None = None
    if status == "cancelling":
        updated = finish_cancel(run_id, run.get("fabric_lease_id"), remote_confirmed=True)
    elif status in ("running", "starting"):
        changes = build_terminal_update(run_id, payload, state, secret_values)
        updated = store.update_run(run_id, expected_status=status, **changes)
        if updated:
            release_fabric_lease(run.get("fabric_lease_id"), notify=False)
            on_run_settled(updated, release_account=is_clean_terminal(updated))
            _reconciler.notify_slot_released()
        else:
            current = store.get_run(run_id)
            if current and current["status"] == "cancelling":
                updated = finish_cancel(run_id, current.get("fabric_lease_id"), remote_confirmed=True)
            elif current and current["status"] in TERMINAL:
                _reconciler.untrack(run_id)
                return {"run": current, "settled": False, "already_settled": True}

    _reconciler.untrack(run_id)
    final_run = updated or store.get_run(run_id)
    return {
        "run": final_run,
        "settled": bool(updated),
        "already_settled": not bool(updated),
    }


def _resume_run(run: dict, *, immediate_poll: bool = True) -> None:
    ttl, poll, reconcile, callback_first = _settings()
    elapsed = (datetime.now(UTC) - datetime.fromisoformat(run["created_at"])).total_seconds()
    remaining = max(0.0, run["timeout_seconds"] - max(0.0, elapsed))
    _reconciler.track(
        run,
        tuple(run_secret_values(run)),
        ttl,
        poll,
        reconcile,
        remaining,
        time.monotonic(),
        immediate_poll=immediate_poll,
        callback_first=callback_first,
    )


def start_run(owner_user_id: str, payload: dict, public_base_url: str) -> dict:
    payload = normalize_run_payload(payload)
    request_digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    previous = store.get_run_by_client_request_id(owner_user_id, payload["client_request_id"])
    if previous:
        return _check_replay(previous, request_digest)
    if not fabric.is_configured():
        raise fabric.FabricError(503, "fabric_disabled", "CCG Fabric is not configured")
    ttl, poll, reconcile, callback_first = _settings()
    timeout = payload["timeout_seconds"]
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("timeout_seconds must be a positive integer")
    if not public_base_url:
        raise ValueError("Nexus public URL is required")

    run_id = uuid4().hex
    build_job_spec(run_id, payload, payload["device_id"])
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()

    workflow_binding = None
    if payload.get("workflow"):
        from mino_nexus.assistant import workflow_fabric_admission

        workflow_binding = workflow_fabric_admission.prepare(owner_user_id, payload)

    account_secrets: list[str] = []
    account_leased = False
    if payload.get("account_id"):
        account_secrets = acquire_account_lease(
            payload["project_id"], payload["account_id"], run_id, payload, timeout,
        )
        account_leased = True

    try:
        run, created = store.create_run(run_id, owner_user_id, request_digest, token_hash,
                                        {**payload, "workflow_binding": workflow_binding})
    except Exception:
        if account_leased:
            release_account_lease(payload["project_id"], run_id)
        raise
    if not created:
        if account_leased:
            release_account_lease(payload["project_id"], run_id)
        return _check_replay(run, request_digest)
    if workflow_binding:
        from mino_nexus.assistant import workflow_fabric_admission

        try:
            workflow_fabric_admission.admit(owner_user_id, run)
        except ValueError as exc:
            store.update_run(run_id, expected_status="starting", status="failed",
                             error_message=f"Workflow admission rejected: {exc}", finished_at=store.now())
            if account_leased:
                release_account_lease(payload["project_id"], run_id)
            raise

    secret_values = [token, *account_secrets]
    lease_id = job_id = None
    handed_off = False
    failure = None
    try:
        lease = fabric.acquire_lease(payload["device_id"], owner_user_id, ttl, run_id)
        lease_id = _remote_id(lease, "lease_id")
        sn = (lease["lease"] if isinstance(lease.get("lease"), dict) else lease).get("sn")
        device_sn = sn.strip() if isinstance(sn, str) and sn.strip() else payload["device_id"]
        job_spec = build_job_spec(run_id, payload, device_sn)
        lease_acquired = time.monotonic()
        if store.update_run(run_id, expected_status="starting", fabric_lease_id=lease_id) is None:
            return store.get_run(run_id)
        env = build_job_env(public_base_url, run_id, token, payload)
        job_id = _remote_id(fabric.start_job(lease_id, run_id, env, timeout, **job_spec), "job_id")
        run = store.update_run(run_id, expected_status="starting", status="running", fabric_job_id=job_id)
        if run is None:
            run = store.update_run(run_id, expected_status="cancelling", fabric_job_id=job_id)
            if run is None:
                current = store.get_run(run_id)
                if current and current["status"] in TERMINAL:
                    release_fabric_lease(lease_id)
                    handed_off = True
                return current
        _reconciler.track(
            run,
            secret_values,
            ttl,
            poll,
            reconcile,
            timeout,
            lease_acquired,
            immediate_poll=not callback_first,
            callback_first=callback_first,
        )
        handed_off = True
        return run
    except fabric.FabricError as exc:
        if lease_id is None and job_id is None and _should_queue_lease_error(exc, payload):
            if account_leased:
                release_account_lease(payload["project_id"], run_id)
                account_leased = False
            reason = redact_text(exc.message, secret_values)
            queued = store.update_run(
                run_id,
                expected_status="starting",
                status="queued",
                error_message=reason,
            )
            if queued is not None:
                now_mono = time.monotonic()
                _reconciler.enqueue(_QueuedRun(
                    run_id=run_id,
                    owner_user_id=owner_user_id,
                    payload=dict(payload),
                    public_base_url=public_base_url,
                    token=token,
                    enqueued_at=now_mono,
                    queue_deadline=now_mono + _queue_timeout_seconds(timeout),
                    last_reason=reason,
                ))
                handed_off = True
                return queued
            handed_off = True
            return store.get_run(run_id)
        failure = redact_text(exc.message, secret_values)
        raise fabric.FabricError(exc.status_code, redact_text(exc.code, secret_values), failure) from None
    except Exception:
        failure = "Failed to initialize Fabric job monitoring"
        raise
    finally:
        if not handed_off:
            remote_stopped = not job_id or cancel_remote_job(job_id)
            if lease_id and remote_stopped:
                if not finish_cancel(run_id, lease_id, remote_confirmed=True):
                    release_fabric_lease(lease_id)
            if failure is not None:
                _fail_start(run_id, failure, release_account=remote_stopped)
            elif account_leased and remote_stopped:
                release_account_lease(payload["project_id"], run_id)


def _queued_payload_from_run(run: dict) -> dict:
    return {
        "client_request_id": run["client_request_id"],
        "project_id": run.get("project_id") or "",
        "app_id": run.get("app_id"),
        "env_name": run.get("env_name"),
        "repo_url": run["repo_url"],
        "revision": run["revision"],
        "platform": run["platform"],
        "device_id": run["device_id"],
        "cases": list(run.get("cases") or []),
        "base_url": run.get("base_url"),
        "bundle_id": run.get("bundle_id"),
        "app_path": run.get("app_path"),
        "desktop_driver": run.get("desktop_driver"),
        "account_id": run.get("account_id"),
        "parent_run_id": run.get("parent_run_id"),
        "timeout_seconds": int(run.get("timeout_seconds") or 3600),
        "notify_lark": bool(run.get("notify_lark", True)),
    }


def recover_in_flight_runs() -> int:
    recovered = 0
    for run in store.list_in_flight_runs():
        run_id, status = run["run_id"], run["status"]
        try:
            if status == "queued":
                public_base_url = (
                    os.environ.get("MINO_NEXUS_PUBLIC_URL") or os.environ.get("MINO_PUBLIC_URL") or ""
                ).strip()
                if fabric.is_configured() and public_base_url:
                    fresh_token = secrets.token_urlsafe(32)
                    fresh_hash = hashlib.sha256(fresh_token.encode()).hexdigest()
                    updated = store.update_run(run_id, expected_status="queued", upload_token_hash=fresh_hash)
                    if updated is not None:
                        elapsed = (datetime.now(UTC) - datetime.fromisoformat(run["created_at"])).total_seconds()
                        q_timeout = _queue_timeout_seconds(int(run.get("timeout_seconds") or 3600))
                        remaining = max(0.0, q_timeout - max(0.0, elapsed))
                        now_mono = time.monotonic()
                        _reconciler.enqueue(
                            _QueuedRun(
                                run_id=run_id,
                                owner_user_id=run["owner_user_id"],
                                payload=_queued_payload_from_run(run),
                                public_base_url=public_base_url,
                                token=fresh_token,
                                enqueued_at=now_mono,
                                queue_deadline=now_mono + remaining,
                                last_reason=str(run.get("error_message") or ""),
                            ),
                            immediate=True,
                        )
                else:
                    message = (
                        "Server restarted without Fabric configured"
                        if not fabric.is_configured()
                        else "Server restarted before queued job dispatch"
                    )
                    updated = store.update_run(
                        run_id, expected_status="queued", status="failed",
                        error_message=message, finished_at=store.now(),
                    )
                    if updated:
                        on_run_settled(updated, release_account=True)
            elif status != "starting" and run["fabric_job_id"] and fabric.is_configured():
                _resume_run(run, immediate_poll=True)
            elif status == "cancelling":
                finish_cancel(run_id, run["fabric_lease_id"], remote_confirmed=not run["fabric_job_id"])
            else:
                dispatched = bool(status == "running" and run["fabric_job_id"])
                message = ("Server restarted without Fabric configured" if dispatched
                           else "Server restarted before job dispatch")
                updated = store.update_run(
                    run_id, expected_status=status, status="failed",
                    error_message=message, finished_at=store.now(),
                )
                if updated:
                    if not dispatched:
                        release_fabric_lease(run["fabric_lease_id"])
                    on_run_settled(updated, release_account=not dispatched)
            recovered += 1
        except Exception:
            logger.exception("Could not recover Fabric run %s", run_id)
    return recovered


def owned_run(owner_user_id: str, run_id: str) -> dict:
    run = store.get_run(run_id)
    if run is None or run["owner_user_id"] != owner_user_id:
        raise LookupError("Fabric run not found")
    return run


def fetch_run_secrets(run_id: str, token: str) -> dict:
    """Deliver the leased account to the runner exactly once (never via the job environment)."""
    run = store.consume_secrets(run_id, token)
    if run is None:
        raise RunConflict("Run secrets were already delivered or the run is not active")
    return {"account": read_run_account(run)}


def cancel_run(owner_user_id: str, run_id: str) -> dict:
    while True:
        run = owned_run(owner_user_id, run_id)
        status = run["status"]
        if status in TERMINAL:
            return run
        if status == "cancelling":
            break
        run = store.update_run(run_id, expected_status=status, status="cancelling")
        if run:
            if status in ("starting", "queued") and not run["fabric_lease_id"]:
                _reconciler.unqueue(run_id)
                return finish_cancel(run_id, None, remote_confirmed=True) or store.get_run(run_id)
            break
    job_id = run["fabric_job_id"]
    if not job_id:
        return store.get_run(run_id)
    try:
        if request_remote_stop(job_id):
            finish_cancel(run_id, run["fabric_lease_id"], remote_confirmed=True)
            _reconciler.untrack(run_id)
    finally:
        current = store.get_run(run_id)
        if current["status"] == "cancelling":
            _resume_run(current, immediate_poll=True)
    return current
