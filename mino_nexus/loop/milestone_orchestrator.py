from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from mino_nexus.ai.schemas import AgentAction, AgentDecision
from mino_nexus.loop.llm_step_context import step_scope_key
from mino_nexus.loop.milestones import (
    _TERMINAL,
    evaluate_milestones,
    milestones_empty,
    read_state,
    write_state,
    _sync_scope,
)
from mino_nexus.loop.vision_flags import execution_phase_active, planning_phase_active


def _milestones_list(state: dict[str, Any]) -> list[dict[str, Any]]:
    return [m for m in (state.get("milestones") or []) if isinstance(m, dict)]


def count_open_milestones(state: dict[str, Any]) -> int:
    n = 0
    for row in _milestones_list(state):
        st = str(row.get("status") or "pending").strip().lower()
        if st in ("pending", "in_progress"):
            n += 1
    return n


def in_progress_milestone(state: dict[str, Any]) -> Optional[dict[str, Any]]:
    for row in _milestones_list(state):
        if str(row.get("status") or "").strip().lower() == "in_progress":
            return row
    return None


def in_progress_milestone_id(cursor: Any) -> str:
    row = in_progress_milestone(read_state(cursor))
    return str(row.get("id") or "").strip() if row else ""


def _mark_model_recovery(cursor: Any, ctx: Any) -> None:
    if ctx is None:
        return
    focus = in_progress_milestone(read_state(cursor)) or {}
    hook = str(focus.get("hook_cap") or focus.get("device_cap") or "").strip()
    stuck = int(getattr(cursor, "plan_only_streak", 0) or 0) >= 1
    gate = getattr(cursor, "progress_gate", None)
    steered = bool(gate is not None and int(getattr(gate, "fuse_block_streak", 0) or 0) >= 1)
    ctx.allow_model_recovery = hook == "fsm_navigate" or stuck or steered


def ensure_single_in_progress(cursor: Any, *, writer: Any = None) -> bool:
    state = _sync_scope(cursor, read_state(cursor))
    ms = _milestones_list(state)
    if not ms:
        return False
    from mino_nexus.catalog.skill_channel import apply_channel_skip, milestone_caps_registered
    from mino_nexus.loop.case_menu import case_menu_ids

    ctx = getattr(cursor, "run_context", None)
    _mark_model_recovery(cursor, ctx)
    platform = str(getattr(ctx, "platform", "") or "")
    _, phase = step_scope_key(cursor)
    menu_ids = case_menu_ids(ctx, phase) if ctx is not None else set()
    for row in ms:
        if not isinstance(row, dict):
            continue
        if row.get("intent_id") and str(row.get("hook_cap") or "") == "run_flow_block":
            continue
        if platform and apply_channel_skip(row, platform):
            continue
        st = str(row.get("status") or "pending").strip().lower()
        if st in ("pass", "failed", "skipped", "blocked"):
            continue
        if _required_failed_before(ms, row):
            continue
        if row.get("intent_handoff"):
            continue
        if row.get('requirement') != 'conditional' and ctx is not None and not milestone_caps_registered(
            row, menu_ids, allow_program=True, platform=platform, phase=phase,
        ):
            from mino_nexus.loop.intent_handoff import mark_gap

            mark_gap(row, reason="capability_unregistered")
    for row in ms:
        if not isinstance(row, dict):
            continue
        if str(row.get("status") or "") == "failed" and str(row.get("failure_reason") or "") == "channel_absent":
            from mino_nexus.loop.intent_handoff import mark_gap

            mark_gap(row, reason="channel_absent")
    state["milestones"] = ms
    write_state(cursor, state)
    if required_milestone_blocker(state) is not None:
        return False
    focus_id = ""
    pending_idx = -1
    for i, row in enumerate(ms):
        st = str(row.get("status") or "pending").strip().lower()
        if st == "in_progress":
            if focus_id:
                row["status"] = "pending"
            else:
                focus_id = str(row.get("id") or "")
        elif (
            st == "pending"
            and not row.get("verify_with_milestone")
            and pending_idx < 0
            and not _required_failed_before(ms, row)
        ):
            pending_idx = i
    if not focus_id and pending_idx >= 0:
        ms[pending_idx]["status"] = "in_progress"
        focus_id = str(ms[pending_idx].get("id") or "")
    if focus_id:
        focus = next(row for row in ms if str(row.get("id") or "") == focus_id)
        if (
            str(focus.get("hook_cap") or "") == "lease_account"
            and str(focus.get("device_cap") or "") == "input_text"
            and not focus.get("lease_ready")
            and not focus.get("params")
        ):
            from mino_nexus.loop.login_account_lease import picked_account_ready_for_login
            from mino_nexus.resources.accounts.lease import current_lease_is_active

            if picked_account_ready_for_login(ctx) and current_lease_is_active(ctx):
                focus["lease_ready"] = True
                focus["evidence"] = "existing_account_lease"
                if writer:
                    writer.append("account/reused", {
                        "milestone_id": focus_id,
                        "account_id": str((getattr(ctx, "resource_lease", None) or {}).get("account_id") or ""),
                        "reason": "active_case_lease",
                    })
        state["milestones"] = ms
        state["status"] = "in_progress"
        write_state(cursor, state)
        if writer:
            turn = int(getattr(writer, "_turn", 0) or 0)
            key = f"{turn}:{focus_id}:{step_scope_key(cursor)}"
            seen = getattr(cursor, "milestone_focus_emitted", None)
            if not isinstance(seen, set):
                seen = set()
            if key not in seen:
                seen.add(key)
                if len(seen) > 200:
                    seen = {k for k in seen if k.startswith(f"{turn}:")}
                cursor.milestone_focus_emitted = seen
                writer.append("milestone/focus", {"milestone_id": focus_id, **dict(zip(("case_step", "phase"), step_scope_key(cursor)))})
        return True
    return False


