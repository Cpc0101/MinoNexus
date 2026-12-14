from __future__ import annotations

from typing import Any, Optional

from mino_nexus.ai.schemas import AgentDecision

WITHHOLD_HINT = (
    "【送图准入】当前 probe 显示前台不是被测 App，本回合默认不向模型发送截图（避免微信/设置页误导决策）。"
    "若本步必须分析当前第三方/系统屏，请在 JSON 根字段设 "
    "`allow_foreign_foreground_llm_image`: true，系统将立即用同屏截图重试决策一次；"
    "分析完成后请设回 false 或勿再申请。"
)


def reset_case_llm_image_gate(ctx: Any) -> None:
    ctx.allow_foreign_foreground_llm_image = False


def case_foreign_image_policy(ctx: Any) -> str:
    scene = dict(getattr(ctx, "case_scene", None) or {})
    pol = str(scene.get("foreign_foreground_llm_image") or "deny").strip().lower()
    return pol if pol in ("deny", "allow_always") else "deny"


def foreign_foreground_active(ctx: Any) -> bool:
    fg = str(getattr(ctx, "app_foreground", "") or "").strip().lower()
    return fg == "no"


def should_withhold_llm_image(ctx: Any, *, shot: Any = None) -> bool:
    from mino_nexus.action_space.scheme import action_scheme, execution_scheme
    if action_scheme(ctx) == "dom_preferred" and execution_scheme(ctx) == "dom":
        return True
    if case_foreign_image_policy(ctx) == "allow_always":
        return False
    detail = dict(getattr(shot, "remote_detail", None) or {})
    target = detail.get("target") if isinstance(detail.get("target"), dict) else {}
    generation = str(getattr(ctx, "session_generation", "") or "")
    identity = (detail.get("pid"), detail.get("window_id"))
    if (
        getattr(shot, "source", "") == "desktop"
        and callable(getattr(shot, "has_image", None)) and shot.has_image()
        and detail.get("capture_scope") == "window"
        and generation and detail.get("session_generation") == generation
        and target.get("kind") == "window"
        and identity == (target.get("pid"), target.get("window_id"))
        and all(isinstance(value, int) and not isinstance(value, bool) and value > 0 for value in identity)
    ):
        return False
    if not foreign_foreground_active(ctx):
        return False
    return not bool(getattr(ctx, "allow_foreign_foreground_llm_image", False))


def execution_line(ctx: Any) -> str:
    pol = case_foreign_image_policy(ctx)
    transient = "allow" if bool(getattr(ctx, "allow_foreign_foreground_llm_image", False)) else "deny"
    fg = str(getattr(ctx, "app_foreground", "") or "unknown")
    return (
        f"【执行上下文·送图】case_policy={pol} transient={transient} app_foreground={fg}"
    )


def parse_allow_foreign_flag(decision: AgentDecision) -> Optional[bool]:
    raw = decision.raw_llm if isinstance(decision.raw_llm, dict) else {}
    if "allow_foreign_foreground_llm_image" not in raw:
        return None
    val = raw.get("allow_foreign_foreground_llm_image")
    if val is True or str(val).strip().lower() in ("true", "1", "yes", "allow"):
        return True
    if val is False or str(val).strip().lower() in ("false", "0", "no", "deny"):
        return False
    return None


def apply_allow_foreign_flag(ctx: Any, decision: AgentDecision) -> None:
    parsed = parse_allow_foreign_flag(decision)
    if parsed is True:
        ctx.allow_foreign_foreground_llm_image = True
    elif parsed is False:
        ctx.allow_foreign_foreground_llm_image = False


def clear_transient_llm_image_gate(ctx: Any) -> None:
    ctx.allow_foreign_foreground_llm_image = False
