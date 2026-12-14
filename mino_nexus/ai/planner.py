from __future__ import annotations
import json
import re
import time
from typing import Any, Optional
from pydantic import ValidationError
from mino_nexus.core.log import SLog
from mino_nexus.ai.job_slots import (
    assemble_widget_state_slots,
    assemble_agent_decide_slots,
    assemble_assert_vision_slots,
    assemble_inspect_session_slots,
    assemble_vision_plan_slots,
    assemble_vision_exec_slots,
)
from mino_nexus.platform.llm.render import JobRenderError, render
from mino_nexus.contract.coords import lift_selector_target, prepare_xy_params_for_execute
from mino_nexus.platform.llm.client import (
    call_chat_text,
    resolve_regression_provider,
)
from mino_nexus.ai.schemas import (
    AssertResult,
    AgentDecision,
    AgentAction,
    VisionPlanDecision,
    BaselineContext,
    CaseGoal,
    CaseCheckpoint,
    CaseSpec,
    HitlComposerResult,
    LocateResult,
    PersonaExpandResult,
    PlanEvent,
    PlanResult,
    ReplanResult,
)
from mino_nexus.runtime.menu import available_menu_brief
from mino_nexus.runtime.run_context import RunContext
TAG = "RegressionPlanner"


def _llm_image(image_base64: str, image_mime: str = "image/png") -> tuple[str, str]:
    raw = str(image_base64 or "").strip()
    if not raw:
        return "", str(image_mime or "image/png")
    try:
        from mino_nexus.platform.llm_image import make_llm_jpeg

        jpeg, mime = make_llm_jpeg(raw)
        if jpeg:
            return jpeg, mime
    except Exception as exc:
        SLog.d(TAG, f"llm jpeg skipped: {exc}")
    return raw, str(image_mime or "image/png")


def _chat(*, job: str, provider, messages, job_meta: dict | None = None, **kwargs):
    from mino_nexus.platform.llm import dispatch_log as dispatch

    tok = dispatch.bind(role="test-engineer", job=job, skill=job,
                        prompt_version=(job_meta or {}).get("prompt_version"),
                        prompt_sha=(job_meta or {}).get("prompt_sha"),
                        call_parameters=(job_meta or {}).get("call"))
    try:
        try:
            from mino_nexus.records.eventlog.writer import append_llm_request

            append_llm_request(job_id=job, messages=messages,
                               prompt_version=(job_meta or {}).get("prompt_version"),
                               prompt_sha=(job_meta or {}).get("prompt_sha"))
        except Exception:
            pass
        raw, meta = call_chat_text(provider=provider, messages=messages, **kwargs)
        if job_meta:
            meta = {
                **meta,
                "job_id": job_meta.get("job_id") or job,
                "role_id": job_meta.get("role_id") or "",
                "prompt_version": int(job_meta.get("prompt_version") or 1),
            }
        return raw, meta
    finally:
        dispatch.reset(tok)
def _build_menu_index(menu: list[dict[str, Any]]) -> dict[str, set[str]]:
    idx: dict[str, set[str]] = {}
    for cap in menu:
        cap_id = str(cap.get("id") or "")
        if not cap_id:
            continue
        execs: set[str] = set()
        for impl in cap.get("implementations") or []:
            ex = str(impl.get("executor") or "")
            if ex:
                execs.add(ex)
        idx[cap_id] = execs
    return idx
def _validate_events(
    events: list[PlanEvent],
    menu_index: dict[str, set[str]],
) -> tuple[list[PlanEvent], list[str]]:
    out: list[PlanEvent] = []
    warnings: list[str] = []
    for ev in events:
        if ev.capability_id not in menu_index:
            warnings.append(
                f"event seq={ev.seq} capability_id={ev.capability_id!r} 不在菜单里，已丢弃"
            )
            continue
        allowed = menu_index[ev.capability_id]
        if ev.expected_executor and ev.expected_executor not in allowed:
            warnings.append(
                f"event seq={ev.seq} capability={ev.capability_id} "
                f"expected_executor={ev.expected_executor!r} 不在该 cap 的 implementations 里 "
                f"{sorted(allowed)}，尝试用首个可用执行器替换"
            )
            ev = ev.model_copy(update={"expected_executor": next(iter(sorted(allowed)), "")})
        if ev.fallback_executors:
            cleaned = [x for x in ev.fallback_executors if x in allowed and x != ev.expected_executor]
            if cleaned != ev.fallback_executors:
                ev = ev.model_copy(update={"fallback_executors": cleaned})
        out.append(ev)
    return out, warnings
def _parse_plan_result(raw: dict[str, Any], case_id: str, menu_index: dict[str, set[str]]) -> PlanResult:
    warnings: list[str] = []
    mode = (raw.get("mode") or "plan").strip().lower()
    if mode not in {"plan", "decline"}:
        warnings.append(f"unknown mode={mode!r}, 强制 decline")
        mode = "decline"

    events: list[PlanEvent] = []
    raw_events = raw.get("events") or []
    if mode == "plan":
        if not isinstance(raw_events, list) or not raw_events:
            warnings.append("mode=plan 但 events 为空，强制 decline")
            mode = "decline"
        else:
            for idx, ev_raw in enumerate(raw_events, start=1):
                if not isinstance(ev_raw, dict):
                    warnings.append(f"events[{idx-1}] 非 dict，丢弃")
                    continue
                ev_raw.setdefault("seq", idx)
                ev_raw.setdefault("ai_reasoning", "（模型未给出 reasoning）")
                ev_raw.setdefault("capability_id", "")
                try:
                    events.append(PlanEvent.model_validate(ev_raw))
                except ValidationError as ve:
                    warnings.append(f"events[{idx-1}] schema 不合法: {ve.errors()[:1]}")
            events, more_warn = _validate_events(events, menu_index)
            warnings.extend(more_warn)
            if not events:
                warnings.append("events 全部校验失败，强制 decline")
                mode = "decline"

    if mode == "decline" and not raw.get("decline_reason"):
        raw["decline_reason"] = "模型未指明原因" if not warnings else "; ".join(warnings[:3])

    result = PlanResult(
        mode=mode,  # type: ignore[arg-type]
        case_id=raw.get("case_id") or case_id,
        ai_reasoning=str(raw.get("ai_reasoning") or "").strip() or "（模型未给出 reasoning）",
        confidence=float(raw.get("confidence") or 0.0),
        events=events,
        decline_reason=str(raw.get("decline_reason") or ""),
        open_questions=[str(x) for x in (raw.get("open_questions") or []) if str(x).strip()],
        raw_llm=raw,
        parse_warnings=warnings,
    )
    return result