def _required_failed_before(ms: list[dict[str, Any]], row: dict[str, Any]) -> bool:
    for prev in ms:
        if prev is row:
            return False
        if prev.get("optional"):
            continue
        if str(prev.get("status") or "").strip().lower() in ("failed", "blocked"):
            return True
    return False


def required_milestone_blocker(state: dict[str, Any]) -> dict[str, Any] | None:
    for row in _milestones_list(state):
        if not row.get("optional") and row.get("status") == "blocked":
            return row
    return None


def required_milestone_failure(state: dict[str, Any]) -> dict[str, Any] | None:
    for row in _milestones_list(state):
        if row.get("optional"):
            continue
        if str(row.get("status") or "").strip().lower() == "failed":
            return row
    return None


def program_hook_to_dispatch(focus: dict[str, Any] | None) -> str:
    if not isinstance(focus, dict):
        return ""
    from mino_nexus.catalog.skill_channel import canonical_cap, is_program_caller

    hook = canonical_cap(str(focus.get("hook_cap") or ""))
    if not hook:
        return ""
    device = canonical_cap(str(focus.get("device_cap") or ""))
    ready = bool(focus.get("lease_ready") or focus.get("otp_ready"))
    if device and device != hook and ready:
        return ""
    from mino_nexus.loop.router_proxy import is_local_cap

    if is_program_caller(hook) or (str(focus.get("kind") or "") == "hook" and is_local_cap(hook)):
        return hook
    return ""


def advance_in_progress_focus(cursor: Any, *, writer: Any = None) -> bool:
    return ensure_single_in_progress(cursor, writer=writer)


def needs_vision_plan_gate(state: dict[str, Any]) -> bool:
    if milestones_empty(state):
        return True
    open_n = count_open_milestones(state)
    if open_n == 1:
        return True
    if open_n == 0:
        phase = str(state.get("phase") or "").strip().lower()
        if phase in ("prep", "do") and state.get("exit_allowed") is not True:
            return True
    return False


_SKIP_PLAN_CAPS = frozenset({"tap_element", "input_text", "swipe", "scroll", "press_key"})
_KEEP_PLAN_CAPS = frozenset(
    {
        "relogin",
        "confirm_login_state",
        "wait_screen_ready",
        "wait_ms",
        "lease_account",
        "get_otp",
    }
)
_LOGIN_FOCUS_IDS = frozenset(
    {
        "login_entry",
        "account_field",
        "account_fill",
        "send_code",
        "otp_fetch",
        "otp_field",
        "otp_fill",
        "legal_consent",
        "submit_login",
        "login_state",
    }
)


def _milestone_cap(row: dict[str, Any]) -> str:
    return str(row.get("device_cap") or row.get("hook_cap") or row.get("cap") or "").strip()


def _blocking_overlay(ctx: Any) -> str:
    if ctx is None:
        return ""
    overlay = str(getattr(ctx, "system_overlay", "") or "").strip().lower()
    if overlay in ("yes", "true", "1"):
        return "system_overlay"
    nodes = [n for n in (getattr(ctx, "nav_hierarchy_nodes", None) or []) if isinstance(n, dict)]
    from mino_nexus.loop.recovery_permission import permission_choice_dialog_present

    if permission_choice_dialog_present(nodes):
        return "permission_dialog"
    return ""


def _sparse_blocking_sheet(ctx: Any) -> bool:
    if ctx is None:
        return False
    from mino_nexus.navigation.geometry.ui_consent import _bounds, _center, _label_text, _screen_wh

    nodes = [n for n in (getattr(ctx, "nav_hierarchy_nodes", None) or []) if isinstance(n, dict)]
    labeled = []
    long_text = False
    for node in nodes:
        text = _label_text(node)
        if len(text) >= 12:
            long_text = True
        if node.get("clickable") and text:
            labeled.append(node)
    if not long_text or len(labeled) > 6:
        return False
    sw, sh = _screen_wh(nodes)
    if sw <= 0 or sh <= 0:
        return False
    for node in labeled:
        text = _label_text(node)
        if len(text) > 8:
            continue
        b = _bounds(node)
        width = b[2] - b[0]
        cy = _center(b)[1]
        if width >= sw * 0.45 and cy > sh * 0.45:
            return True
    return False


