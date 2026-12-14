from __future__ import annotations

import re
from typing import Any


def login_kind_from_ctx(ctx: Any) -> str:
    try:
        from mino_nexus.resources.otp_resolve import otp_context as _otp_context
        from mino_nexus.resources.otp_resolve import login_kind_from_secrets

        _doc, secrets, _otp = _otp_context(ctx)
        return login_kind_from_secrets(secrets)
    except Exception:
        return "phone"


def lease_email_address(acc: dict[str, Any] | None) -> str:
    row = acc if isinstance(acc, dict) else {}
    for key in ("email", "login_email"):
        val = str(row.get(key) or "").strip()
        if val and "@" in val:
            return val
    return ""


def lease_phone_digits(acc: dict[str, Any] | None) -> str:
    row = acc if isinstance(acc, dict) else {}
    raw = str(row.get("phone") or "").strip()
    if not raw:
        return ""
    digits = re.sub(r"\D", "", raw)
    if len(digits) >= 11:
        return digits[-11:]
    if len(digits) >= 10:
        return digits
    return ""


def normalize_input_text_for_lease(
    params: dict[str, Any] | None,
    *,
    ctx: Any = None,
) -> dict[str, Any]:
    out = dict(params or {})
    acc = dict(getattr(ctx, "picked_account", None) or {}) if ctx is not None else {}
    cursor = getattr(ctx, "_step_cursor", None) if ctx is not None else None
    state = getattr(cursor, "success_criteria_state", None)
    rows = state.get("milestones", []) if isinstance(state, dict) else []
    active = next((row for row in rows if isinstance(row, dict) and row.get("status") == "in_progress"), {})
    if active.get("id") == "otp_fill":
        code = str(acc.get("otp") or acc.get("sms_code") or "").strip()
        out["field"] = "sms_code"
        out["login_field"] = "sms_code"
        out["text"] = code
        if code:
            out.pop("_credential_unresolved", None)
        else:
            out["_credential_unresolved"] = "otp_missing"
        return out
    kind = login_kind_from_ctx(ctx) if ctx is not None else "phone"
    if active.get("id") == "account_fill":
        email = lease_email_address(acc)
        phone = lease_phone_digits(acc)
        if kind == "email" and email:
            field, value = "email", email
        elif phone:
            field, value = "phone", phone
        elif email:
            field, value = "email", email
        else:
            out["text"] = ""
            out["_credential_unresolved"] = "account_credential_missing"
            return out
        out["field"] = field
        out["login_field"] = field
        out["text"] = value
        out.pop("_credential_unresolved", None)
        return out
    field = str(out.get("field") or "text").strip().lower()
    email = lease_email_address(acc)
    _cred_fields = frozenset({"sms_code", "验证码", "otp", "password"})

    if email and field not in _cred_fields and field != "phone":
        use_lease_email = kind == "email" or field in ("email", "login_email")
        if not use_lease_email and field == "text" and ctx is not None:
            try:
                from mino_nexus.resources.otp_resolve import is_web_email_login

                use_lease_email = is_web_email_login(ctx)
            except Exception:
                use_lease_email = False
        if not use_lease_email and field == "text":
            mt = str(out.get("text") or "").strip()
            if mt != email and (not mt or "@" in mt):
                if not (mt and "@" not in mt and mt.isdigit()):
                    use_lease_email = True
        if use_lease_email:
            out["field"] = "email"
            out["text"] = email
            out["selector_text"] = "email"
            out["target"] = {"text": "email", "content_desc": "email"}
            return out

    if kind == "email":
        if field in ("phone", "username", "login_phone"):
            out["field"] = "email"
            field = "email"
        if email and field in ("email", "login_email", "text"):
            out["field"] = "email"
            out["text"] = email
            return out

    if kind == "phone":
        if field in ("email", "login_email", "username"):
            field = "phone"
            out["field"] = "phone"
        phone = lease_phone_digits(acc)
        if field == "phone":
            if phone:
                out["text"] = phone
            elif str(out.get("text") or "").strip():
                cur = re.sub(r"\D", "", str(out.get("text") or ""))
                if len(cur) < 10:
                    out["text"] = ""
            return out

    if field in ("email", "login_email"):
        if email:
            out["text"] = email
        return out

    if field == "phone":
        phone = lease_phone_digits(acc)
        if phone:
            out["text"] = phone
        elif str(out.get("text") or "").strip():
            cur = re.sub(r"\D", "", str(out.get("text") or ""))
            if len(cur) < 10:
                out["text"] = ""
        return out

    return out
