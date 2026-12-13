"""Delegate runner jobs to Fabric and settle Nexus runs from remote receipts."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import secrets
import shlex
import threading
import time
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import uuid4

from mino_nexus.casework import fabric_run_store as store
from mino_nexus.resources import artifact_store, ccg_fabric as fabric

logger = logging.getLogger(__name__)
FABRIC_PREFIX = "/fabric"
RUN_PATH = f"{FABRIC_PREFIX}/runs"
REVISION_PATTERN = r"^[0-9a-fA-F]{40}$"
CASE_PATTERN = r"^[a-zA-Z0-9_.-]{1,128}$"
TERMINAL = frozenset({"passed", "failed", "timed_out", "cancelled"})
_RESULT_MARKER = "MINO_RUNNER_RESULT_JSON:"
_JOB_STATES = {
    "succeeded": "passed", "success": "passed", "passed": "passed", "completed": "passed",
    "failed": "failed", "error": "failed", "timed_out": "timed_out", "timeout": "timed_out",
    "cancelled": "cancelled", "canceled": "cancelled",
}
_FRAMEWORK_STATES = {
    "completed": "completed",
    "pass": "passed", "passed": "passed", "success": "passed", "succeeded": "passed",
    "fail": "failed", "failed": "failed", "failure": "failed", "error": "error",
    "timed_out": "timed_out", "timeout": "timed_out",
    "cancelled": "cancelled", "canceled": "cancelled",
}


class RunConflict(Exception):
    pass


def validate_repo_url(value: str) -> str:
    if (not isinstance(value, str) or not value or value.startswith("-")
            or re.search(r"[\s\x00-\x1f\x7f-\x9f]", value)):
        raise ValueError("Invalid repository URL")
    parsed = urlsplit(value)
    if parsed.scheme in {"https", "http"}:
        if not parsed.hostname or parsed.username is not None or "\\" in value:
            raise ValueError("Invalid repository URL")
        _ = parsed.port  # Reject malformed ports before submitting a job.
    elif not (os.environ.get("MINO_FABRIC_ALLOW_LOCAL_REPOS") == "1"
              and not parsed.scheme and not parsed.netloc and not value.startswith("//")
              and ":" not in value and "\\" not in value):
        raise ValueError("Repository must use HTTP or HTTPS")
    allowed = os.environ.get("MINO_FABRIC_ALLOWED_REPOS")
    if allowed is not None and not any(value.startswith(p.strip()) for p in allowed.split(",") if p.strip()):
        raise ValueError("Repository is not allowed")
    return value


def _normalize(payload: dict) -> dict:
    validate_repo_url(payload.get("repo_url"))
    revision = payload.get("revision")
    if not isinstance(revision, str) or not re.fullmatch(REVISION_PATTERN, revision):
        raise ValueError("Revision must be a 40-character hexadecimal SHA")
    cases = payload.get("cases")
    if (not isinstance(cases, list) or not 1 <= len(cases) <= 64
            or any(not isinstance(case, str) or not re.fullmatch(CASE_PATTERN, case) for case in cases)):
        raise ValueError("Expected 1 to 64 valid case IDs")
    required = ("client_request_id", "repo_url", "revision", "platform", "device_id")
    optional = ("base_url", "bundle_id", "parent_run_id")
    normalized = {key: payload[key].strip() for key in required}
    if not all(normalized.values()):
        raise ValueError("Required run fields must be non-empty")
    normalized["project_id"] = (payload.get("project_id") or "").strip()
    normalized.update({key: (payload.get(key) or "").strip() or None for key in optional})
    normalized["cases"] = list(cases)
    normalized["platform"] = normalized["platform"].lower()
    normalized["timeout_seconds"] = payload.get("timeout_seconds", 3600)
    return normalized


def _runner_argv(run_id: str, payload: dict) -> list[str]:
    command = os.environ.get("MINO_RUNNER_CMD", "").strip()
    if not command:
        argv = ["python3", "-m", "mino_runner"]
    else:
        try:
            argv = json.loads(command) if command.startswith("[") else shlex.split(command)
        except ValueError:
            argv = None
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) and arg for arg in argv):
            raise ValueError("MINO_RUNNER_CMD must specify a command")
    argv.extend([
        "run", "--run-id", run_id, "--repo", payload["repo_url"], "--sha", payload["revision"],
        "--platform", payload["platform"],
    ])
    argv.extend(["--cases", ",".join(payload["cases"]), "--timeout", str(max(10, payload["timeout_seconds"] - 10))])
    for option in ("base_url", "bundle_id"):
        if payload[option]:
            argv.extend(["--" + option.replace("_", "-"), payload[option]])
    return argv


def _settings() -> tuple[int, float]:
    ttl = int(os.environ.get("CCG_FABRIC_LEASE_TTL", "90"))
    poll = float(os.environ.get("CCG_FABRIC_POLL_INTERVAL", "2"))
    if ttl <= 0 or not math.isfinite(poll) or poll <= 0:
        raise ValueError("Fabric lease TTL and poll interval must be positive")
    return ttl, poll


def _remote_id(response, key: str) -> str:
    if isinstance(response, dict):
        nested = response.get(key.removesuffix("_id"))
        if isinstance(nested, dict):
            response = nested
        value = response.get(key) or response.get("id")
        if isinstance(value, str) and value.strip():
            return value
    raise fabric.FabricError(502, "fabric_invalid_response", f"Fabric response is missing {key}")


def _release(lease_id: str | None):
    if not lease_id:
        return
    try:
        fabric.release_lease(lease_id)
    except fabric.FabricError as exc:
        if exc.status_code not in {404, 410}:
            logger.warning("Fabric lease release failed for %s (HTTP %s)", lease_id, exc.status_code)
    except Exception:
        logger.warning("Fabric lease release failed for %s", lease_id)


def _job(response) -> dict:
    job = response.get("job", response) if isinstance(response, dict) else None
    return job if isinstance(job, dict) else {}


def _job_state(job: dict) -> str | None:
    return _JOB_STATES.get(_state(job.get("status") or job.get("state")))


def _request_stop(job_id: str) -> bool:
    job = _job(fabric.cancel_job(job_id))
    if job.get("status") or job.get("state"):
        return bool(_job_state(job))
    # A 204 acknowledges the request without confirming that the job stopped.
    try:
        return bool(_job_state(_job(fabric.get_job(job_id))))
    except fabric.FabricError:
        logger.warning("Fabric cancellation pending for %s", job_id)
        return False


def _cancel_remote(job_id: str) -> bool:
    try:
        return _request_stop(job_id)
    except Exception:
        logger.warning("Fabric job cleanup could not cancel %s", job_id)
        return False


def _check_replay(run: dict, request_digest: str) -> dict:
    if run["request_digest"] != request_digest:
        raise RunConflict("client_request_id already belongs to a different request")
    return run


def start_run(owner_user_id: str, payload: dict, public_base_url: str) -> dict:
    payload = _normalize(payload)
    request_digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    previous = store.get_run_by_client_request_id(owner_user_id, payload["client_request_id"])
    if previous:
        return _check_replay(previous, request_digest)
    if not fabric.is_configured():
        raise fabric.FabricError(503, "fabric_disabled", "CCG Fabric is not configured")
    ttl, poll = _settings()
    timeout = payload["timeout_seconds"]
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("timeout_seconds must be a positive integer")
    if not public_base_url:
        raise ValueError("Nexus public URL is required")

    run_id = uuid4().hex
    argv = _runner_argv(run_id, payload)
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    run, created = store.create_run(run_id, owner_user_id, request_digest, token_hash, payload)
    if not created:
        return _check_replay(run, request_digest)

    lease_id = job_id = None
    handed_off = False
    failure = None
    try:
        # Nexus run IDs scope Fabric idempotency to this owner and request.
        lease = fabric.acquire_lease(payload["device_id"], owner_user_id, ttl, run_id)
        lease_id = _remote_id(lease, "lease_id")
        sn = (lease["lease"] if isinstance(lease.get("lease"), dict) else lease).get("sn")
        if isinstance(sn, str) and sn.strip():
            argv.extend(["--device-sn", sn.strip()])
        lease_acquired = time.monotonic()
        if store.update_run(run_id, expected_status="starting", fabric_lease_id=lease_id) is None:
            return store.get_run(run_id)
        env = {
            "MINO_UPLOAD_URL": f"{public_base_url.rstrip('/')}{RUN_PATH}/{run_id}/artifacts",
            "MINO_UPLOAD_TOKEN": token,
        }
        job_id = _remote_id(fabric.start_job(lease_id, run_id, argv, env, timeout), "job_id")
        run = store.update_run(run_id, expected_status="starting", status="running", fabric_job_id=job_id)
        if run is None:
            # Cancellation raced with submission. Keep the lease until the job stops.
            run = store.update_run(run_id, expected_status="cancelling", fabric_job_id=job_id)
            if run is None:
                return store.get_run(run_id)
        _start_monitor(run, token, ttl, poll, timeout, lease_acquired)
        handed_off = True
        return run
    except fabric.FabricError as exc:
        failure = exc.message.replace(token, "[redacted]")
        raise fabric.FabricError(exc.status_code, exc.code.replace(token, "[redacted]"), failure) from None
    except Exception:
        failure = "Failed to initialize Fabric job monitoring"
        raise
    finally:
        if not handed_off and lease_id:
            if not job_id or _cancel_remote(job_id):
                if not _finish_cancel(run_id, lease_id):
                    _release(lease_id)
        if failure is not None:
            _fail_start(run_id, failure)


def _fail_start(run_id: str, message: str):
    changes = dict(status="failed", error_message=message, finished_at=store.now())
    if store.update_run(run_id, expected_status="starting", **changes) is None:
        store.update_run(run_id, expected_status="running", **changes)


def _state(value) -> str:
    return value.strip().lower().replace("-", "_") if isinstance(value, str) else ""


def _decode_receipt(raw: str | bytes, token: str) -> dict | None:
    try:
        receipt = json.loads(raw)
        if not isinstance(receipt, dict):
            return None
        if _state(receipt.get("framework_status") or receipt.get("status")) in _FRAMEWORK_STATES:
            encoded = json.dumps(receipt, allow_nan=False)
            return json.loads(encoded.replace(token, "[redacted]")) if token else receipt
    except (ValueError, RecursionError):
        pass
    return None


def _receipt(run_id: str, job: dict, token: str) -> dict | None:
    for key in ("stdout_tail", "stdout"):
        output = job.get(key)
        if not isinstance(output, str):
            continue
        for line in reversed(output.splitlines()):
            if line.startswith(_RESULT_MARKER):
                receipt = _decode_receipt(line[len(_RESULT_MARKER):], token)
                if receipt:
                    return receipt
                break
    for item in reversed(artifact_store.list_artifacts(run_id)):
        if (item["case_id"], item["name"], item["status"]) != ("_run", "_runner_result.json", "ready"):
            continue
        try:
            raw = artifact_store.read_artifact_bytes(run_id, item["artifact_id"])
            return _decode_receipt(raw, token)
        except (OSError, RuntimeError, ValueError):
            logger.warning("Cannot read runner receipt for %s", run_id)
            break
    return None


def _terminal_update(run_id: str, job: dict, job_state: str, token: str) -> dict:
    receipt = _receipt(run_id, job, token)
    framework = None
    if receipt is not None:
        framework = _FRAMEWORK_STATES.get(_state(receipt.get("framework_status") or receipt.get("status")))
        reported = _FRAMEWORK_STATES.get(_state(receipt.get("status")))
        if framework == "passed" and reported not in {None, "passed"}:
            framework = reported
        if framework == "passed" and any(receipt.get(key) is False for key in ("passed", "ok", "success")):
            framework = "failed"
    exit_code = job.get("exit_code")
    if job_state == "passed" and exit_code is not None and exit_code != 0:
        job_state = "failed"
    error = None
    if framework == "completed" and receipt is not None and job_state in {"passed", "failed"}:
        summary = receipt.get("summary") if isinstance(receipt.get("summary"), dict) else {}
        total = summary.get("total")
        passed = summary.get("passed")
        failed = summary.get("failed", 0)
        errors = summary.get("error", 0)
        skipped = summary.get("skipped", 0)
        all_passed = (
            isinstance(total, int) and total > 0
            and passed == total and failed == 0 and errors == 0 and skipped == 0
            and exit_code in (None, 0) and job_state == "passed"
        )
        if all_passed:
            job_state, error = "passed", None
        elif isinstance(total, int) and total == 0:
            job_state, error = "failed", "No test cases executed"
        elif isinstance(failed, int) and failed > 0 and errors == 0:
            job_state, error = "failed", None
        else:
            job_state = "failed"
            error = "Runner completed with non-passing or errored cases"
    elif job_state != "passed":
        error = f"Fabric job {job_state}"
    elif framework is None:
        job_state, error = "failed", "Missing or invalid runner result receipt"
    elif framework != "passed":
        job_state = framework if framework in TERMINAL else "failed"
        error = f"Runner framework reported {framework}"
    return dict(status=job_state, framework_status=framework, error_message=error,
                summary=receipt.get("summary") if receipt is not None else None,
                result=receipt.get("result", receipt) if receipt is not None else None,
                finished_at=store.now())


def _finish_cancel(run_id: str, lease_id: str | None) -> dict | None:
    updated = store.update_run(run_id, expected_status="cancelling", status="cancelled", finished_at=store.now())
    if updated:
        _release(lease_id)
    return updated


_monitors: set[str] = set()
_monitor_lock = threading.Lock()


def _start_monitor(run: dict, token: str, ttl: int, poll: float, timeout: float, lease_acquired: float):
    run_id = run["run_id"]

    def watch():
        try:
            if run["status"] == "cancelling" and _cancel_remote(run["fabric_job_id"]):
                _finish_cancel(run_id, run["fabric_lease_id"])
                return
            _monitor(run_id, run["fabric_lease_id"], run["fabric_job_id"], token, ttl, poll, timeout, lease_acquired)
        finally:
            with _monitor_lock:
                _monitors.discard(run_id)

    with _monitor_lock:
        if run_id in _monitors:
            return
        _monitors.add(run_id)
        try:
            threading.Thread(target=watch, name=f"fabric-{run_id}", daemon=True).start()
        except Exception:
            _monitors.discard(run_id)
            raise


def _monitor(run_id: str, lease_id: str, job_id: str, token: str, ttl: int,
             poll: float, timeout: float, lease_acquired: float):
    expiry = lease_acquired + ttl
    renew_at = lease_acquired + ttl / 2
    deadline = time.monotonic() + timeout + poll
    interval = min(poll, ttl / 4)
    try:
        while True:
            run = store.get_run(run_id)
            if not run or run["status"] not in ("running", "cancelling"):
                return
            cancelling = run["status"] == "cancelling"
            try:
                job = _job(fabric.get_job(job_id))
                state = _job_state(job)
                if state:
                    if cancelling:
                        _finish_cancel(run_id, lease_id)
                    elif store.update_run(run_id, expected_status="running",
                                          **_terminal_update(run_id, job, state, token)):
                        _release(lease_id)
                    else:
                        _finish_cancel(run_id, lease_id)
                    return
            except fabric.FabricError as exc:
                logger.warning("Fabric job poll failed for %s (HTTP %s)", run_id, exc.status_code)
            now = time.monotonic()
            if cancelling:
                # Stop renewing. A pending cancel must never free a live lease.
                if now >= expiry:
                    _finish_cancel(run_id, lease_id)
                    return
            elif now >= expiry or now >= deadline:
                status = "timed_out" if now >= deadline else "failed"
                message = "Fabric job deadline expired" if status == "timed_out" else "Fabric lease renewal expired"
                if store.update_run(run_id, expected_status="running", status=status,
                                    error_message=message, finished_at=store.now()):
                    if _cancel_remote(job_id) or now >= expiry:
                        _release(lease_id)
                    return
            elif lease_id and now >= renew_at:
                try:
                    fabric.renew_lease(lease_id, ttl)
                    now = time.monotonic()
                    expiry, renew_at = now + ttl, now + ttl / 2
                except fabric.FabricError as exc:
                    logger.warning("Fabric lease renewal failed for %s (HTTP %s)", run_id, exc.status_code)
            time.sleep(interval)
    except Exception:
        logger.exception("Fabric monitor failed for run %s", run_id)
        if store.update_run(run_id, expected_status="running", status="failed",
                            error_message="Fabric job monitoring failed", finished_at=store.now()):
            if _cancel_remote(job_id):
                _release(lease_id)


def _resume(run: dict):
    ttl, poll = _settings()
    elapsed = (datetime.now(UTC) - datetime.fromisoformat(run["created_at"])).total_seconds()
    remaining = max(0, run["timeout_seconds"] - max(0, elapsed))
    # Only the upload token hash survives a restart.
    _start_monitor(run, "", ttl, poll, remaining, time.monotonic())


def recover_in_flight_runs() -> int:
    recovered = 0
    for run in store.list_in_flight_runs():
        run_id, status = run["run_id"], run["status"]
        try:
            if status != "starting" and run["fabric_job_id"] and fabric.is_configured():
                _resume(run)
            elif status == "cancelling":
                _finish_cancel(run_id, run["fabric_lease_id"])
            else:
                dispatched = status == "running" and run["fabric_job_id"]
                message = ("Server restarted without Fabric configured" if dispatched
                           else "Server restarted before job dispatch")
                if store.update_run(run_id, expected_status=status, status="failed",
                                    error_message=message, finished_at=store.now()) and not dispatched:
                    _release(run["fabric_lease_id"])
            recovered += 1
        except Exception:
            logger.exception("Could not recover Fabric run %s", run_id)
    return recovered


def owned_run(owner_user_id: str, run_id: str) -> dict:
    run = store.get_run(run_id)
    if run is None or run["owner_user_id"] != owner_user_id:
        raise LookupError("Fabric run not found")
    return run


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
            # Inspect the lease atomically with the transition. The submitter may
            # have acquired it since owned_run() returned.
            if status == "starting" and not run["fabric_lease_id"]:
                return _finish_cancel(run_id, None) or store.get_run(run_id)
            break
    job_id = run["fabric_job_id"]
    if not job_id:
        # The submitting thread will attach the job or clean up a failed dispatch.
        return store.get_run(run_id)
    try:
        if _request_stop(job_id):
            _finish_cancel(run_id, run["fabric_lease_id"])
    finally:
        current = store.get_run(run_id)
        if current["status"] == "cancelling":
            _resume(current)
    return current