def _login_form_mismatches_focus(ctx: Any, row: dict[str, Any]) -> bool:
    mid = str(row.get("id") or "")
    if mid in _LOGIN_FOCUS_IDS or str(row.get("source_block") or "").strip():
        return False
    nodes = [n for n in (getattr(ctx, "nav_hierarchy_nodes", None) or []) if isinstance(n, dict)]
    if not nodes:
        return False
    from mino_nexus.contract.execution.ui import ui_channel_from_ctx, ui_channel_label
    from mino_nexus.navigation.geometry.ui_sms_request import credential_field_for_login
    from mino_nexus.resources.account_credential_text import login_kind_from_ctx

    hit = credential_field_for_login(
        nodes,
        login_kind=login_kind_from_ctx(ctx),
        channel=ui_channel_label(ui_channel_from_ctx(ctx)),
    )
    return hit is not None


def seeded_single_focus_skips_plan(state: dict[str, Any], ctx: Any) -> bool:
    if count_open_milestones(state) != 1:
        return False
    row = in_progress_milestone(state)
    if not isinstance(row, dict):
        return False
    if str(row.get("status") or "") == "failed" or row.get("program_fail"):
        return False
    if _blocking_overlay(ctx) or _unlisted_agree_control(state, ctx):
        return False
    from mino_nexus.resources.step_requirements import condition_complete
    if any(r.get('requirement') == 'conditional' and not condition_complete(r) for r in _milestones_list(state)):
        return False
    if state.get("screen_obstacle"):
        return False
    if _milestone_cap(row) in _VISUAL_STEP_CAPS:
        from mino_nexus.action_space.scheme import execution_scheme

        if execution_scheme(ctx) == "visual" or not getattr(ctx, "nav_hierarchy_nodes", None):
            return False
    mid = str(row.get("id") or "")
    source = str(row.get("source") or "")
    programish = source in ("prep_program", "do_program", "check_program", "program_seed") or bool(
        str(row.get("source_block") or "").strip()
    )
    if mid in _LOGIN_FOCUS_IDS and mid != "login_state":
        if _login_form_mismatches_focus(ctx, row):
            return False
        return True
    if not programish:
        cap = _milestone_cap(row)
        if cap in _KEEP_PLAN_CAPS:
            return False
        kind = str(row.get("kind") or "").strip().lower()
        if cap not in _SKIP_PLAN_CAPS and not kind.startswith("visual"):
            return False
    if _login_form_mismatches_focus(ctx, row):
        return False
    if _sparse_blocking_sheet(ctx) and not programish:
        kind = str(row.get("kind") or "").strip().lower()
        cap = _milestone_cap(row)
        if not kind.startswith("visual") and cap not in _SKIP_PLAN_CAPS:
            return False
    return True


def _unlisted_agree_control(state: dict[str, Any], ctx: Any) -> bool:
    if ctx is None:
        return False
    from mino_nexus.navigation.geometry.ui_consent import _label_text

    nodes = [n for n in (getattr(ctx, "nav_hierarchy_nodes", None) or []) if isinstance(n, dict)]
    found = False
    for node in nodes:
        if not node.get("clickable"):
            continue
        text = _label_text(node)
        if text in ("同意", "Agree", "Accept", "我同意") or text.startswith("同意并"):
            found = True
            break
    if not found:
        return False
    for row in _milestones_list(state):
        if str(row.get("status") or "").strip().lower() in _TERMINAL:
            continue
        blob = f"{row.get('id') or ''} {row.get('title') or ''}"
        if "agree" in blob.lower() or "同意" in blob:
            return False
    return True


def _login_finished_but_form_open(state: dict[str, Any], ctx: Any) -> bool:
    ids = {str(row.get("id") or "") for row in _milestones_list(state)}
    if "submit_login" not in ids and "account_fill" not in ids:
        return False
    nodes = [n for n in (getattr(ctx, "nav_hierarchy_nodes", None) or []) if isinstance(n, dict)]
    if not nodes:
        return False
    from mino_nexus.contract.execution.ui import ui_channel_from_ctx, ui_channel_label
    from mino_nexus.navigation.geometry.ui_sms_request import credential_field_for_login
    from mino_nexus.resources.account_credential_text import login_kind_from_ctx

    return (
        credential_field_for_login(
            nodes,
            login_kind=login_kind_from_ctx(ctx),
            channel=ui_channel_label(ui_channel_from_ctx(ctx)),
        )
        is not None
    )


