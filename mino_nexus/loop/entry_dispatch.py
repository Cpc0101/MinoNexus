"""Dispatch a single navigation probe selected by the entry planner."""
from __future__ import annotations

import time
from typing import Any

import mino_nexus.navigation.entries.plan as entry_plan
from mino_nexus.navigation.entries import store


def dispatch_entry(
    *,
    event: Any,
    ctx: Any,
    router: Any,
    t0: float,
    app_id: str,
    project_id: str,
    target: str,
    nav_attempt: dict[str, Any],
) -> Any:
    """在 FSM 缺失/无路时执行一条入口探针；返回 EventResult 或 None。"""
    from mino_nexus.loop.local_executors import _result, _hierarchy_nodes
    from mino_nexus.core.protocol import EventStatus

    plan = entry_plan.plan_entry(app_id=app_id, project_id=project_id, ctx=ctx, target=target)
    nav_attempt.update({
        "entry_plan": plan.get("kind"),
        "entry_target": plan.get("target"),
        "entry_id": (plan.get("entry") or {}).get("entry_id") if isinstance(plan.get("entry"), dict) else "",
        "entry_confidence": (plan.get("entry") or {}).get("confidence") if isinstance(plan.get("entry"), dict) else None,
        "entry_gap_id": (plan.get("gap") or {}).get("gap_id") if isinstance(plan.get("gap"), dict) else "",
        "entry_arrived": bool(plan.get("kind") == "arrived"),
    })
    if plan.get("kind") == "arrived":
        nav_attempt["arrived_at_target"] = True
        nav_attempt["plan_ok"] = True
        nav_attempt["plan_error"] = ""
        return _result(
            event,
            status=EventStatus.PASS,
            summary=str(plan.get("summary") or "已到达目标页"),
            executor="internal",
            elapsed_ms=int((time.time() - t0) * 1000),
            raw_response={
                "nav_attempt": nav_attempt,
                "correction_hint": "已在目标页；不要重复点击入口，继续当前步骤的检查/操作。",
            },
        )
    if plan.get("kind") != "tap":
        summary = str(plan.get("summary") or "入口缺失")
        return _result(
            event,
            status=EventStatus.DECLINED,
            summary=summary,
            error="entry_gap",
            executor="internal",
            elapsed_ms=int((time.time() - t0) * 1000),
            raw_response={
                "local_reason": "entry_gap",
                "correction_hint": summary,
                "nav_attempt": nav_attempt,
            },
        )
    entry = plan.get("entry") if isinstance(plan.get("entry"), dict) else {}
    entry_id = str(entry.get("entry_id") or "")
    if entry_id and str(getattr(ctx, "_nav_entry_tapped", "") or "") == entry_id:
        summary = (
            f"入口「{entry.get('target_label') or target}」已经点击过一次，"
            "但当前帧仍未确认到达。不得重复点击，按未到达缺口处理。"
        )
        nav_attempt["plan_error"] = "entry_arrival_unverified"
        try:
            store.record_result(entry_id, success=False, detail="arrival_unverified")
        except Exception:  # noqa: BLE001
            pass
        return _result(
            event,
            status=EventStatus.DECLINED,
            summary=summary,
            error="entry_gap",
            executor="internal",
            elapsed_ms=int((time.time() - t0) * 1000),
            raw_response={"local_reason": "entry_gap", "correction_hint": summary, "nav_attempt": nav_attempt},
        )
    node = plan.get("trigger_node") if isinstance(plan.get("trigger_node"), dict) else {}
    selector = entry_plan.entry_selector(entry)
    text = str(plan.get("trigger_text") or "").strip()
    params: dict[str, Any] = {"selector_text": text, "text": text}
    rid = str(selector.get("resource_id") or "").strip()
    desc = str(selector.get("content_desc") or "").strip()
    if rid:
        params["resource_id"] = rid
    if desc and desc != text:
        params["content_desc"] = desc
    nodes = entry_plan.entry_nodes(ctx) or _hierarchy_nodes(ctx)
    if isinstance(nodes, list) and nodes:
        from mino_nexus.loop.tap_enrich import enrich_tap_params
        from mino_nexus.contract.coords import lift_selector_target

        params = enrich_tap_params(params, nodes, hint=text)
        lift_selector_target(params)
    if not node and not params.get("x") and not params.get("y") and not params.get("point"):
        summary = str(plan.get("summary") or "入口没有可点击坐标")
        return _result(
            event,
            status=EventStatus.DECLINED,
            summary=summary,
            error="entry_trigger_unlocatable",
            executor="internal",
            elapsed_ms=int((time.time() - t0) * 1000),
            raw_response={"local_reason": "entry_gap", "correction_hint": summary, "nav_attempt": nav_attempt},
        )
    from mino_nexus.core.schemas import PlanEvent
    from mino_nexus.core.wire_step import agent_step_idx

    exec_event = PlanEvent(
        seq=int(getattr(event, "seq", 0) or 0),
        capability_id="tap_element",
        event_kind="tap_element",
        params=params,
        ai_reasoning=str(plan.get("summary") or "entry_probe"),
        label=f"Entry→{text}",
    )
    scout_run_id = str(getattr(ctx, "scout_run_id", "") or getattr(ctx, "run_id", "") or "")
    case_seq = int(getattr(ctx, "case_seq", 0) or 0)
    nav_attempt["exec_cap"] = "tap_element"
    nav_attempt["entry_trigger"] = text
    if router is None:
        return _result(
            event,
            status=EventStatus.PASS,
            summary=str(plan.get("summary") or "未连接设备，仅返回入口规划"),
            executor="internal",
            elapsed_ms=int((time.time() - t0) * 1000),
            raw_response={"nav_attempt": nav_attempt},
        )
    exec_result = router.dispatch(
        exec_event,
        run_id=scout_run_id,
        step_idx=agent_step_idx(case_seq, int(getattr(event, "seq", 0) or 0)),
        ctx=ctx,
    )
    exec_st = exec_result.status.value if hasattr(exec_result.status, "value") else str(exec_result.status)
    nav_attempt["tap_status"] = exec_st
    if exec_st in ("pass", "done"):
        if entry_id:
            setattr(ctx, "_nav_entry_tapped", entry_id)
        return _result(
            event,
            status=EventStatus.PASS,
            summary=f"{plan.get('summary')}；已点击，等待下一帧确认到达",
            executor="internal",
            elapsed_ms=int((time.time() - t0) * 1000),
            raw_response={
                "nav_attempt": nav_attempt,
                "correction_hint": "入口已点击；下一步必须观察并确认目标页 DOM/指纹，不得把点击成功当成到达。",
            },
        )
    try:
        store.record_result(str(entry.get("entry_id") or ""), success=False, detail=exec_st)
    except Exception:  # noqa: BLE001
        pass
    return _result(
        event,
        status=EventStatus.DECLINED,
        summary=f"入口点击失败：{exec_result.summary or exec_result.error or exec_st}",
        error="entry_tap_failed",
        executor="internal",
        elapsed_ms=int((time.time() - t0) * 1000),
        raw_response={"local_reason": "entry_gap", "correction_hint": str(exec_result.summary or ""), "nav_attempt": nav_attempt},
    )
