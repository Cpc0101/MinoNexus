"""Atomic device/account/domain admission, using the account allocator's transaction."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
import threading
import time
from mino_nexus.core.ids import prefixed
from sqlalchemy import text
from sqlalchemy.orm import Session
from mino_nexus.resources.accounts.env_scope import account_matches_env
from mino_nexus.core.database import session_scope
from mino_nexus.core.deadline_worker import DeadlineWorker
from mino_nexus.platform.identity import require_user_id, execution_user
from mino_nexus.models.execution_resource import ExecutionResource, ResourceDomain

TTL = 90
_LEASE_CAPACITY = 96
_LEASE_SLOTS = threading.BoundedSemaphore(_LEASE_CAPACITY)
_LEASE_WORKER = DeadlineWorker("resource-renewal", _LEASE_CAPACITY)
_LEASE_ENGINE = None
_LEASE_START_BUDGET = 3.0
_LEASE_BUSY_MS = 100
_STRICT_LOCAL_LEASE = "commit_before_expiry.v1"
_LEASE_HANDLE = ContextVar("local_lease_handle", default=None)
from mino_nexus.resources.resource_claim_tx import _claim, claim_in_transaction


@contextmanager
def admission(doc, case, *, project_id, package, platform):
    request = {"project_id": project_id, "package": package, "platform": platform,
        "run_id": doc["run_id"], "sn": case.get("sn") or doc.get("sn"), "case_id": case["case_id"],
        "execution_unit_id": case["execution_unit_id"], "app_id": doc.get("app_id", ""),
        "env": doc.get("env_profile") or "test", "owner": require_user_id(),
        "attempt_id": prefixed("resource"), "claimed": False, "reason": ""}
    token = _claim.set(request)
    try:
        yield request
    finally:
        _claim.reset(token)


def claim_without_account():
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        return claim_in_transaction(db)


def _same_attempt(row, request):
    return all(getattr(row, field) == request.get(key) for field, key in (
        ("run_id", "run_id"), ("owner_user_id", "owner"), ("sn", "sn"),
        ("project_id", "project_id"), ("execution_unit_id", "execution_unit_id"), ("attempt_id", "attempt_id")))


def _attempt_rows(db, request):
    rows = db.query(ExecutionResource).filter_by(attempt_id=request["attempt_id"], owner_user_id=request["owner"]).all()
    expected = request.get("resource_epochs") or {}
    valid = bool(expected) and {row.resource_key: row.epoch for row in rows} == expected
    return rows, valid and all(_same_attempt(row, request) for row in rows)


def renew_device_leases(db, request: dict, expires_at: str) -> None:
    """Renew every lease for this run/sn/package.

    A device lease belongs to the run's target, not to one case. Web runs
    execute several cases concurrently and each heartbeat must renew the same
    lease instead of silently finding no row for its own case_id.
    """
    from mino_nexus.models.resource_ops import DeviceResourceLease
    for lease in db.query(DeviceResourceLease).filter_by(
            run_id=request["run_id"], sn=request["sn"],
            package_id=request["package"]).all():
        lease.expires_at = expires_at


def renew(request):
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        from mino_nexus.models.scout_record import ScoutRecord
        # An account may have been leased by a separate callback thread after dispatch.
        receipts = db.query(ScoutRecord).filter_by(task_id=request["run_id"], sn=request["sn"],
                                                   owner_user_id=request["owner"]).all()
        receipt = next((row for row in receipts if (row.context or {}).get("resource_request", {}).get("attempt_id") == request["attempt_id"]), None)
        durable = bool(receipt and receipt.status in {"queued", "running"})
        saved = (receipt.context or {}).get("resource_request") or {} if receipt else {}
        strict = _STRICT_LOCAL_LEASE in (request.get("local_lease_contract"), saved.get("local_lease_contract"))
        if durable:
            from mino_nexus.resources.scout_receipt_verification import active
            context = receipt.context or {}
            if active(context) or (not receipt.summary_version and context.get("scoped_store")
                                   and (context.get("submission_fence") or {}).get("outstanding") is True):
                # Lack of a receipt is not evidence of lease loss or permission to cancel/release resources.
                if strict:
                    rows, valid = _attempt_rows(db, {**request, "resource_epochs": saved.get("resource_epochs")})
                    return valid and all(row.state == "held" and row.expires_at > time.time() for row in rows)
                return True
        if saved:
            request["resource_epochs"] = saved.get("resource_epochs") or request.get("resource_epochs")
        if strict:
            request["local_lease_contract"] = _STRICT_LOCAL_LEASE
        return _renew_in_transaction(db, request, durable=durable and not strict)


def _renew_in_transaction(db, request, *, durable=False, strict_session="", expiry_receipt=False):
    from mino_nexus.models.pool_account import PoolAccount
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.casework.execution_policy import remaining

    rows, valid = _attempt_rows(db, request)
    current_time = time.time()
    run = db.get(AppRegressionRun, request["run_id"])
    valid = (valid and run is not None and run.owner_user_id == request["owner"]
             and run.status in {"running", "queued"} and remaining(run.payload) != 0
             and (request.get("local_lease_contract") != _STRICT_LOCAL_LEASE or not run.payload.get("cancel_requested"))
             and all(row.state == "held" and (row.expires_at > current_time or durable) for row in rows))
    accounts = {}
    if valid:
        for account_id in {row.detail.get("account_id") for row in rows} - {"", None}:
            account = db.get(PoolAccount, account_id)
            lease = account.lease or {} if account else {}
            try:
                expiry = datetime.fromisoformat(str(lease.get("expires_at") or "")).timestamp()
            except (TypeError, ValueError, OverflowError):
                expiry = 0
            if (account is None or account.locked or account.project_id != request["project_id"]
                    or not account_matches_env(account, request["env"])
                    or str(lease.get("env") or account.env or "") != request["env"] or (expiry <= current_time and not durable)
                    or any(lease.get(key) != request[key] for key in ("run_id", "case_id", "sn"))
                    or (strict_session and lease.get("session_id") != strict_session)):
                valid = False
                break
            accounts[account_id] = account
    if not valid:
        if not strict_session:
            for row in rows:
                if (_same_attempt(row, request) and row.state == "held"
                        and (request.get("resource_epochs") or {}).get(row.resource_key) == row.epoch):
                    row.state = "isolated"
            request["reason"] = "resource_lease_lost"
        return False
    expiry = current_time + TTL
    for row in rows:
        row.expires_at = expiry
    expires_at = datetime.fromtimestamp(expiry, timezone.utc).isoformat()
    for account in accounts.values():
        account.lease = {**account.lease, "expires_at": expires_at}
    renew_device_leases(db, request, expires_at)
    return expiry if expiry_receipt else True


def revalidate(*, owner, sn, task_id, session_id, attempt_id, case_id, node_id, process_generation):
    """Renew an existing verified, unexpired attempt without ordinary lease shortcuts."""
    from mino_nexus.core.stable_digest import digest
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.records.write_state import blocking_actions, case_attempt_scopes
    from mino_nexus.resources.resource_claim_tx import execution_resource_key
    from mino_nexus.resources.scout_receipt_verification import active

    if require_user_id() != owner or not process_generation:
        raise PermissionError("lease_revalidation_scope_mismatch")
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        receipt = db.get(ScoutRecord, session_id)
        if receipt is None or (receipt.task_id, receipt.attempt_id, receipt.owner_user_id,
                receipt.case_id, receipt.node_id, receipt.sn) != (task_id, attempt_id, owner, case_id, node_id, sn):
            raise PermissionError("lease_revalidation_scope_mismatch")
        context = receipt.context or {}
        summary = receipt.summary or {}
        observation = context.get("receipt_observation") or {}
        if (receipt.cancel_requested or receipt.status not in {"queued", "running"}
                or not receipt.summary_version or observation.get("source") != "authenticated_scout"
                or observation.get("summary_version") != receipt.summary_version
                or summary.get("scout_process_generation") != process_generation
                or summary.get("sealed") is True or summary.get("resource_isolated") is True
                or summary.get("execution_started") not in {"no", "yes"}
                or summary.get("debug_state") == "write_stopped"
                or active(context) or (context.get("receipt_verification") or {}).get("quarantine_retained")
                or (context.get("manual_receipt_closure") or {}).get("state") == "closed"):
            raise PermissionError("lease_revalidation_receipt_unconfirmed")
        request = dict(context.get("resource_request") or {})
        binding = context.get("revalidation_resource_binding")
        epochs = request.get("resource_epochs") or {}
        unit = (receipt.payload or {}).get("execution_unit_id")
        web = (receipt.payload or {}).get("platform") == "web"
        if (not request.get("attempt_id") or not unit or not isinstance(epochs, dict)
                or binding != {"task_id": task_id, "session_id": session_id, "attempt_id": attempt_id,
                               "resource_attempt_id": request["attempt_id"]}
                or execution_resource_key(sn, task_id, unit, web) not in epochs
                or (request.get("run_id"), request.get("owner"), request.get("case_id"),
                    request.get("sn"), request.get("execution_unit_id")) != (task_id, owner, case_id, sn, unit)):
            raise PermissionError("lease_revalidation_resources_unconfirmed")
        run = db.get(AppRegressionRun, task_id)
        doc = (run.payload or {}) if run else {}
        case = next((case for case in doc.get("cases", []) if case.get("execution_unit_id") == unit), {})
        if (run is None or run.owner_user_id != owner or run.status not in {"queued", "running"}
                or doc.get("cancel_requested")
                or (case.get("case_id"), case.get("sn"), case.get("session_id") or case.get("report_run_id"))
                    != (case_id, sn, session_id)
                or case.get("resource_isolated") is True
                or blocking_actions(doc, sn=sn, case_id=case_id, execution_unit_id=unit,
                                    web=web, attempt_scopes=case_attempt_scopes(doc))):
            raise PermissionError("lease_revalidation_write_fenced")
        if not _renew_in_transaction(db, request, strict_session=session_id):
            raise PermissionError("lease_revalidation_resources_unconfirmed")
        # Do not expose resource keys (including account IDs) to the worker.
        return digest({"resource_attempt_id": request["attempt_id"], "epochs": epochs})


@contextmanager
def lease_dispatch_slot():
    if not _LEASE_SLOTS.acquire(blocking=False):
        from mino_nexus.core.execution_pulse import yield_wait
        yield_wait()
        raise ValueError("resource_renewal_capacity")
    try:
        yield
    finally:
        _LEASE_SLOTS.release()


def start_renewal_worker():
    _LEASE_WORKER.start()


def close_renewal_worker():
    global _LEASE_ENGINE
    if _LEASE_WORKER.close() and _LEASE_ENGINE is not None:
        _LEASE_ENGINE.dispose()
        _LEASE_ENGINE = None


class _LeaseDeadline(Exception):
    pass


class _LeaseCommitUnknown(Exception):
    pass


def _strict_lease_pulse(original, handle, deadline, *, isolate=False, acknowledged_expiry=0.0):
    """Return the new expiry only after the original scope commits."""
    from mino_nexus.core.database import DB_PATH, dedicated_writer_engine, ensure_db, override_sqlite_busy_timeout
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.resources.scout_receipt_verification import active

    global _LEASE_ENGINE
    require_user_id(original["owner"])
    if handle.cancelled.is_set():
        raise _LeaseDeadline
    ensure_db()
    if _LEASE_ENGINE is None or str(_LEASE_ENGINE.url.database) != str(DB_PATH):
        if _LEASE_ENGINE is not None:
            _LEASE_ENGINE.dispose()
        _LEASE_ENGINE = dedicated_writer_engine()
    tx = deepcopy(original)
    with Session(_LEASE_ENGINE, autoflush=False) as db:
        override_sqlite_busy_timeout(db.connection(), _LEASE_BUSY_MS)
        db.execute(text("BEGIN IMMEDIATE"))
        if handle.cancelled.is_set() or (not isolate and time.monotonic() >= deadline):
            raise _LeaseDeadline
        candidates = db.query(ScoutRecord).filter_by(task_id=tx["run_id"], sn=tx["sn"], owner_user_id=tx["owner"]).all()
        matching = [row for row in candidates if (row.context.get("resource_request") or {}).get("attempt_id") == tx["attempt_id"]]
        if len(matching) > 1:
            return 0, None
        if matching:
            receipt = matching[0]
            saved = receipt.context["resource_request"]
            if any(saved.get(key) != tx.get(key) for key in ("owner", "run_id", "sn", "case_id", "project_id", "execution_unit_id")):
                return 0, None
            if not isolate and (receipt.cancel_requested or receipt.status not in {"running", "queued"}):
                return 0, None
            if not isolate and (active(receipt.context) or (not receipt.summary_version and receipt.context.get("scoped_store")
                                           and (receipt.context.get("submission_fence") or {}).get("outstanding") is True)):
                return None, None  # An uncertain Scout receipt is not an extension.
            tx["resource_epochs"] = saved.get("resource_epochs") or tx.get("resource_epochs")
        rows, valid = _attempt_rows(db, tx)
        previous_expiry = min((row.expires_at for row in rows), default=0) if valid else 0
        if isolate:
            if valid:
                for row in rows:
                    if row.state == "held":
                        row.state = "isolated"
                        if acknowledged_expiry:
                            row.expires_at = min(row.expires_at, acknowledged_expiry)
            expiry = 0
        else:
            expiry = _renew_in_transaction(db, tx, expiry_receipt=True)
        db.flush()
        if (handle.cancelled.is_set() or (not isolate and (time.monotonic() >= deadline
                or (expiry and time.time() >= previous_expiry)))):
            raise _LeaseDeadline
        try:
            db.commit()
        except Exception as exc:
            raise _LeaseCommitUnknown from exc
        return expiry, tx["resource_epochs"] if expiry else None


@contextmanager
def heartbeat(request):
    from math import inf
    from mino_nexus.core.sqlite_failure import is_contention

    request["local_lease_contract"] = _STRICT_LOCAL_LEASE
    original = deepcopy(request)
    require_user_id(original["owner"])
    ready = threading.Event()
    due = time.monotonic() + _LEASE_START_BUDGET
    expires = 0.0

    def pulse(handle):
        nonlocal due, expires
        failure = ""
        with execution_user(original["owner"]):
            try:
                expiry, epochs = _strict_lease_pulse(original, handle, due)
            except _LeaseDeadline:
                failure = "resource_renewal_deadline_missed"
            except _LeaseCommitUnknown:
                failure = "resource_renewal_commit_unknown"
            except Exception as exc:
                if is_contention(exc) and time.monotonic() < due:
                    _LEASE_WORKER.arm(handle, delay=.2, priority=due if expires else inf)
                    return
                failure = "resource_renewal_failed"
            else:
                if expiry is None and time.monotonic() < due:
                    _LEASE_WORKER.arm(handle, delay=.4, priority=due if expires else inf)
                    return
                if expiry and time.monotonic() < due and expiry > time.time() and not handle.cancelled.is_set():
                    expires = expiry
                    original["resource_epochs"] = request["resource_epochs"] = epochs
                    due = time.monotonic() + max(0.0, expiry - time.time())
                    ready.set()
                    _LEASE_WORKER.arm(handle, delay=min(TTL / 3, max(0.0, due - time.monotonic())), priority=due)
                    return
                failure = "resource_lease_lost"
            if handle.cancelled.is_set():
                return
            request["reason"] = failure
            ready.set()
            if expires:
                try:
                    _strict_lease_pulse(original, handle, due, isolate=True, acknowledged_expiry=expires)
                except Exception:
                    # The expired epoch remains fenced; reconciliation keeps the original receipt.
                    pass
            _LEASE_WORKER.revoke(handle)

    handle = _LEASE_WORKER.reserve(pulse, delay=0, priority=inf)
    if handle is None:
        from mino_nexus.core.execution_pulse import yield_wait
        yield_wait()
        raise ValueError("resource_renewal_capacity")
    token = _claim.set(request)
    handle_token = _LEASE_HANDLE.set(handle)
    try:
        if not ready.wait(_LEASE_START_BUDGET) or not expires or request.get("reason"):
            raise ValueError(request.get("reason") or "resource_lease_lost")
        request["local_lease_started"] = True
        yield
    finally:
        # Once lost, the current tick can only quarantine its original epoch.
        if not expires or not request.get("reason"):
            _LEASE_WORKER.revoke(handle)
        else:
            _LEASE_WORKER.detach(handle)
        try:
            if expires and request.get("reason"):
                _preserve_local_isolation(original, expires)
        finally:
            _LEASE_HANDLE.reset(handle_token)
            _claim.reset(token)


def _preserve_local_isolation(request, acknowledged_expiry):
    """Ensure a failed local lease stays protected before run-wide release can inspect it."""
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        rows, _ = _attempt_rows(db, request)
        epochs = request.get("resource_epochs") or {}
        for row in rows:
            if row.state == "held" and _same_attempt(row, request) and epochs.get(row.resource_key) == row.epoch:
                row.state = "isolated"
                row.expires_at = min(row.expires_at, acknowledged_expiry)


def require_dispatch_lease(run_id, sn):
    if _claim.get() is not None:
        with session_scope() as db:
            assert_current(run_id, sn, db=db)


def local_lease_guard():
    request, handle = _claim.get(), _LEASE_HANDLE.get()
    if request is None or handle is None:
        return None

    def guard(*, verify_epochs=True):
        # The callback retains its independently authenticated connection context.
        if request.get("reason") or handle.cancelled.is_set():
            raise ValueError("resource_lease_lost")
        if verify_epochs:
            with session_scope() as db:
                _assert_lease_request(db, request, handle, request["run_id"], request["sn"])

    return guard


def release(run_id, sn="", *, attempt_id=""):
    from mino_nexus.records.write_state import protected
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.resources.accounts.admission import release_predeclared
    released = False
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        dispatched = db.query(ScoutRecord).filter_by(task_id=run_id).all()
        if dispatched and not attempt_id:
            return False
        durable_attempts = {(entry.context or {}).get("resource_request", {}).get("attempt_id")
                            for entry in dispatched}
        query = db.query(ExecutionResource).filter_by(run_id=run_id)
        if sn:
            query = query.filter_by(sn=sn)
        if attempt_id:
            query = query.filter_by(attempt_id=attempt_id)
        for row in query.all():
            if row.state == "released" or row.attempt_id in durable_attempts:
                continue  # Only the evidence-bound settlement may release a durable attempt.
            if row.state == "isolated" or row.expires_at <= time.time() or protected(run_id, db=db, sn=row.sn):
                # Expiry or an unknown effect stays isolated. Deleting the ledger
                # is not a release; stop evidence plus a package baseline commits
                # device isolation and account leases together.
                row.state = "isolated"
            else:
                row.state = "released"
                if attempt_id:
                    released = release_predeclared(db, row) or released
    return released


def assert_current(run_id, sn, *, db):
    request = _claim.get()
    if request is not None:
        _assert_lease_request(db, request, _LEASE_HANDLE.get(), run_id, sn)
        return
    rows = db.query(ExecutionResource).filter_by(run_id=run_id, sn=sn).filter(ExecutionResource.state != "released").all()
    if rows and any(row.state != "held" or row.expires_at <= time.time() for row in rows):
        raise ValueError("resource_lease_expired")


def _assert_lease_request(db, request, handle, run_id, sn):
    if (request["run_id"] != run_id or request["sn"] != sn or request.get("reason")
            or (handle is not None and handle.cancelled.is_set())):
        raise ValueError("resource_lease_lost")
    # A sibling Web unit's isolated or expired rows do not gate this attempt.
    rows, valid = _attempt_rows(db, request)
    if not valid or any(row.state != "held" or row.expires_at <= time.time() for row in rows):
        raise ValueError("resource_lease_lost")
