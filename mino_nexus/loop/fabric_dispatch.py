"""Delegate runner jobs to Fabric and settle Nexus runs from remote receipts."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import secrets
import shlex
import threading
import time
from uuid import uuid4

from mino_nexus.casework import fabric_run_store as store
from mino_nexus.resources import ccg_fabric as fabric

logger = logging.getLogger(__name__)
FABRIC_PREFIX = "/fabric"
RUN_PATH = f"{FABRIC_PREFIX}/runs"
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


def _normalize(payload: dict) -> dict:
    required = ("client_request_id", "repo_url", "revision", "platform", "device_id")
    optional = ("base_url", "bundle_id", "parent_run_id")
    normalized = {key: payload[key].strip() for key in required}
    if not all(normalized.values()):
        raise ValueError("Required run fields must be non-empty")
    normalized["project_id"] = (payload.get("project_id") or "").strip()
    normalized.update({key: (payload.get(key) or "").strip() or None for key in optional})
    cases = [case.strip() for case in payload.get("cases", [])]
    if any(not case or "," in case for case in cases):
        raise ValueError("Case IDs must be non-empty and cannot contain commas")
    normalized["cases"] = cases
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
    if payload["cases"]:
        argv.extend(["--cases", ",".join(payload["cases"])])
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


def _release(lease_id: str):
    try:
        fabric.release_lease(lease_id)
    except fabric.FabricError as exc:
        if exc.status_code not in {404, 410}:
            logger.warning("Fabric lease release failed for %s (HTTP %s)", lease_id, exc.status_code)
    except Exception:
        logger.warning("Fabric lease release failed for %s", lease_id)


def _cancel_remote(job_id: str):
    try:
        fabric.cancel_job(job_id)
    except Exception:
        logger.warning("Fabric job cleanup could not cancel %s", job_id)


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
        lease_id = _remote_id(fabric.acquire_lease(payload["device_id"], owner_user_id, ttl, run_id), "lease_id")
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
            return store.get_run(run_id)
        threading.Thread(target=_monitor, name=f"fabric-{run_id}", daemon=True,
                         args=(run_id, lease_id, job_id, token, ttl, poll, timeout, lease_acquired)).start()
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
            if job_id:
                _cancel_remote(job_id)
            _release(lease_id)
        if failure is not None:
            _fail_start(run_id, failure)


def _fail_start(run_id: str, message: str):
    changes = dict(status="failed", error_message=message, finished_at=store.now())
    if store.update_run(run_id, expected_status="starting", **changes) is None:
        store.update_run(run_id, expected_status="running", **changes)


def _state(value) -> str:
    return value.strip().lower().replace("-", "_") if isinstance(value, str) else ""


def _receipt(job: dict, token: str) -> dict | None:
    for key in ("stdout_tail", "stdout"):
        output = job.get(key)
        if not isinstance(output, str):
            continue
        for line in reversed(output.splitlines()):
            if line.startswith(_RESULT_MARKER):
                try:
                    receipt = json.loads(line[len(_RESULT_MARKER):])
                    if isinstance(receipt, dict):
                        return json.loads(json.dumps(receipt, allow_nan=False).replace(token, "[redacted]"))
                except (ValueError, RecursionError):
                    pass
                break
    return None


def _terminal_update(job: dict, job_state: str, token: str) -> dict:
    receipt = _receipt(job, token)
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


def _monitor(run_id: str, lease_id: str, job_id: str, token: str, ttl: int,
             poll: float, timeout: int, lease_acquired: float):
    expiry = lease_acquired + ttl
    renew_at = lease_acquired + ttl / 2
    deadline = time.monotonic() + timeout + poll
    interval = min(poll, ttl / 4)
    release_here = True
    try:
        while True:
            run = store.get_run(run_id)
            status = run["status"] if run else None
            if status == "cancelled":
                release_here = False  # The cancelling request already released the lease.
                return
            if status == "cancelling":
                time.sleep(interval)
                continue
            if status != "running":
                return
            try:
                job = fabric.get_job(job_id)
                if isinstance(job, dict):
                    job = job.get("job", job)
                state = _JOB_STATES.get(_state(job.get("status") or job.get("state"))) if isinstance(job, dict) else None
                if state:
                    if store.update_run(run_id, expected_status="running", **_terminal_update(job, state, token)):
                        return
                    continue
            except fabric.FabricError as exc:
                logger.warning("Fabric job poll failed for %s (HTTP %s)", run_id, exc.status_code)
            now = time.monotonic()
            if now >= expiry or now >= deadline:
                status = "timed_out" if now >= deadline else "failed"
                message = "Fabric job deadline expired" if status == "timed_out" else "Fabric lease renewal expired"
                if store.update_run(run_id, expected_status="running", status=status,
                                    error_message=message, finished_at=store.now()):
                    _cancel_remote(job_id)
                    return
            elif now >= renew_at:
                try:
                    fabric.renew_lease(lease_id, ttl)
                    expiry, renew_at = now + ttl, now + ttl / 2
                except fabric.FabricError as exc:
                    logger.warning("Fabric lease renewal failed for %s (HTTP %s)", run_id, exc.status_code)
            time.sleep(interval)
    except Exception:
        logger.exception("Fabric monitor failed for run %s", run_id)
        if store.update_run(run_id, expected_status="running", status="failed",
                            error_message="Fabric job monitoring failed", finished_at=store.now()):
            _cancel_remote(job_id)
    finally:
        if release_here:
            _release(lease_id)


def owned_run(owner_user_id: str, run_id: str) -> dict:
    run = store.get_run(run_id)
    if run is None or run["owner_user_id"] != owner_user_id:
        raise LookupError("Fabric run not found")
    return run


def cancel_run(owner_user_id: str, run_id: str) -> dict:
    while True:
        run = owned_run(owner_user_id, run_id)
        status = run["status"]
        if status in TERMINAL or status == "cancelling":
            return run
        if status == "starting":
            # Startup checks this state before and after submitting, then cleans up its lease.
            updated = store.update_run(run_id, expected_status=status, status="cancelled", finished_at=store.now())
            if updated:
                return updated
        elif store.update_run(run_id, expected_status=status, status="cancelling"):
            break
    try:
        if run["fabric_job_id"]:
            fabric.cancel_job(run["fabric_job_id"])
    except Exception:
        store.update_run(run_id, expected_status="cancelling", status=status)
        raise
    if run["fabric_lease_id"]:
        _release(run["fabric_lease_id"])
    return store.update_run(run_id, expected_status="cancelling", status="cancelled", finished_at=store.now())