def _parse_replan_result(raw: dict[str, Any], menu_index: dict[str, set[str]]) -> ReplanResult:
    warnings: list[str] = []
    mode = (raw.get("mode") or "replan").strip().lower()
    if mode not in {"replan", "decline", "give_up"}:
        warnings.append(f"unknown mode={mode!r}, 强制 decline")
        mode = "decline"

    events: list[PlanEvent] = []
    raw_events = raw.get("events") or []
    if mode == "replan":
        if not isinstance(raw_events, list) or not raw_events:
            warnings.append("mode=replan 但 events 为空，强制 decline")
            mode = "decline"
        else:
            for idx, ev_raw in enumerate(raw_events, start=1):
                if not isinstance(ev_raw, dict):
                    warnings.append(f"events[{idx-1}] 非 dict，丢弃")
                    continue
                ev_raw.setdefault("seq", idx)
                ev_raw.setdefault("ai_reasoning", "（模型未给出 reasoning）")
                ev_raw.setdefault("capability_id", "")
                try:
                    events.append(PlanEvent.model_validate(ev_raw))
                except ValidationError as ve:
                    warnings.append(f"events[{idx-1}] schema 不合法: {ve.errors()[:1]}")
            events, more_warn = _validate_events(events, menu_index)
            warnings.extend(more_warn)
            if not events:
                warnings.append("events 全部校验失败，强制 decline")
                mode = "decline"

    if mode in {"decline", "give_up"} and not raw.get("decline_reason"):
        raw["decline_reason"] = "模型未指明原因" if not warnings else "; ".join(warnings[:3])

    return ReplanResult(
        mode=mode,  # type: ignore[arg-type]
        ai_reasoning=str(raw.get("ai_reasoning") or "").strip() or "（模型未给出 reasoning）",
        events=events,
        drop_remaining=bool(raw.get("drop_remaining", True)),
        decline_reason=str(raw.get("decline_reason") or ""),
        needs_human=bool(raw.get("needs_human", False)),
        raw_llm=raw,
        parse_warnings=warnings,
    )
