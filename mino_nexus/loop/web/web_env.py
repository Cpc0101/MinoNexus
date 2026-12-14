from __future__ import annotations

from typing import Any, Literal, Optional

WebBrowserPolicy = Literal["preserve", "reset"]

from mino_nexus.core.log import SLog
from mino_nexus.core.schemas import PlanEvent
from mino_nexus.loop.router_proxy import RouterProxy
from mino_nexus.runtime.run_context import is_web_slot

TAG = "WebEnv"

from mino_nexus.core.wire_step import (  # noqa: E402,F401
    FRAME_AGENT_SLOT_BASE,
    FRAME_STEP,
    agent_step_idx,
    frame_step,
)


def recovery_operation_step_idx() -> int:
    from uuid import uuid4

    return (1 << 52) | (uuid4().int & ((1 << 52) - 1))


def is_web_context(ctx: Any) -> bool:
    return is_web_slot(
        str(getattr(ctx, "sn", "") or ""),
        str(getattr(ctx, "platform", "") or ""),
    )


def case_keep_browser(case: dict[str, Any] | None) -> bool:
    if not isinstance(case, dict):
        return False
    for key in ("web_keep_browser", "keep_browser"):
        if key in case:
            return bool(case.get(key))
    return False


def web_case_browser_policy(case: dict[str, Any] | None) -> WebBrowserPolicy:
    if not isinstance(case, dict):
        return "reset"
    if case_keep_browser(case):
        return "preserve"
    pre = str(case.get("precondition") or "").strip()
    rk = case.get("resource_key") if isinstance(case.get("resource_key"), dict) else None
    scene_raw = case.get("case_scene") if isinstance(case.get("case_scene"), dict) else None
    if scene_raw is None and isinstance(case.get("scene"), dict):
        scene_raw = case.get("scene")
    from mino_nexus.runtime.session_gate import ensure_case_scene, is_login_module_case

    scene = ensure_case_scene(case, scene_raw)
    from mino_nexus.resources.resource_preflight import claim_requires_clear_cache

    if claim_requires_clear_cache(
        rk,
        scene,
        pre,
    ):
        return "reset"
    prep = str(scene.get("session_prep") or "skip").strip().lower()
    req = str(scene.get("required_session") or "any").strip().lower()
    if req == "logged_in" and prep == "skip":
        return "preserve"
    if prep in ("logout", "relogin"):
        return "reset"
    if req == "guest":
        return "reset"
    if is_login_module_case(case, scene):
        return "reset"
    from mino_nexus.resources.session.ensure import account_need_from_case

    need = account_need_from_case(case, scene)
    session_hint = str(need.get("session") or "").strip().lower()
    if session_hint == "guest":
        return "reset"
    if session_hint == "logged_in":
        return "preserve"
    for item in scene.get("prep_items") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip().lower()
        if kind in ("check_not_logged_in", "clear_cache"):
            return "reset"
    return "reset"


def should_shutdown_browser_before_case(case: dict[str, Any] | None) -> bool:
    return web_case_browser_policy(case) == "reset"


def should_shutdown_browser_after_case(
    case: dict[str, Any] | None,
    *,
    next_case: dict[str, Any] | None = None,
) -> bool:
    if not isinstance(case, dict):
        return True
    if case_keep_browser(case):
        return False
    if isinstance(next_case, dict) and web_case_browser_policy(next_case) == "preserve":
        return False
    return True


def _dispatch_close(
    proxy: RouterProxy,
    *,
    run_id: str,
    step_idx: int,
    shutdown_browser: bool,
    label: str,
) -> None:
    params = {"shutdown_browser": True} if shutdown_browser else {}
    event = PlanEvent(
        seq=0,
        capability_id="close_app",
        event_kind="close_app",
        params=params,
        ai_reasoning=label,
        label=label,
        expected_executor="playwright",
    )
    try:
        proxy.dispatch(event, run_id=run_id, step_idx=step_idx)
    except Exception as exc:
        SLog.w(TAG, f"close_app sn={proxy.sn} step={step_idx} shutdown={shutdown_browser}: {exc!r}")


def reset_before_case(
    proxy: RouterProxy,
    ctx: Any,
    *,
    run_id: str,
    case_seq: int,
    case: dict[str, Any] | None = None,
) -> None:
    if not is_web_context(ctx):
        return
    if not should_shutdown_browser_before_case(case):
        SLog.i(TAG, f"case_seq={case_seq} preserve browser (logged_in prep)")
        return
    _dispatch_close(
        proxy,
        run_id=run_id,
        step_idx=frame_step(case_seq, 0),
        shutdown_browser=True,
        label="用例开始前清理 Chromium",
    )


def cleanup_after_case(
    proxy: RouterProxy,
    ctx: Any,
    *,
    run_id: str,
    case_seq: int,
    case: dict[str, Any] | None = None,
    next_case: dict[str, Any] | None = None,
) -> None:
    if not is_web_context(ctx):
        return
    if case_keep_browser(case):
        _dispatch_close(
            proxy,
            run_id=run_id,
            step_idx=frame_step(case_seq, 9),
            shutdown_browser=False,
            label="用例结束后关闭页面",
        )
        return
    if not should_shutdown_browser_after_case(case, next_case=next_case):
        SLog.i(TAG, f"case_seq={case_seq} keep Chromium for next logged_in case")
        return
    _dispatch_close(
        proxy,
        run_id=run_id,
        step_idx=frame_step(case_seq, 9),
        shutdown_browser=True,
        label="用例结束后关闭 Chromium",
    )


def release_run(proxy: RouterProxy, *, run_id: str) -> None:
    _dispatch_close(
        proxy,
        run_id=run_id,
        step_idx=FRAME_STEP + 9998,
        shutdown_browser=True,
        label="任务结束关闭 Chromium",
    )
    try:
        proxy.notify_scout_cancel_run(run_id)
    except Exception as exc:
        SLog.w(TAG, f"cancel_run sn={proxy.sn}: {exc!r}")


def release_web_for_run(
    run_id: str,
    *,
    sns: Optional[list[str]] = None,
    platforms_by_sn: Optional[dict[str, str]] = None,
) -> None:
    seen: set[str] = set()
    for sn in sns or []:
        sn = str(sn or "").strip()
        if not sn or sn in seen:
            continue
        seen.add(sn)
        plat = (platforms_by_sn or {}).get(sn, "")
        if not is_web_slot(sn, plat):
            continue
        release_run(RouterProxy(sn, run_id=run_id), run_id=run_id)


def release_devices_for_run(
    run_id: str,
    *,
    sns: Optional[list[str]] = None,
    platforms_by_sn: Optional[dict[str, str]] = None,
    allow_unbound_cleanup: bool = True,
) -> None:
    from mino_nexus.casework.run_write_safety import protected
    if protected(run_id):
        SLog.w(TAG, f"run={run_id} 存在未知写，保留隔离；不能用任务终态证明资源已释放")
        return
    if allow_unbound_cleanup:
        release_web_for_run(run_id, sns=sns, platforms_by_sn=platforms_by_sn)
    seen: set[str] = set()
    for sn in sns or []:
        sn = str(sn or "").strip()
        if not sn or sn in seen:
            continue
        seen.add(sn)
        plat = (platforms_by_sn or {}).get(sn, "")
        if allow_unbound_cleanup and is_web_slot(sn, plat):
            continue
        try:
            RouterProxy(sn, run_id=run_id).notify_scout_cancel_run(run_id)
        except Exception as exc:
            SLog.w(TAG, f"cancel_run sn={sn}: {exc!r}")