def _current_business_review(state: dict[str, Any], ctx: Any) -> bool:
    if state.get("phase") != "do" or ctx is None:
        return False
    observation = dict(getattr(ctx, "observation_contract", None) or {})
    if (not observation.get("snapshot_id") or observation.get("truncated") is not False
            or observation.get("missing") != []):
        return False
    current = str(getattr(ctx, "decision_screenshot_hash", "") or "")
    if not current:
        return False
    for node in getattr(ctx, "nav_hierarchy_nodes", None) or []:
        if not isinstance(node, dict):
            continue
        role = str(node.get("role") or "").lower()
        cls = str(node.get("class") or "").lower()
        if role in {"dialog", "alertdialog"} or "dialog" in cls or node.get("modal") is True:
            return False
    return any(row.get("source") == "do_program" and row.get("status") == "pass"
               and row.get("evidence") == "visual_same_turn" and row.get("review_observation_ref") == current
               for row in _milestones_list(state))


def program_exit_allowed(state: dict[str, Any], ctx: Any) -> bool:
    phase = str(state.get("phase") or "").strip().lower()
    from mino_nexus.resources.step_requirements import condition_complete
    if any(r.get('requirement') == 'conditional' and not condition_complete(r) for r in _milestones_list(state)):
        return False
    if state.get("screen_obstacle"):
        return False
    if phase == "prep":
        return False
    if _blocking_overlay(ctx) or _unlisted_agree_control(state, ctx):
        return False
    if _sparse_blocking_sheet(ctx) and not _current_business_review(state, ctx):
        return False
    if _login_finished_but_form_open(state, ctx):
        return False
    login_rows = [r for r in _milestones_list(state) if r.get("id") == "login_state"]
    if login_rows and any(r.get("status") != "pass" for r in login_rows if not r.get("optional")):
        return False
    verified_login = all(any(r.get("id") == mid and r.get("status") == "pass"
                             for r in _milestones_list(state))
                         for mid in ("submit_login", "login_state"))
    last: Optional[dict[str, Any]] = None
    for row in _milestones_list(state):
        if row.get("optional"):
            continue
        from mino_nexus.resources.step_requirements import condition_complete
        if row.get('requirement') == 'conditional' and condition_complete(row):
            last = row
            continue
        observed_entry = (verified_login and row.get("id") == "login_entry"
                          and row.get("status") == "skipped"
                          and row.get("skip_reason") == "login_form_visible")
        if str(row.get("status") or "").strip().lower() != "pass" and not observed_entry:
            return False
        last = row
    if last is None:
        return False
    if _milestone_cap(last) in ("wait_screen_ready", "wait_ms"):
        return False
    return True


def _may_eval_auto_phase_transition(cursor: Any, state: dict[str, Any]) -> bool:
    from mino_nexus.loop.milestones import milestones_for_phase_eval

    _, ph = step_scope_key(cursor)
    scoped = milestones_for_phase_eval(state, cursor)
    if ph == "do":
        if not scoped:
            return False
        if int(getattr(cursor, "step_ops", 0) or 0) <= 0:
            if not any(str(m.get("source") or "") in ("do_program", "program_seed:do_keys") for m in scoped):
                return False
            if any(
                str(m.get("status") or "pending").strip().lower() in ("pending", "in_progress")
                for m in scoped
                if not m.get("optional")
            ):
                return False
    return True


def needs_stuck_replan(cursor: Any, ctx: Any, state: dict[str, Any]) -> bool:
    if milestones_empty(state) or count_open_milestones(state) > 0:
        return False
    phase = str(state.get("phase") or "").strip().lower()
    failed = any(
        isinstance(row, dict) and str(row.get("status") or "").strip().lower() == "failed"
        for row in (state.get("milestones") or [])
    )
    if phase in ("prep", "do") and not failed and state.get("exit_allowed") is not True:
        return False
    mv = evaluate_milestones(cursor, ctx)
    if mv.phase_complete:
        return False
    return str(mv.status or "").strip().lower() in ("failed", "in_progress")


def may_run_vision_exec(cursor: Any) -> bool:
    if not execution_phase_active():
        return True
    state = read_state(cursor)
    if milestones_empty(state):
        return False
    if count_open_milestones(state) == 0:
        return False
    return in_progress_milestone(state) is not None


_VISUAL_STEP_CAPS = ("tap_element", "input_text", "swipe_direction", "press_key")


_PHASE_DEVICE_SKILLS = frozenset({
    "tap_element",
    "input_text",
    "swipe_direction",
    "swipe_element_to_element",
    "long_press_element",
    "multi_tap",
    "press_key",
    "wait_ms",
    "wait_screen_ready",
    "set_clipboard",
    "dismiss_ime",
})


def focus_exec_menu_ids(cursor: Any, ctx: Any = None) -> Optional[set[str]]:
    row = in_progress_milestone(read_state(cursor))
    if not row:
        return None
    from mino_nexus.loop.visual_review import input_focus_menu_ids, same_turn_review_targets
    from mino_nexus.action_space.scheme import execution_scheme as action_scheme

    transition = same_turn_review_targets(cursor) if action_scheme(ctx) == "visual" else None
    if transition:
        from mino_nexus.loop.case_menu import case_menu_ids

        caps = {"wait_ms", "wait_screen_ready"} & case_menu_ids(ctx, step_scope_key(cursor)[1])
        for branch in ("if_pass", "if_fail"):
            target = transition.get(branch)
            if target:
                caps.update(target["capabilities"])
        return caps

    input_menu = input_focus_menu_ids(cursor, ctx)
    if input_menu is not None:
        return input_menu
    return milestone_exec_menu_ids(cursor, row, ctx)