def _parse_assert_result(
    raw: dict[str, Any],
    *,
    width: int = 1080,
    height: int = 1920,
) -> AssertResult:
    from mino_nexus.navigation.geometry.nav_screen_layout import normalize_vision_layout

    warnings: list[str] = []
    passed = raw.get("passed")
    if type(passed) is not bool:
        warnings.append("passed 必须是 JSON 布尔值")
        passed = False
    try:
        confidence = float(raw.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
        warnings.append("confidence 格式不合法")
    confidence = max(0.0, min(1.0, confidence))
    evidence = str(raw.get("evidence") or "").strip()
    if not evidence:
        warnings.append("evidence 为空，模型未遵守约束")
        passed = False
    raw_layout = raw.get("screen_layout")
    screen_layout = (
        normalize_vision_layout(raw_layout, screen_w=width, screen_h=height)
        if isinstance(raw_layout, dict)
        else {}
    )
    return AssertResult(
        passed=passed,
        confidence=confidence,
        ai_reasoning=str(raw.get("ai_reasoning") or "").strip() or "（模型未给出 reasoning）",
        evidence=evidence,
        screen_layout=screen_layout,
        raw_llm=raw,
        parse_warnings=warnings,
    )
def assert_visual(
    *,
    expectation: str,
    image_base64: str,
    image_mime: str = "image/jpeg",
    ai_hint: str = "",
    context_block: str = "",
    provider_id: Optional[str] = None,
    timeout_sec: int = 60,
) -> AssertResult:
    provider, gate = resolve_regression_provider(provider_id)
    if provider is None:
        return AssertResult(
            passed=False, confidence=0.0,
            ai_reasoning=f"未启用 AI 视觉：{gate.get('reason')}",
            evidence="",
            parse_warnings=["provider unavailable"],
        )
    image_base64, image_mime = _llm_image(image_base64, image_mime)
    slots = assemble_assert_vision_slots(
        expectation=expectation,
        image_base64=image_base64,
        image_mime=image_mime,
        ai_hint=ai_hint,
        context_block=context_block,
    )
    try:
        messages, job_meta = render("assert-vision", slots)
    except JobRenderError as e:
        return AssertResult(
            passed=False, confidence=0.0,
            ai_reasoning=str(e),
            evidence="",
            parse_warnings=["job render failed"],
        )
    call = job_meta.get("call") or {}
    raw, meta = _chat(
        job="assert-vision",
        provider=provider,
        messages=messages,
        job_meta=job_meta,
        temperature=float(call.get("temperature", 0.0)),
        max_tokens=int(call.get("max_tokens", 512)),
        timeout_sec=int(call.get("timeout_sec", timeout_sec)),
        json_mode=bool(call.get("json_mode", True)),
    )
    if raw is None:
        return AssertResult(
            passed=False, confidence=0.0,
            ai_reasoning="LLM 返回空 / JSON 解析失败",
            evidence="",
            parse_warnings=[str(meta.get("error") or meta.get("content_preview") or "")[:160]],
            raw_llm={"meta": meta},
        )
    result = _parse_assert_result(raw)
    from mino_nexus.core.secret_redaction import sanitize
    result.raw_llm["meta"] = sanitize(meta)
    result.raw_llm["prompt_version"] = job_meta.get("prompt_version")
    result.raw_llm["prompt_sha"] = job_meta.get("prompt_sha")
    return result
def verify_step_expected(
    *,
    expectation: str,
    image_base64: str,
    image_mime: str = "image/png",
    provider_id: Optional[str] = None,
    timeout_sec: int = 60,
    context_block: str = "",
) -> AssertResult:
    extra = (
        "只根据当前截图判定。图上有的东西就是有；禁止假设会被关掉或点掉。"
        "不要因为「可以关掉所以算不出现」而判通过。"
    )
    ctx = "\n".join(x for x in ((context_block or "").strip(), extra) if x)
    return assert_visual(
        expectation=expectation,
        image_base64=image_base64,
        image_mime=image_mime,
        ai_hint="",
        context_block=ctx,
        provider_id=provider_id,
        timeout_sec=timeout_sec,
    )
_HITL_FALLBACK_TITLES = {
    "confirm":          "需要您确认下一步操作",
    "input_text":       "需要您输入信息",
    "choice_single":    "需要您从下列选项中选择",
    "choice_multiple":  "需要您从下列选项中多选",
    "upload_image":     "需要您上传一张参考截图",
    "acknowledge":      "请知悉以下事项",
}
def _parse_persona_sub_events(
    raw_events: list[Any],
    menu_index: dict[str, set[str]],
) -> tuple[list[PlanEvent], list[str]]:
    out: list[PlanEvent] = []
    warnings: list[str] = []
    if not isinstance(raw_events, list):
        return out, ["sub_events 非数组，全部丢弃"]

    for idx, raw in enumerate(raw_events):
        if not isinstance(raw, dict):
            warnings.append(f"sub_events[{idx}] 非对象，跳过")
            continue
        cap = str(raw.get("capability_id") or "")
        if not cap or cap not in menu_index:
            warnings.append(f"sub_events[{idx}] capability_id={cap!r} 不在菜单，丢弃")
            continue
        ex = str(raw.get("expected_executor") or "")
        allowed = menu_index.get(cap, set())
        if ex and ex not in allowed:
            warnings.append(
                f"sub_events[{idx}] expected_executor={ex!r} 不在 cap={cap!r} 的 impls"
                f" {sorted(allowed)} → 清空，让 router 自选"
            )
            ex = ""
        try:
            seq = int(raw.get("seq") or (idx + 1))
        except (TypeError, ValueError):
            seq = idx + 1
        ev = PlanEvent(
            seq=seq,
            case_step_index=raw.get("case_step_index"),
            capability_id=cap,
            event_kind=str(raw.get("event_kind") or cap),
            params=raw.get("params") or {},
            needs_vlm=bool(raw.get("needs_vlm")),
            expected_executor=ex,
            fallback_executors=[
                str(x) for x in (raw.get("fallback_executors") or [])
                if isinstance(x, str) and x in allowed
            ],
            ai_reasoning=str(raw.get("ai_reasoning") or "").strip() or "（模型未给出 reasoning）",
            label=str(raw.get("label") or "")[:120],
        )
        out.append(ev)
    return out, warnings
_PROCESS_KIND_RE = re.compile(r"加载占位|加载中|生成中|切换中|转圈|进度未|占位符|占位图")
def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    return []
def _checkpoint_kind(raw_kind: str, description: str) -> str:
    kind = (raw_kind or "").strip().lower()
    if kind in {"process", "transient", "mid"}:
        return "process"
    if kind in {"terminal", "final", "end"}:
        return "terminal"
    return "process" if _PROCESS_KIND_RE.search(description or "") else "terminal"
def _split_process_from_success(
    success: str, cps: list[CaseCheckpoint],
) -> tuple[list[CaseCheckpoint], str]:
    text = (success or "").strip()
    if not text:
        return cps, text
    parts = [p.strip() for p in re.split(r"[。；;\n]+", text) if p.strip()]
    keep: list[str] = []
    moved: list[str] = []
    for part in parts:
        if _PROCESS_KIND_RE.search(part):
            moved.append(part)
        else:
            keep.append(part)
    extra = list(cps)
    for i, desc in enumerate(moved, 1):
        if any(desc in c.description or c.description in desc for c in extra):
            for c in extra:
                if desc in c.description or c.description in desc:
                    c.kind = "process"
            continue
        extra.append(CaseCheckpoint(id=f"cp_p{i}", description=desc, kind="process"))
    success_out = "。".join(keep) if keep else text
    if moved:
        success_out = success_out.rstrip("。") + "。终态只判定完成后的稳定界面，不要把加载/占位/生成中/切换中当作最终失败理由。"
    return extra, success_out
def _checkpoints_from_expected(case_spec: CaseSpec) -> list[CaseCheckpoint]:
    from mino_nexus.ai.case_text import parse_numbered_items_rules

    rows: list[tuple[int, str]] = []
    seen: set[str] = set()
    for step in case_spec.steps or []:
        t = (step.expected or "").strip()
        n = int(getattr(step, "index", 0) or 0)
        if t and n and t not in seen:
            seen.add(t)
            rows.append((n, t))
    if not rows:
        raw = (case_spec.expected or "").strip()
        for it in parse_numbered_items_rules(raw) if raw else []:
            t = str(it.get("text") or "").strip()
            n = int(it.get("num") or 0) or (len(rows) + 1)
            if t and t not in seen:
                seen.add(t)
                rows.append((n, t))
    return [
        CaseCheckpoint(
            id=f"cp{n}",
            description=desc,
            kind=_checkpoint_kind("", desc),
        )
        for n, desc in rows
    ]
def _parse_allow_foreign_raw(val: Any) -> Optional[bool]:
    if val is True or str(val).strip().lower() in ("true", "1", "yes", "allow"):
        return True
    if val is False or str(val).strip().lower() in ("false", "0", "no", "deny"):
        return False
    return None


def _parse_agent_decision(raw: dict[str, Any], width: int, height: int) -> AgentDecision:
    warnings: list[str] = []
    status = (raw.get("status") or "continue").strip().lower()
    if status not in {"continue", "done", "give_up", "ask_human", "skip"}:
        warnings.append(f"unknown status={status!r} → continue")
        status = "continue"
    action: Optional[AgentAction] = None
    raw_action = raw.get("action")
    if isinstance(raw_action, dict) and raw_action.get("capability_id"):
        params = raw_action.get("params") if isinstance(raw_action.get("params"), dict) else {}
        prepare_xy_params_for_execute(params, width, height)
        if str(raw_action.get("capability_id")) == "input_text":
            selector_params = {k: v for k, v in params.items() if k != "text"}
            lift_selector_target(selector_params)
            if selector_params.get("target"):
                params["target"] = selector_params["target"]
        else:
            lift_selector_target(params)
        action = AgentAction(capability_id=str(raw_action.get("capability_id")), params=params)
    if status in {"continue", "ask_human"} and action is None:
        warnings.append(f"status={status} 但无有效 action")
    subflow = str(raw.get("subflow") or "none").strip().lower() or "none"
    if subflow in {"create", "publish", "create_publish", "generating"}:
        subflow = "create_publish"
    elif subflow not in {"none", "create_publish"}:
        subflow = "none"
    published: dict[str, Any] = {}
    raw_pub = raw.get("published")
    if isinstance(raw_pub, dict):
        published = {k: v for k, v in raw_pub.items() if v not in (None, "", [])}
    elif isinstance(raw_pub, str) and raw_pub.strip() and raw_pub.strip().lower() not in {"null", "none"}:
        published = {"note": raw_pub.strip()}
    from mino_nexus.navigation.geometry.nav_screen_layout import normalize_vision_layout

    raw_layout = raw.get("screen_layout")
    screen_layout = (
        normalize_vision_layout(raw_layout, screen_w=width, screen_h=height)
        if isinstance(raw_layout, dict)
        else {}
    )
    raw_vlm = raw.get("vlm_hierarchy")
    vlm_hierarchy: dict[str, Any] = {}
    if isinstance(raw_vlm, dict):
        nodes = raw_vlm.get("nodes")
        if isinstance(nodes, list):
            vlm_hierarchy = {
                "hierarchy_format": str(raw_vlm.get("hierarchy_format") or "accessibility_json"),
                "degraded_scout": bool(raw_vlm.get("degraded_scout")),
                "nodes": [n for n in nodes if isinstance(n, dict)][:40],
            }
            if raw_vlm.get("page_summary"):
                vlm_hierarchy["page_summary"] = str(raw_vlm.get("page_summary") or "").strip()
        else:
            warnings.append("vlm_hierarchy 缺少 nodes 数组，已忽略")
    allow_ff: Optional[bool] = None
    if "allow_foreign_foreground_llm_image" in raw:
        allow_ff = _parse_allow_foreign_raw(raw.get("allow_foreign_foreground_llm_image"))
    ms_rows: list[dict[str, Any]] = []
    raw_ms = raw.get("milestones")
    if isinstance(raw_ms, list):
        for item in raw_ms:
            if isinstance(item, dict) and (item.get("id") or item.get("title")):
                ms_rows.append(dict(item))
    step_outcome = str(raw.get("step_outcome") or "").strip().lower()
    prior_status = str(raw.get("prior_status") or "").strip().lower()
    if prior_status in ("pass", "done", "complete", "completed", "ok", "true"):
        prior_status = "pass"
    elif prior_status in ("fail", "failed", "pending", "in_progress", "incomplete", "unfinished"):
        prior_status = "fail"
    elif prior_status:
        warnings.append("prior_status 非法，应为 pass 或 fail")
    else:
        prior_status = ""
    return AgentDecision(
        thought=str(raw.get("thought") or "").strip(),
        action=action,
        expected_after=str(raw.get("expected_after") or "").strip(),
        status=status,  # type: ignore[arg-type]
        confidence=max(0.0, min(1.0, float(raw.get("confidence") or 0.0))),
        remember=_as_str_list(raw.get("remember")),
        checkpoint_ids=_as_str_list(raw.get("checkpoint_ids") or raw.get("checkpoints")),
        knowledge_ids=_as_str_list(raw.get("knowledge_ids") or raw.get("knowledge_id")),
        subflow=subflow,
        published=published,
        screen_layout=screen_layout,
        vlm_hierarchy=vlm_hierarchy,
        allow_foreign_foreground_llm_image=allow_ff,
        milestones=ms_rows,
        step_outcome=step_outcome,
        prior_status=prior_status,
        raw_llm=raw,
        parse_warnings=warnings,
    )
def _parse_vision_plan(raw: dict[str, Any]) -> VisionPlanDecision:
    warnings: list[str] = []
    ms = raw.get("milestones")
    ms_rows: list[dict[str, Any]] = []
    if isinstance(ms, list):
        for row in ms:
            if isinstance(row, dict):
                ms_rows.append(dict(row))
    elif ms:
        warnings.append("milestones not a list")
    digest = raw.get("plan_digest")
    if not isinstance(digest, dict):
        digest = {}
    fv = raw.get("failure_verdict")
    if not isinstance(fv, dict):
        fv = {}
    fbo = raw.get("flow_block_ops")
    hooks = raw.get("hook_calls")
    cps = raw.get("checkpoints_plan")
    append_rows: list[dict[str, Any]] = []
    raw_append = raw.get("milestones_append")
    if isinstance(raw_append, list):
        append_rows = [dict(x) for x in raw_append if isinstance(x, dict)]
    src_complete = raw.get("step_requirements_complete")
    step_complete = (
        src_complete is True
        or str(src_complete or "").strip().lower() in ("true", "1", "yes")
    )
    exit_raw = raw.get("exit_allowed")
    exit_allowed = (
        exit_raw is True
        or str(exit_raw or "").strip().lower() in ("true", "1", "yes")
        or step_complete
    )
    insert_raw = raw.get("insert_before")
    insert_before = insert_raw is True or str(insert_raw or "").strip().lower() in (
        "true",
        "1",
        "yes",
    )
    if any(str((row or {}).get("place") or "").strip().lower() == "before" for row in append_rows):
        insert_before = True
    return VisionPlanDecision(
        thought=str(raw.get("thought") or "")[:2000],
        milestones=ms_rows,
        milestones_append=append_rows,
        screen_obstacle=dict(raw.get("screen_obstacle") or {}) if isinstance(raw.get("screen_obstacle"), dict) else {},
        flow_block_ops=[dict(x) for x in fbo if isinstance(x, dict)] if isinstance(fbo, list) else [],
        hook_calls=[dict(x) for x in hooks if isinstance(x, dict)] if isinstance(hooks, list) else [],
        checkpoints_plan=[dict(x) for x in cps if isinstance(x, dict)] if isinstance(cps, list) else [],
        plan_digest=dict(digest),
        failure_verdict=dict(fv),
        step_requirements_complete=step_complete,
        exit_allowed=exit_allowed,
        insert_before=insert_before,
        raw_llm=raw,
        parse_warnings=warnings,
    )


def vision_plan_turn(
    *,
    run_context: Any,
    cursor: Any = None,
    width: int,
    height: int,
    image_base64: str,
    image_mime: str = "image/png",
    hierarchy_text: str = "",
    success_criteria: str | dict[str, Any] | None = None,
    knowledge_hint: str = "",
    knowledge_body: str = "",
    nav_assist: str = "",
    doc_context: str = "",
    provider_id: Optional[str] = None,
    timeout_sec: int = 90,
    review_program_fail: str = "",
    **_: Any,
) -> VisionPlanDecision:
    provider, gate = resolve_regression_provider(provider_id)
    if provider is None:
        return VisionPlanDecision(
            thought=f"未启用 AI 视觉：{gate.get('reason')}",
            blocked_error={"error": f"未启用 AI 视觉：{gate.get('reason')}", "fail_kind": "provider_unavailable"},
            parse_warnings=["provider unavailable"],
        )
    image_base64, image_mime = _llm_image(image_base64, image_mime)
    slots = assemble_vision_plan_slots(
        success_criteria=success_criteria,
        knowledge_hint=knowledge_hint,
        knowledge_body=knowledge_body,
        nav_assist=nav_assist,
        doc_context=doc_context,
        hierarchy_text=hierarchy_text,
        review_program_fail=review_program_fail,
        image_base64=image_base64,
        image_mime=image_mime,
    )
    try:
        messages, job_meta = render("agent-vision-plan", slots)
    except JobRenderError as e:
        return VisionPlanDecision(thought=str(e), blocked_error={"error": str(e), "fail_kind": "prompt_configuration"}, parse_warnings=["job render failed"])
    call = job_meta.get("call") or {}
    raw, meta = _chat(
        job="agent-vision-plan",
        provider=provider,
        messages=messages,
        job_meta=job_meta,
        temperature=float(call.get("temperature", 0.1)),
        max_tokens=int(call.get("max_tokens", 2048)),
        timeout_sec=int(call.get("timeout_sec", timeout_sec)),
        json_mode=bool(call.get("json_mode", True)),
    )
    if raw is None:
        err = str(meta.get("error") or "").strip() or "LLM 返回空/解析失败"
        SLog.w(TAG, f"vision_plan_turn LLM failed err={err!r}")
        return VisionPlanDecision(
            thought=err[:200],
            blocked_error={**meta, "error": err},
            raw_llm={"llm_output": None, "meta": meta},
            parse_warnings=["llm failed"],
        )
    plan = _parse_vision_plan(raw)
    plan.raw_llm = {"llm_output": raw, "meta": meta}
    return plan


def _strip_exec_planning_fields(decision: AgentDecision) -> AgentDecision:
    was_done = str(decision.status or "") == "done"
    decision.milestones = []
    decision.step_outcome = ""
    if was_done and decision.action is None:
        decision.action = AgentAction(capability_id="signal_done", params={})
    decision.status = "continue"
    raw = decision.raw_llm if isinstance(decision.raw_llm, dict) else {}
    decision.raw_llm = {**raw, "vision_exec": True}
    return decision


_VISION_EXEC_TOOL_DENY = frozenset({"install_apk", "get_app_version", "get_foreground_app", "read_device_data", "set_clipboard"})


def _clamp_to_case_deadline(run_context: Any, timeout_sec: int) -> float:
    try:
        deadline = float(getattr(run_context, "case_deadline_ts", 0) or 0)
    except (TypeError, ValueError):
        deadline = 0.0
    if deadline <= 0:
        return timeout_sec
    import time as _t

    return max(.001, min(float(timeout_sec), deadline - _t.time()))


def _case_model_deadline(run_context: Any) -> float | None:
    import time as _t
    deadline = float(getattr(run_context, "case_deadline_ts", 0) or 0)
    return _t.monotonic() + max(0, deadline - _t.time()) if deadline > 0 else None


def vision_exec_turn(
    *,
    run_context: Any,
    cursor: Any = None,
    success_criteria: str | dict[str, Any] | None = None,
    width: int,
    height: int,
    image_base64: str,
    image_mime: str = "image/png",
    reference_image_base64: str = "",
    reference_image_mime: str = "image/png",
    hierarchy_text: str = "",
    knowledge_hint: str = "",
    knowledge_body: str = "",
    session_block: str = "",
    nav_assist: str = "",
    doc_context: str = "",
    provider_id: Optional[str] = None,
    timeout_sec: int = 90,
    menu_ids: Optional[set[str]] = None,
    phase: str = "do",
    tool_kinds: Optional[list[str]] = None,
) -> AgentDecision:
    from mino_nexus.action_space.scheme import execution_scheme
    from mino_nexus.catalog.tool_schema import CONFIRM_ACTION_RESULT, REPORT_SCREEN_OBSTACLE, tools_chat_payload, tools_for_menu

    criteria = json.loads(assemble_vision_exec_slots(menu=[], success_criteria=success_criteria)["success_criteria"])
    review_confirmation = bool(criteria.get("prior_action")) and isinstance(criteria.get("review_transition"), dict)
    focused = {str(x) for x in (menu_ids or set())}
    extra = ["fsm_navigate"] if "fsm_navigate" in focused or getattr(run_context, "allow_model_recovery", False) else None
    menu = available_menu_brief(
        run_context,
        kind="agent",
        phase=phase,
        platform=str(getattr(run_context, "platform", "") or ""),
        tool_kinds=tool_kinds,
        extra_ids=extra,
    )
    if not menu and not review_confirmation:
        return AgentDecision(
            status="give_up",
            thought="capability_menu 为空（连通性丢失）",
            parse_warnings=["empty menu"],
        )
    menu = [c for c in menu if str(c.get("id") or "") not in _VISION_EXEC_TOOL_DENY]
    if menu_ids is not None:
        allow = {str(x) for x in menu_ids}
        menu = [c for c in menu if str(c.get("id") or "") in allow]
        if not menu and not review_confirmation:
            focused = "、".join(sorted(allow))
            return AgentDecision(
                status="give_up",
                thought=f"当前阶段能力菜单不包含所需能力：{focused}；依赖阻塞，未执行动作",
                parse_warnings=["focused cap missing from menu"],
            )
    menu.append({"id": REPORT_SCREEN_OBSTACLE, "summary": "只报告挡屏，由程序安排独立恢复，不点击设备，不完成原目标。"})
    if review_confirmation:
        menu.append({
            "id": CONFIRM_ACTION_RESULT,
            "summary": "确认已执行动作的可见结果，只推进回看状态，不操作设备，不需要坐标。",
        })

    image_base64, image_mime = _llm_image(image_base64, image_mime)
    provider, gate = resolve_regression_provider(provider_id)
    if provider is None:
        return AgentDecision(
            status="ask_human",
            thought=f"未启用 AI 视觉：{gate.get('reason')}",
            raw_llm={"meta": {"error": f"未启用 AI 视觉：{gate.get('reason')}", "fail_kind": "provider_unavailable"}},
            parse_warnings=["provider unavailable"],
        )
    slots = assemble_vision_exec_slots(
        menu=menu,
        success_criteria=success_criteria,
        correction_hint=str(getattr(cursor, "correction_hint", "") or ""),
        knowledge_hint=knowledge_hint,
        knowledge_body=knowledge_body,
        nav_assist=nav_assist,
        doc_context=doc_context,
        hierarchy_text=hierarchy_text,
        image_base64=image_base64,
        image_mime=image_mime,
    )
    if reference_image_base64:
        reference_image_base64, reference_image_mime = _llm_image(reference_image_base64, reference_image_mime)
    slots["reference_image_base64"] = reference_image_base64
    slots["reference_image_mime"] = reference_image_mime
    slots["reference_image_label"] = "取证前真实页面；只读导航恢复同一对象，不作为当前登录或业务结果证据" if reference_image_base64 else ""
    criteria = json.loads(slots["success_criteria"])
    reask = getattr(cursor, "visual_prior_reask", None)
    review_only = bool(review_confirmation and isinstance(reask, dict) and reask.get(
        str((criteria.get("prior_action") or {}).get("milestone_id") or "")))
    tool_payload = tools_chat_payload(tools_for_menu(
        menu,
        slim_envelope=True,
        include_control_tools=False,
        require_prior_status=bool(criteria.get("prior_action")),
        include_review_confirmation=review_confirmation,
        review_transition=criteria.get("review_transition") if review_confirmation else None,
        review_only=review_only,
        execution_scheme=execution_scheme(run_context),
    ))
    try:
        messages, job_meta = render("agent-vision-exec", slots)
        if reference_image_base64 and image_base64:
            messages.insert(1, {"role": "user", "content": [
                {"type": "text", "text": slots["reference_image_label"]},
                {"type": "image_url", "image_url": {"url": f"data:{reference_image_mime};base64,{reference_image_base64}"}},
            ]})
    except JobRenderError as e:
        return AgentDecision(status="ask_human", thought=str(e), raw_llm={"meta": {"error": str(e), "fail_kind": "prompt_configuration"}}, parse_warnings=["job render failed"])
    call = job_meta.get("call") or {}
    llm_input_debug = {
        "success_criteria": slots.get("success_criteria") or success_criteria,
        "capability_menu": menu,
        "tools": list(tool_payload.get("tools") or []),
        "image": {"width": width, "height": height, "mime": image_mime},
    }
    raw, meta = _chat(
        job="agent-vision-exec",
        provider=provider,
        messages=messages,
        job_meta=job_meta,
        temperature=float(call.get("temperature", 0.1)),
        max_tokens=int(call.get("max_tokens", 2048)),
        timeout_sec=_clamp_to_case_deadline(run_context, int(call.get("timeout_sec", timeout_sec))),
        deadline_monotonic=_case_model_deadline(run_context),
        json_mode=bool(call.get("json_mode", False)),
        extra_payload=tool_payload or None,
        allow_tools_downgrade=False,
        require_tool_calls=bool(call.get("require_tool_calls", True)),
    )
    if raw is None:
        err = str(meta.get("error") or "").strip() or "LLM 返回空/解析失败"
        SLog.w(TAG, f"vision_exec_turn LLM failed err={err!r}")
        return AgentDecision(
            status="give_up",
            thought=err[:200],
            raw_llm={"llm_input": llm_input_debug, "llm_output": None, "meta": meta, "vision_exec": True},
            parse_warnings=["llm failed"],
        )
    decision = _parse_agent_decision(raw, width, height)
    allow_ids = {str(t["function"]["name"]) for t in tool_payload.get("tools", [])}
    if review_confirmation:
        allow_ids.add(CONFIRM_ACTION_RESULT)
    if decision.action and str(decision.action.capability_id or "") not in allow_ids:
        cid = decision.action.capability_id
        decision.parse_warnings.append(f"capability_id={cid!r} 不在菜单，已丢弃")
        decision.action = None
    decision.raw_llm = {"llm_input": llm_input_debug, "llm_output": raw, "meta": meta, "vision_exec": True}
    return _strip_exec_planning_fields(decision)


def decide_next_action(
    *,
    goal: str,
    checkpoints_block: str,
    run_context: RunContext,
    history_block: str,
    width: int,
    height: int,
    image_base64: str,
    image_mime: str = "image/png",
    hierarchy_text: str = "",
    success_criteria: str | dict[str, Any] | None = None,
    memory_block: str = "",
    knowledge_hint: str = "",
    knowledge_body: str = "",
    session_block: str = "",
    nav_assist: str = "",
    doc_context: str = "",
    provider_id: Optional[str] = None,
    timeout_sec: int = 90,
    menu_ids: Optional[set[str]] = None,
    phase: str = "do",
    tool_kinds: Optional[list[str]] = None,
) -> AgentDecision:
    menu = available_menu_brief(
        run_context,
        kind="agent",
        phase=phase,
        platform=str(getattr(run_context, "platform", "") or ""),
        tool_kinds=tool_kinds,
    )
    if not menu:
        return AgentDecision(status="give_up", thought="capability_menu 为空（连通性丢失）",
                             parse_warnings=["empty menu"])
    if menu_ids:
        allow = {str(x) for x in menu_ids}
        menu = [c for c in menu if str(c.get("id") or "") in allow]
        if not menu:
            return AgentDecision(status="give_up", thought="备会话菜单为空（连通性丢失）",
                                 parse_warnings=["empty session menu"])
    from mino_nexus.catalog.tool_schema import REPORT_SCREEN_OBSTACLE, tools_chat_payload, tools_for_menu

    menu.append({"id": REPORT_SCREEN_OBSTACLE, "summary": "只报告挡屏，由程序安排独立恢复，不点击设备，不完成原目标。"})
    image_base64, image_mime = _llm_image(image_base64, image_mime)
    from mino_nexus.action_space.scheme import execution_scheme
    tool_payload = tools_chat_payload(tools_for_menu(menu, execution_scheme=execution_scheme(run_context)))
    provider, gate = resolve_regression_provider(provider_id)
    if provider is None:
        return AgentDecision(status="ask_human", thought=f"未启用 AI 视觉：{gate.get('reason')}",
                             parse_warnings=["provider unavailable"])
    from mino_nexus.resources.session.view import build_accounts_json, build_session_json

    accounts_brief = str(getattr(run_context, "accounts_brief", "") or "").strip()
    session_json = build_session_json(run_context, session_block)
    accounts_json = build_accounts_json(run_context)
    slots = assemble_agent_decide_slots(
        goal=goal,
        checkpoints_block=checkpoints_block,
        menu=menu,
        history_block=history_block,
        width=width,
        height=height,
        image_base64=image_base64,
        image_mime=image_mime,
        hierarchy_text=hierarchy_text,
        target_package=str(getattr(run_context, "target_package", "") or ""),
        target_app_name=str(getattr(run_context, "target_app_name", "") or ""),
        success_criteria=success_criteria,
        memory_block=memory_block,
        knowledge_hint=knowledge_hint,
        knowledge_body=knowledge_body,
        session_json=session_json,
        nav_assist=nav_assist,
        doc_context=doc_context,
        accounts_json=accounts_json,
        phase=phase,
        case_scene=getattr(run_context, "case_scene", None) or {},
        session_block=session_block,
        accounts_brief=accounts_brief,
    )
    try:
        messages, job_meta = render("agent-decide", slots)
    except JobRenderError as e:
        return AgentDecision(
            status="ask_human",
            thought=str(e),
            parse_warnings=["job render failed"],
        )
    call = job_meta.get("call") or {}

    llm_input_debug = {
        "goal": goal,
        "checkpoints_block": checkpoints_block,
        "history_block": history_block,
        "knowledge_hint": knowledge_hint,
        "knowledge_body": knowledge_body,
        "doc_context": doc_context,
        "session_json": session_json,
        "accounts_json": accounts_json,
        "memory_block": memory_block,
        "success_criteria": success_criteria,
        "device_brief": run_context.to_prompt_brief(),
        "target_package": str(getattr(run_context, "target_package", "") or ""),
        "capability_menu": menu,
        "tools": list(tool_payload.get("tools") or []),
        "tool_choice": tool_payload.get("tool_choice") or "",
        "image": {"width": width, "height": height, "mime": image_mime, "note": "image_base64 omitted"},
    }
    raw, meta = _chat(
        job="agent-decide",
        provider=provider, messages=messages,
        job_meta=job_meta,
        temperature=float(call.get("temperature", 0.1)),
        max_tokens=int(call.get("max_tokens", 2048)),
        timeout_sec=_clamp_to_case_deadline(run_context, int(call.get("timeout_sec", timeout_sec))),
        deadline_monotonic=_case_model_deadline(run_context),
        json_mode=bool(call.get("json_mode", False)),
        extra_payload=tool_payload or None,
        allow_tools_downgrade=False,
        require_tool_calls=bool(call.get("require_tool_calls", True)),
    )
    if raw is None:
        err = str(meta.get("error") or "").strip() or "LLM 返回空/解析失败"
        SLog.w(TAG, f"decide_next_action LLM failed err={err!r}")
        return AgentDecision(
            status="give_up",
            thought=err[:200],
            raw_llm={"llm_input": llm_input_debug, "llm_output": None, "meta": meta},
            parse_warnings=["llm failed"],
        )

    decision = _parse_agent_decision(raw, width, height)
    allow_ids = {str(c.get("id") or "") for c in menu}
    allow_ids.add("human_input_text")
    if decision.action and str(decision.action.capability_id or "") not in allow_ids:
        cid = decision.action.capability_id
        decision.parse_warnings.append(f"capability_id={cid!r} 不在菜单，已丢弃")
        decision.action = None
    decision.raw_llm = {"llm_input": llm_input_debug, "llm_output": raw, "meta": meta}
    return decision
def _parse_inspect_session_raw(
    raw: dict[str, Any],
    *,
    width: int = 1080,
    height: int = 1920,
) -> dict[str, Any]:
    from mino_nexus.navigation.geometry.nav_screen_layout import normalize_vision_layout

    from mino_nexus.resources.accounts.session_match import normalize_device_session

    session = normalize_device_session(raw.get("session") or "")
    identity = str(raw.get("identity") or "unknown").strip().lower()
    if identity not in {"match", "mismatch", "unknown"}:
        identity = "unknown"
    nxt = str(raw.get("next") or "keep").strip().lower()
    if nxt not in {"keep", "logout", "login", "switch", "human"}:
        nxt = "keep"
    probe = raw.get("probe")
    if isinstance(probe, str):
        probe = probe.strip().lower() in {"true", "1", "yes"}
    seen = str(raw.get("seen") or "").strip()[:240]
    reason = str(raw.get("reason") or "").strip()[:240] or "（未说明）"
    raw_layout = raw.get("screen_layout")
    screen_layout = (
        normalize_vision_layout(raw_layout, screen_w=width, screen_h=height)
        if isinstance(raw_layout, dict) and raw_layout
        else {}
    )
    raw_vlm = raw.get("vlm_hierarchy")
    vlm_hierarchy: dict[str, Any] = {}
    if isinstance(raw_vlm, dict) and raw_vlm:
        nodes = raw_vlm.get("nodes")
        if isinstance(nodes, list):
            vlm_hierarchy = {
                "hierarchy_format": str(raw_vlm.get("hierarchy_format") or "accessibility_json"),
                "degraded_scout": bool(raw_vlm.get("degraded_scout")),
                "nodes": [n for n in nodes if isinstance(n, dict)][:40],
            }
            if str(raw_vlm.get("page_summary") or "").strip():
                vlm_hierarchy["page_summary"] = str(raw_vlm.get("page_summary") or "").strip()
    return {
        "session": session,
        "identity": identity,
        "seen": seen,
        "probe": bool(probe),
        "next": nxt,
        "reason": reason,
        "screen_layout": screen_layout,
        "vlm_hierarchy": vlm_hierarchy,
        "ok": True,
    }
def inspect_session(
    *,
    required_session: str = "",
    knowledge_hint: str = "",
    accounts_brief: str = "",
    image_base64: str = "",
    image_mime: str = "image/png",
    screen_w: int = 0,
    screen_h: int = 0,
    provider_id: Optional[str] = None,
    timeout_sec: int = 60,
    run_context: Any = None,
) -> dict[str, Any]:
    from mino_nexus.navigation.login.evidence import normalize_observation, observation_ref
    observed_at = time.monotonic()
    evidence_ref = observation_ref(image_base64)
    width = int(screen_w or 0) or 1080
    height = int(screen_h or 0) or 1920
    empty = {
        "session": "unknown",
        "identity": "unknown",
        "seen": "",
        "probe": False,
        "next": "keep",
        "reason": "未观察",
        "ok": False,
    }
    if not image_base64:
        empty["reason"] = "无截图，跳过会话观察"
        return empty
    image_base64, image_mime = _llm_image(image_base64, image_mime)
    provider, gate = resolve_regression_provider(provider_id)
    if provider is None:
        empty["reason"] = f"未启用 AI：{gate.get('reason')}"
        return empty
    from mino_nexus.navigation.login.policy import configured_session_knowledge
    configured_knowledge = configured_session_knowledge(run_context)
    if configured_knowledge:
        knowledge_hint = str(knowledge_hint or "") + "\n" + configured_knowledge
    slots = assemble_inspect_session_slots(
        required_session=required_session,
        knowledge_hint=knowledge_hint,
        accounts_brief=accounts_brief,
        image_base64=image_base64,
        image_mime=image_mime,
    )
    try:
        messages, job_meta = render("inspect-session", slots)
    except JobRenderError as e:
        empty["reason"] = str(e)
        return empty
    call = job_meta.get("call") or {}
    last_err = "LLM 返回空/解析失败"
    attempts = 3
    for attempt in range(1, attempts + 1):
        deadline = _case_model_deadline(run_context)
        if deadline is not None and time.monotonic() >= deadline:
            empty.update(reason="登录观察超出用例截止时间", error_kind="case_deadline_exceeded")
            return empty
        raw, meta = _chat(
            job="inspect-session",
            provider=provider, messages=messages,
            job_meta=job_meta,
            temperature=float(call.get("temperature", 0.1)),
            max_tokens=int(call.get("max_tokens", 512)),
            timeout_sec=_clamp_to_case_deadline(run_context, int(call.get("timeout_sec", timeout_sec))),
            deadline_monotonic=deadline,
            json_mode=bool(call.get("json_mode", True)),
        )
        if deadline is not None and time.monotonic() >= deadline:
            empty.update(reason="登录观察结果迟到，未采纳登录结论", error_kind="case_deadline_exceeded")
            return empty
        if isinstance(raw, dict) and str(raw.get("session") or "").strip():
            row = _parse_inspect_session_raw(raw, width=width, height=height)
            row.update(authentication_evidence=raw.get("authentication_evidence"),
                       unauthentication_evidence=raw.get("unauthentication_evidence"),
                       identity_evidence=raw.get("identity_evidence"), observation_ref=evidence_ref,
                       observed_at_monotonic=observed_at)
            row = normalize_observation(row)
            if attempt > 1:
                SLog.i(TAG, f"inspect_session recovered on attempt {attempt}")
            return row
        last_err = str((meta or {}).get("error") or "").strip() or "LLM 返回空/解析失败"
        SLog.w(TAG, f"inspect_session attempt {attempt}/{attempts} failed err={last_err!r}")
        if attempt < attempts:
            time.sleep(0.4)
    empty["reason"] = last_err
    return empty
def _parse_inspect_env_raw(raw: dict[str, Any]) -> dict[str, Any]:
    from mino_nexus.runtime.env_names import canon_run_env

    env_raw = str(raw.get("env") or "").strip()
    env = canon_run_env(env_raw) or ("unknown" if env_raw.lower() == "unknown" or not env_raw else env_raw)
    if env not in ("dev", "test", "pre", "prod", "unknown"):
        env = "unknown"
    return {
        "env": env,
        "seen": str(raw.get("seen") or "").strip()[:200],
        "reason": str(raw.get("reason") or "").strip()[:240],
        "ok": True,
    }


def judge_widget_state(
    *,
    widget: str,
    candidate_states: list[str],
    image_base64: str,
    image_mime: str = "image/png",
    hint: str = "",
    provider_id: Optional[str] = None,
    timeout_sec: int = 30,
) -> dict[str, Any]:
    from mino_nexus.ai.job_slots import assemble_widget_state_slots

    empty = {"state": "", "confidence": 0.0, "reason": "", "ok": False}
    wanted = [str(s).strip() for s in (candidate_states or []) if str(s).strip()]
    if not image_base64 or not wanted:
        empty["reason"] = "无截图或无候选态"
        return empty
    image_base64, image_mime = _llm_image(image_base64, image_mime)
    provider, gate = resolve_regression_provider(provider_id)
    if provider is None:
        empty["reason"] = f"未启用 AI：{gate.get('reason')}"
        return empty
    slots = assemble_widget_state_slots(
        widget=widget,
        candidate_states=wanted,
        hint=hint,
        image_base64=image_base64,
        image_mime=image_mime,
    )
    try:
        messages, job_meta = render("nav-widget-state", slots)
    except JobRenderError as e:
        empty["reason"] = str(e)
        return empty
    call = job_meta.get("call") or {}
    raw, meta = _chat(
        job="nav-widget-state",
        provider=provider, messages=messages,
        job_meta=job_meta,
        temperature=float(call.get("temperature", 0.0)),
        max_tokens=int(call.get("max_tokens", 200)),
        timeout_sec=int(call.get("timeout_sec", timeout_sec)),
        json_mode=bool(call.get("json_mode", True)),
    )
    if not isinstance(raw, dict):
        empty["reason"] = str((meta or {}).get("error") or "").strip() or "LLM 返回空/解析失败"
        return empty
    state = str(raw.get("state") or "").strip()
    if state not in wanted:
        empty["reason"] = f"模型给的 {state!r} 不在候选态里"
        return empty
    try:
        conf = max(0.0, min(1.0, float(raw.get("confidence") or 0.0)))
    except (TypeError, ValueError):
        conf = 0.0
    return {
        "state": state,
        "confidence": conf,
        "reason": str(raw.get("reason") or "").strip()[:200],
        "ok": True,
    }
