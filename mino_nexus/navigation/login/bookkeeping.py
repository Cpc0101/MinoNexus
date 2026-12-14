from __future__ import annotations

from copy import deepcopy
import math
import time
from typing import Any

from mino_nexus.navigation.login.policy import (  # noqa: F401
    DEFAULT_POLICY,
    MODES,
    clear_submission,
    configured_session_knowledge,
    normalize_policy,
    policy_for_context,
    submitted_account_enabled,
)


def _now_valid(ctx: Any, proof: Any, *, max_age: int = 90, observed_at: Any = None) -> bool:
    from mino_nexus.navigation.login.evidence import scope
    if not isinstance(proof, dict) or proof.get("scope") != scope(ctx):
        return False
    at = proof.get("at")
    now = time.monotonic()
    reference = now if observed_at is None else observed_at
    if type(reference) not in (int, float) or not math.isfinite(reference) or reference > now:
        return False
    age = reference - at if type(at) in (int, float) else float("inf")
    return (math.isfinite(age) and 0 <= age <= max_age
            and bool(proof.get("attempt_ref")) and bool(proof.get("observation_ref")))


def confirm_account_fill(ctx: Any, params: dict, *, attempt_ref: str, observation_ref: str) -> bool:
    clear_submission(ctx)
    if not submitted_account_enabled(ctx) or not attempt_ref or not observation_ref:
        return False
    from mino_nexus.resources.account_credential_text import lease_email_address, lease_phone_digits
    from mino_nexus.navigation.login.evidence import scope
    lease = getattr(ctx, "resource_lease", None) or {}
    account = getattr(ctx, "picked_account", None) or {}
    account_id = str(lease.get("account_id") or "")
    if not account_id or str(account.get("id") or "") != account_id:
        return False
    field = str(params.get("field") or "").lower()
    actual = str(params.get("text") or "").strip()
    expected = lease_email_address(account) if field in {"email", "login_email"} else lease_phone_digits(account) if field in {"phone", "login_phone"} else ""
    if not actual or actual != expected:
        return False
    ctx.login_account_fill_proof = {"scope": scope(ctx), "at": time.monotonic(),
        "attempt_ref": attempt_ref, "observation_ref": observation_ref}
    return True


def note_submit_result(ctx: Any, *, passed: bool, attempt_ref: str, observation_ref: str) -> bool:
    ctx.login_submission_proof = {}
    fill = getattr(ctx, "login_account_fill_proof", None)
    if (not passed or not submitted_account_enabled(ctx) or not _now_valid(ctx, fill)
            or not attempt_ref or not observation_ref):
        return False
    ctx.login_submission_proof = {**deepcopy(fill), "at": time.monotonic(),
        "fill_attempt_ref": fill["attempt_ref"], "attempt_ref": attempt_ref,
        "observation_ref": observation_ref}
    from mino_nexus.records.eventlog.writer import active_writer
    writer = active_writer()
    if writer:
        writer.append("login/submission_binding", {"source": "submitted_account",
            "fill_attempt_ref": fill["attempt_ref"], "submit_attempt_ref": attempt_ref,
            "ui_identity": "unknown", "authentication_verified": False})
    return True


def submission_current(ctx: Any, *, observed_at: Any = None) -> bool:
    proof = getattr(ctx, "login_submission_proof", None)
    if not submitted_account_enabled(ctx) or not _now_valid(ctx, proof, observed_at=observed_at):
        return False
    return observed_at is None or (type(observed_at) in (int, float) and observed_at >= proof["at"])