def milestone_exec_menu_ids(cursor: Any, row: dict[str, Any], ctx: Any = None) -> set[str]:
    from mino_nexus.catalog.skill_channel import canonical_cap, is_program_caller
    from mino_nexus.loop.case_menu import case_menu_ids

    menu = case_menu_ids(ctx, step_scope_key(cursor)[1]) if ctx is not None else set()
    waits = {"wait_ms", "wait_screen_ready"} & menu
    device = canonical_cap(str(row.get("device_cap") or ""))
    hook = canonical_cap(str(row.get("hook_cap") or ""))
    if device and hook and device != hook:
        if not (row.get("lease_ready") or row.get("otp_ready")):
            return {hook}
        return ({device} & menu) | waits
    listed = row.get("exec_caps")
    if isinstance(listed, list):
        caps = {canonical_cap(str(x)) for x in listed if str(x).strip()}
        if caps:
            program = {cap for cap in caps if is_program_caller(cap)}
            return program | (caps & menu) | (waits if caps - program else set())
    cap = hook or device or canonical_cap(str(row.get("cap") or ""))
    if cap == "input_text":
        return ({cap} & menu) | waits
    if cap in _VISUAL_STEP_CAPS or (not cap and str(row.get("kind") or "").startswith("visual")):
        return _phase_device_menu(cursor, ctx)
    if cap:
        return {cap}
    return set()


def _phase_device_menu(cursor: Any, ctx: Any) -> set[str]:
    from mino_nexus.loop.case_menu import case_menu_ids
    from mino_nexus.catalog.skill_channel import is_program_caller

    phase = step_scope_key(cursor)[1] if cursor is not None else "do"
    menu = case_menu_ids(ctx, phase) if ctx is not None else set()
    device = {cap for cap in menu if cap in _PHASE_DEVICE_SKILLS and not is_program_caller(cap)}
    return device


def success_criteria_for_exec_llm(cursor: Any) -> dict[str, Any]:
    state = dict(read_state(cursor))
    fid = in_progress_milestone_id(cursor)
    from mino_nexus.loop.visual_review import prior_action_payload, same_turn_review_targets

    prior = prior_action_payload(cursor)
    if prior:
        state["prior_action"] = prior
        state["review_transition"] = same_turn_review_targets(cursor)
    if fid:
        state["active_focus_milestone_id"] = fid
        for row in state.get("milestones") or []:
            if isinstance(row, dict) and str(row.get("id") or "") == fid:
                if row.get("match") or row.get("exclude"):
                    state["active_surface"] = {
                        "milestone_id": fid,
                        "match": list(row.get("match") or []),
                        "exclude": list(row.get("exclude") or []),
                        "match_when": list(row.get("match_when") or []),
                    }
                break
    return state


def complete_in_progress_on_tool(
    cursor: Any,
    *,
    capability_id: str,
    ok: bool,
    summary: str = "",
    writer: Any = None,
) -> bool:
    state = _sync_scope(cursor, read_state(cursor))
    ms = _milestones_list(state)
    focus = in_progress_milestone(state)
    if not focus:
        return False
    cap = str(capability_id or "").strip()
    declared = str(focus.get("hook_cap") or focus.get("device_cap") or "")
    if cap in ("wait_ms", "wait_screen_ready") and declared not in ("wait_ms", "wait_screen_ready"):
        return False
    if ok:
        focus["status"] = "pass"
        focus["evidence"] = (summary or cap)[:400]
        focus.pop("fail_streak", None)
    else:
        focus["status"] = "failed"
        focus["evidence"] = (summary or cap)[:400]
    state["milestones"] = ms
    write_state(cursor, state)
    if ok:
        from mino_nexus.loop.fuse.interrupt_stack import maybe_pop_interrupt

        maybe_pop_interrupt(cursor, writer=writer)
    advance_in_progress_focus(cursor, writer=writer)
    return True


def apply_step_requirements_complete(
    cursor: Any,
    ctx: Any,
    plan: Any,
    *,
    writer: Any = None,
    in_prep: bool = False,
    in_check: bool = False,
) -> Optional[str]:
    from mino_nexus.loop.step_phase_fsm import apply_phase_transition, milestone_phase_active

    if not milestone_phase_active():
        return None
    complete = bool(getattr(plan, "exit_allowed", False)) or bool(
        getattr(plan, "step_requirements_complete", False)
    )
    if not complete and read_state(cursor).get("exit_allowed") is not True:
        return None
    state = read_state(cursor)
    if count_open_milestones(state) > 0:
        return None
    mv = evaluate_milestones(cursor, ctx)
    if not mv.phase_complete:
        return None
    return apply_phase_transition(
        cursor, ctx, mv, writer=writer, in_prep=in_prep, in_check=in_check
    )


