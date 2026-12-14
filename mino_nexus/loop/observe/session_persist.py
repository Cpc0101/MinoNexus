from __future__ import annotations

from mino_nexus.navigation.login.transition import update_auth_state

import re
from typing import Any

from mino_nexus.resources.session.ensure import parse_session_value

from mino_nexus.navigation.login.state import mark_session_dirty  # noqa: E402,F401


_LOGIN_EXPECT_RE = re.compile(r"登录成功|已登录|logged.?in|用户名称|昵称", re.I)


def stamp_session_observation(ctx: Any, row: dict[str, Any] | None, *, form_left: bool | None = None) -> dict[str, Any] | None:
    if not isinstance(row, dict) or not row.get("ok"):
        return
    from mino_nexus.navigation.login.evidence import record
    row, evidence = record(ctx, row, form_left=form_left)
    from mino_nexus.resources.accounts.session_match import normalize_device_session

    session = normalize_device_session(row.get("session") or "")
    if session == "logged_in" and not evidence["login_state_verified"]:
        session = "unknown"
    identity = str(row.get("identity") or "").strip()
    seen = str(row.get("seen") or "").strip()
    fact = {
        "session": session,
        "identity": identity,
        "seen": seen,
        "next": str(row.get("next") or "").strip(),
        "reason": str(row.get("reason") or "").strip(),
        "source": "inspect_session",
        "login_state_verified": evidence["login_state_verified"],
        "account_binding_source": evidence["account_binding_source"],
        "business_context": "unverified",
    }
    update_auth_state(ctx, session_fact=dict(fact))
    update_auth_state(ctx, task_session=dict(fact))
    update_auth_state(ctx, device_session=session)
    update_auth_state(ctx, device_session_source="inspect_session")
    ctx.session_dirty = session not in {"logged_in", "logged_out", "guest"}
    from mino_nexus.casework.resource_transition import emit_inspect_session

    emit_inspect_session(ctx, row)
    return {**row, "session": session}


from mino_nexus.resources.session.view import execution_context_session_line  # noqa: F401

def _strip_stacked_session_block(block: str) -> str:
    raw = str(block or "").strip()
    if " | " not in raw:
        return raw
    parts = [p.strip() for p in raw.split(" | ") if p.strip()]
    if len(parts) < 2:
        return raw
    for part in reversed(parts):
        if "source=run_context" in part:
            continue
        if part.startswith("session="):
            return part
    return parts[-1]


def effective_session_block(ctx: Any, slot_block: str = "") -> str:
    block = _strip_stacked_session_block(str(slot_block or "").strip())
    fact = dict(getattr(ctx, "session_fact", None) or {})
    if bool(getattr(ctx, "session_dirty", False)):
        return "session=unknown source=run_context reason=登录态已失效，须当前观察确认"

    if block and not block.startswith("（"):
        return block

    fact = dict(getattr(ctx, "session_fact", None) or {})
    session = str(fact.get("session") or "").strip().lower()
    if not session:
        return block
    line = (
        f"session={session} identity={fact.get('identity') or ''} "
        f"seen={fact.get('seen') or ''} source=run_context"
    ).strip()
    nxt = str(fact.get("next") or "").strip()
    rsn = str(fact.get("reason") or "").strip()
    if nxt:
        line = f"{line} next={nxt}"
    if rsn:
        line = f"{line} reason={rsn[:120]}"
    scene = dict(getattr(ctx, "case_scene", None) or {})
    req = str(scene.get("required_session") or "any").strip().lower()
    if req == "guest":
        line = f"{line} required=guest"
    elif req == "logged_in":
        line = f"{line} required=logged_in"
    try:
        from mino_nexus.loop.fuse.llm_screenshot_gate import execution_line as _llm_img_line

        line = f"{line} | {_llm_img_line(ctx)}"
    except Exception:
        pass
    return line


def assert_session_context(ctx: Any, *, instruction: str = "", expected: str = "") -> str:
    blob = f"{instruction}\n{expected}"
    from mino_nexus.runtime.session_gate import required_session

    scene = getattr(ctx, "case_scene", None) or {}
    req = required_session(scene=scene if isinstance(scene, dict) else {})
    if req not in ("logged_in", "guest") and not _LOGIN_EXPECT_RE.search(blob):
        return ""
    block = effective_session_block(ctx, "")
    if not block:
        return ""
    extra = ""
    session = parse_session_value(block)
    picked = getattr(ctx, "picked_account", None) or {}
    if isinstance(picked, dict):
        phone = str(picked.get("phone") or "").strip()
        if phone:
            tail = phone[-4:] if len(phone) >= 4 else phone
            if (getattr(ctx, "session_fact", None) or {}).get("account_binding_source") == "submitted_account":
                extra += " 应用配置采用本次实际提交账号绑定；UI 身份不可观察，不能要求不存在的身份展示页，也不能声称页面身份已核验。"
            else:
                extra += f" 本任务租号尾号 {tail}，判「登录成功」时须与屏上账号一致。"
    if session == "logged_out" and re.search(r"已登录|登录成功|logged.?in", blob, re.I):
        extra += (
            " 当前 session=logged_out 表示未登录（含登录页/登录弹层），"
            "屏上有手机号或登录按钮仍属未登录，不得判为已登录。"
        )
    if req == "guest" and session == "logged_in":
        extra += " 前置要求未登录(guest)，当前 session 已为 logged_in，点赞/半屏登录类步骤需先 guest 再操作。"
    return (
        f"【运行上下文·登录态】{block}。"
        "校验登录相关预期时必须结合此结论与当前截图，不要只看局部控件。"
        f"{extra}"
    )
