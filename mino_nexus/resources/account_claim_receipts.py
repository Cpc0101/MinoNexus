"""Non-secret, durable callback identities; unknown claims are never replayed."""
from contextvars import ContextVar
from copy import deepcopy
import hashlib
import json
from datetime import datetime, timezone

current = ContextVar("account_claim_receipt", default=None)


def begin(session_id, node_id, run_id, request_id, params):
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.scout_record import ScoutRecord
    outer = params.get("outer_request_id")
    ordinal = params.get("claim_ordinal")
    if (outer is not None and (not isinstance(outer, str) or not outer or len(outer) > 200
                              or any(ord(char) < 32 for char in outer))):
        raise ValueError("account_claim_outer_request_invalid")
    if ordinal is not None and (type(ordinal) is not int or not 1 <= ordinal <= 10000):
        raise ValueError("account_claim_ordinal_invalid")
    fingerprint = hashlib.sha256(json.dumps(params, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutRecord, session_id)
        _scope(row, node_id, run_id)
        context = deepcopy(row.context or {})
        receipts = context.setdefault("account_claim_receipts", {})
        old = receipts.get(request_id)
        if old:
            if old["fingerprint"] != fingerprint:
                raise ValueError("account_claim_identity_conflict")
            return False, deepcopy(old)
        if len(receipts) >= 10000:
            raise ValueError("account_claim_receipt_limit")
        slot = str(params.get("slot") or "default").strip() or "default"
        if any(item.get("slot") == slot and item.get("outcome") == "unknown" for item in receipts.values()):
            raise PermissionError("account_claim_unresolved")
        if row.cancel_requested or row.status not in {"queued", "running"}:
            raise PermissionError("account_claim_execution_ended")
        receipt = {"claim_request_id": request_id, "fingerprint": fingerprint, "outcome": "unknown", "slot": slot,
                   "reserved_at": datetime.now(timezone.utc).isoformat(),
                   **{key: params[key] for key in ("outer_request_id", "claim_ordinal") if key in params}}
        receipts[request_id] = receipt
        row.context = context
        return True, deepcopy(receipt)


def _scope(row, node_id, run_id):
    from mino_nexus.platform.identity import require_user_id
    if (row is None or row.node_id != node_id or row.task_id != run_id
            or row.owner_user_id != require_user_id()):
        raise PermissionError("account_claim_scope_mismatch")


def read(session_id, node_id, run_id, request_id):
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.scout_record import ScoutRecord
    with session_scope() as db:
        row = db.get(ScoutRecord, session_id)
        _scope(row, node_id, run_id)
        receipt = (row.context or {}).get("account_claim_receipts", {}).get(request_id)
        result = deepcopy(receipt or {"claim_request_id": request_id, "outcome": "unknown", "recorded": False})
        result.pop("fingerprint", None)
        if result.get("account_id"):
            from mino_nexus.models.pool_account import PoolAccount
            lease = db.query(PoolAccount.lease).filter(PoolAccount.id == result["account_id"]).scalar() or {}
            result["current_lease_matches"] = bool(lease) and all(
                lease.get(key, "") == value for key, value in result["lease_owner"].items())
        return result


def allocated(row, account_id, lease):
    binding = current.get()
    if binding is None:
        return
    session_id, request_id = binding
    if row.session_id != session_id:
        raise PermissionError("account_claim_scope_mismatch")
    context = deepcopy(row.context or {})
    receipt = context["account_claim_receipts"][request_id]
    owner = {key: lease.get(key, "") for key in ("run_id", "session_id", "case_id", "sn", "slot")}
    if receipt["outcome"] == "allocated":
        if receipt["account_id"] != account_id or receipt["lease_owner"] != owner:
            raise PermissionError("account_claim_identity_conflict")
        return
    receipt.update(outcome="allocated", account_id=account_id,
                   allocated_at=datetime.now(timezone.utc).isoformat(), lease_owner=owner)
    row.context = context


def read_owned(session_id, request_id):
    from mino_nexus.resources.scout_record_store import get
    row = get(session_id)
    if row is None:
        raise PermissionError("account_claim_scope_mismatch")
    return read(session_id, row["node_id"], row["task_id"], request_id)


def confirm_existing(session_id, request_id, account_id):
    """A cached slot still needs a receipt; no allocation or credentials are read."""
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.pool_account import PoolAccount
    from mino_nexus.models.scout_record import ScoutRecord
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ScoutRecord, session_id)
        if row is None:
            raise PermissionError("account_claim_scope_mismatch")
        _scope(row, row.node_id, row.task_id)
        receipt = (row.context or {})["account_claim_receipts"][request_id]
        if row.cancel_requested or row.status not in {"queued", "running"}:
            raise PermissionError("account_claim_execution_ended")
        if receipt["outcome"] == "allocated" and receipt["account_id"] != account_id:
            raise PermissionError("account_claim_identity_conflict")
        lease = db.query(PoolAccount.lease).filter(PoolAccount.id == account_id).scalar() or {}
        if (lease.get("run_id"), lease.get("session_id"), lease.get("case_id"), lease.get("sn"), lease.get("slot") or "default") != (
                row.task_id, row.session_id, row.case_id, row.sn, receipt["slot"]):
            raise PermissionError("account_claim_lease_mismatch")
        if receipt["outcome"] != "allocated":
            allocated(row, account_id, lease)