@dataclass
class OrchestratedTurn:
    decision: Optional[AgentDecision] = None
    plan_only: bool = False
    phase_transition: Optional[str] = None
    blocked_error: dict[str, Any] = field(default_factory=dict)


def run_vision_orchestrated_turn(
    *,
    cursor: Any,
    ctx: Any,
    writer: Any,
    shot: Any,
    steps: list[dict[str, Any]],
    inspect_slots: dict[str, str],
    provider_id: str,
    phase_tool_kinds: list[str] | None,
    send_image: bool,
    in_prep: bool = False,
    in_check: bool = False,
    review_program_fail: str = "",
) -> OrchestratedTurn:
    from mino_nexus.loop.vision_plan import run_vision_plan_turn_if_enabled
    from mino_nexus.loop.vision_exec import (
        blocked_visual_decision, run_vision_exec_turn, visual_execution_block_reason,
    )

    if not (planning_phase_active() or execution_phase_active()):
        return OrchestratedTurn()

    if ctx is not None:
        setattr(cursor, "run_context", ctx)
        _mark_model_recovery(cursor, ctx)
    run_case = getattr(ctx, "case", None) if ctx is not None else None
    from mino_nexus.loop.program_plan_seed import ensure_program_milestone_seeds

    ensure_program_milestone_seeds(
        cursor,
        ctx,
        run_case if isinstance(run_case, dict) else None,
        writer=writer,
        app_id=str(getattr(ctx, "app_id", "") or ""),
        include_prep=False,
    )
    from mino_nexus.loop.fuse.interrupt_stack import maybe_pop_interrupt

    maybe_pop_interrupt(cursor, writer=writer)
    ensure_single_in_progress(cursor, writer=writer)
    focus = in_progress_milestone(read_state(cursor))
    if isinstance(focus, dict) and focus.get("intent_handoff"):
        from mino_nexus.loop.intent_handoff import decision_for_gap

        decision = decision_for_gap(focus, ctx=ctx, phase=str(getattr(cursor, "phase", "") or ""))
        state = read_state(cursor)
        for row in state.get("milestones") or []:
            if isinstance(row, dict) and str(row.get("id") or "") == str(focus.get("id") or ""):
                row.update(focus)
                break
        write_state(cursor, state)
        if writer:
            writer.append("intent/handoff", {
                "intent_id": str(focus.get("intent_id") or ""),
                "reason": str(focus.get("handoff_reason") or ""),
                "question": str(focus.get("handoff_question") or "")[:240],
                **dict(zip(("case_step", "phase"), step_scope_key(cursor))),
            })
        return OrchestratedTurn(decision=decision)
    blocked = required_milestone_failure(read_state(cursor))
    if blocked is not None:
        pf = blocked.get("program_fail") if isinstance(blocked.get("program_fail"), dict) else {}
        reason = str(pf.get("reason") or blocked.get("evidence") or blocked.get("id") or "未通过")
        mid = str(blocked.get("id") or "")
        if writer:
            writer.append(
                "orchestrator/blocked",
                {
                    "milestone_id": mid,
                    "reason": reason[:300],
                    **dict(zip(("case_step", "phase"), step_scope_key(cursor))),
                },
            )
        return OrchestratedTurn(
            decision=AgentDecision(
                status="give_up",
                thought=f"{mid} 未通过，不能继续后续步骤：{reason}"[:500],
            ),
            plan_only=True,
        )
    from mino_nexus.loop.flow_block_executor import skip_login_entry_if_form_visible
    from mino_nexus.loop.vision_plan import retire_repeat_wait_focus

    skip_login_entry_if_form_visible(cursor, ctx, writer=writer)
    retire_repeat_wait_focus(cursor, writer=writer)
    from mino_nexus.action_space.locator_chain import locator_chain_enabled
    from mino_nexus.loop.locator_dispatch import try_locator_chain_decision

    if locator_chain_enabled(ctx):
        chained = try_locator_chain_decision(cursor, ctx, writer=writer)
        if chained is not None:
            return OrchestratedTurn(decision=chained)
    state = read_state(cursor)

    if not milestones_empty(state) and count_open_milestones(state) == 0 and _may_eval_auto_phase_transition(
        cursor, state
    ):
        granted_exit = False
        if state.get("exit_allowed") is not True and program_exit_allowed(state, ctx):
            granted_exit = True
            state["exit_allowed"] = True
            state = _sync_scope(cursor, state)
            write_state(cursor, state)
            if writer:
                writer.append(
                    "orchestrator/plan_gate",
                    {
                        "reason": "program_exit",
                        "open": 0,
                        **dict(zip(("case_step", "phase"), step_scope_key(cursor))),
                    },
                )
            state = read_state(cursor)
        mv = evaluate_milestones(cursor, ctx)
        transitioned = False
        if mv.phase_complete:
            from mino_nexus.loop.step_phase_fsm import apply_phase_transition, milestone_phase_active

            if milestone_phase_active():
                tr = apply_phase_transition(
                    cursor, ctx, mv, writer=writer, in_prep=in_prep, in_check=in_check
                )
                if tr:
                    transitioned = True
                    return OrchestratedTurn(phase_transition=tr, plan_only=True)
        if granted_exit and not transitioned:
            state = read_state(cursor)
            state["exit_allowed"] = False
            write_state(cursor, state)

    plan_obj = None

    state = read_state(cursor)
    stuck = needs_stuck_replan(cursor, ctx, state)
    if stuck:
        mv = evaluate_milestones(cursor, ctx)
        summary = str(mv.summary or review_program_fail or "里程碑失败，停止空转")[:500]
        if writer:
            writer.append(
                "orchestrator/plan_gate",
                {
                    "reason": "stuck_stop",
                    "open": count_open_milestones(state),
                    **dict(zip(("case_step", "phase"), step_scope_key(cursor))),
                },
            )
        return OrchestratedTurn(
            decision=AgentDecision(status="give_up", thought=summary),
            plan_only=True,
        )
    plan_gate = planning_phase_active() and needs_vision_plan_gate(state)
    observation_block = visual_execution_block_reason(shot, inspect_slots, send_image=send_image)
    if observation_block:
        plan_gate = False
    if plan_gate:
        open_n = count_open_milestones(read_state(cursor))
        if open_n == 1 and seeded_single_focus_skips_plan(read_state(cursor), ctx):
            if writer:
                focus = in_progress_milestone(read_state(cursor)) or {}
                writer.append(
                    "orchestrator/plan_gate",
                    {
                        "reason": "skip_seeded_focus",
                        "open": 1,
                        "milestone_id": str(focus.get("id") or ""),
                        **dict(zip(("case_step", "phase"), step_scope_key(cursor))),
                    },
                )
            plan_gate = False
    if plan_gate:
        from mino_nexus.action_space.scheme import execution_scheme as action_scheme
        from mino_nexus.loop.visual_review import has_visual_prior

        if (
            action_scheme(ctx) == "visual"
            and has_visual_prior(cursor)
            and in_progress_milestone(read_state(cursor)) is not None
        ):
            plan_gate = False
            if writer:
                writer.append(
                    "orchestrator/plan_gate",
                    {
                        "reason": "skip_visual_prior",
                        "open": count_open_milestones(read_state(cursor)),
                        **dict(zip(("case_step", "phase"), step_scope_key(cursor))),
                    },
                )
    if plan_gate:
        open_n = count_open_milestones(read_state(cursor))
        if writer:
            writer.append(
                "orchestrator/plan_gate",
                {
                    "reason": (
                        "empty"
                        if milestones_empty(read_state(cursor))
                        else (
                            "exit_latch"
                            if open_n == 0
                            else "open_eq_1"
                        )
                    ),
                    "open": open_n,
                    **dict(zip(("case_step", "phase"), step_scope_key(cursor))),
                },
            )
        plan_obj = run_vision_plan_turn_if_enabled(
            cursor=cursor,
            ctx=ctx,
            writer=writer,
            shot=shot,
            steps=steps,
            inspect_slots=inspect_slots,
            provider_id=provider_id,
            review_program_fail="",
            send_image=send_image,
        )
        if plan_obj is not None and plan_obj.blocked_error:
            return OrchestratedTurn(blocked_error=plan_obj.blocked_error)
        ensure_single_in_progress(cursor, writer=writer)
        from mino_nexus.loop.vision_plan import retire_repeat_wait_focus

        retire_repeat_wait_focus(cursor, writer=writer)
        if getattr(cursor, "milestone_hold_exec", False):
            setattr(cursor, "milestone_hold_exec", False)
            thought = str(getattr(plan_obj, "thought", "") or "已把步骤插到当前焦点之前，本回合改执行新的第一条")
            return OrchestratedTurn(
                decision=AgentDecision(status="continue", thought=thought[:500]),
                plan_only=True,
            )
        if plan_obj is not None:
            tr = apply_step_requirements_complete(
                cursor, ctx, plan_obj, writer=writer, in_prep=in_prep, in_check=in_check
            )
            if tr:
                return OrchestratedTurn(phase_transition=tr, plan_only=True)

    if not may_run_vision_exec(cursor):
        if observation_block:
            return OrchestratedTurn(decision=blocked_visual_decision(observation_block, writer), plan_only=True)
        if writer:
            writer.append(
                "orchestrator/exec_skip",
                {
                    "reason": "no_in_progress",
                    "open": count_open_milestones(read_state(cursor)),
                    **dict(zip(("case_step", "phase"), step_scope_key(cursor))),
                },
            )
        thought = str(getattr(plan_obj, "thought", "") or "") if plan_obj else "等待规划补齐里程碑"
        return OrchestratedTurn(
            decision=AgentDecision(status="continue", thought=thought[:500]),
            plan_only=True,
        )

    if not execution_phase_active():
        return OrchestratedTurn()

    focus = in_progress_milestone(read_state(cursor))
    focus_cap = str((focus or {}).get("hook_cap") or "").strip()
    focus_obs = str((focus or {}).get("observe") or "exec").strip().lower()
    focus_params = (
        dict((focus or {}).get("params") or {})
        if isinstance((focus or {}).get("params"), dict)
        else {}
    )
    hook_now = program_hook_to_dispatch(focus)
    from mino_nexus.action_space.locator_chain import needs_locator

    if hook_now and needs_locator(hook_now):
        hook_now = ""
    if hook_now:
        from mino_nexus.catalog.skill_channel import capability_enabled

        if not capability_enabled(hook_now):
            return OrchestratedTurn(
                decision=AgentDecision(
                    status="give_up",
                    thought=f"{hook_now} 未启用，无法继续 {str((focus or {}).get('id') or '')}".strip(),
                    parse_warnings=["capability_disabled"],
                ),
                plan_only=True,
            )
        if writer:
            writer.append(
                "orchestrator/program_hook",
                {
                    "milestone_id": str((focus or {}).get("id") or ""),
                    "capability_id": hook_now,
                    **dict(zip(("case_step", "phase"), step_scope_key(cursor))),
                },
            )
        title = str((focus or {}).get("title") or hook_now)
        return OrchestratedTurn(
            decision=AgentDecision(
                status="continue",
                thought=title[:240],
                action=AgentAction(capability_id=hook_now, params=focus_params),
            )
        )
    if focus_obs == "program" and focus_cap and not needs_locator(focus_cap):
        title = str((focus or {}).get("title") or focus_cap)
        return OrchestratedTurn(
            decision=AgentDecision(
                status="continue",
                thought=title[:240],
                action=AgentAction(capability_id=focus_cap, params=focus_params),
            )
        )
    if in_prep and focus_cap:
        from mino_nexus.loop.router_proxy import is_local_cap

        if is_local_cap(focus_cap):
            device = str((focus or {}).get("device_cap") or "").strip()
            ready = bool((focus or {}).get("lease_ready") or (focus or {}).get("otp_ready"))
            if not (device and device != focus_cap and ready):
                title = str((focus or {}).get("title") or focus_cap)
                return OrchestratedTurn(
                    decision=AgentDecision(
                        status="continue",
                        thought=title[:240],
                        action=AgentAction(capability_id=focus_cap, params={}),
                    )
                )

    if observation_block:
        return OrchestratedTurn(decision=blocked_visual_decision(observation_block, writer), plan_only=True)

    from mino_nexus.action_space.locator_chain import locator_chain_enabled
    from mino_nexus.loop.binding_cache import try_replay_decision

    if not locator_chain_enabled(ctx):
        replayed = try_replay_decision(cursor, ctx, writer=writer, focus=focus)
        if replayed is not None:
            return OrchestratedTurn(decision=replayed)

    exec_mode = "replay"
    try:
        from mino_nexus.loop.fuse.interrupt_stack import stack_depth

        if stack_depth(cursor) > 0:
            exec_mode = "interrupt"
        elif focus_obs == "visual_each_run":
            exec_mode = "heal_skip"
    except Exception:  # noqa: BLE001
        if focus_obs == "visual_each_run":
            exec_mode = "heal_skip"

    decision = run_vision_exec_turn(
        cursor=cursor,
        ctx=ctx,
        writer=writer,
        shot=shot,
        steps=steps,
        inspect_slots=inspect_slots,
        provider_id=provider_id,
        phase_tool_kinds=phase_tool_kinds,
        session_block="",
        send_image=send_image,
        exec_mode=exec_mode,
    )
    warnings = list(getattr(decision, "parse_warnings", None) or [])
    if "focused cap missing from menu" in warnings:
        focus = in_progress_milestone(read_state(cursor))
        cap = str((focus or {}).get("hook_cap") or (focus or {}).get("device_cap") or "").strip()
        from mino_nexus.catalog.skill_channel import capability_dispatch_ok, phase_allows

        reason_code = (
            "capability_disabled" if cap and not capability_dispatch_ok(cap)
            else "capability_filtered_by_phase" if cap and not phase_allows(cap, str(getattr(cursor, "phase", "") or ""))
            else "capability_missing_from_menu"
        )
        if writer:
            writer.append("orchestrator/blocked", {
                "reason_code": reason_code,
                "milestone_id": str((focus or {}).get("id") or ""),
                "capability_id": cap,
                **dict(zip(("case_step", "phase"), step_scope_key(cursor))),
            })
        from mino_nexus.loop.intent_handoff import decision_for_gap, mark_gap

        gap = dict(focus or {})
        gap["handoff_question"] = str(gap.get("title") or gap.get("source_clause") or cap or "继续当前步骤")
        mark_gap(gap, reason=reason_code)
        return OrchestratedTurn(decision=decision_for_gap(gap, ctx=ctx, phase=str(getattr(cursor, "phase", "") or "")))
    return OrchestratedTurn(decision=decision)
