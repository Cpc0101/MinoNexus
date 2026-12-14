from __future__ import annotations

from typing import Any

from mino_nexus.records.eventlog import store as session_store


def resolve_session_id(run_id: str, *, case_id: str = "") -> str:
    return session_store.resolve_session_id(run_id, case_id=case_id)


def _is_valid_thumb(thumb: str) -> bool:
    s = str(thumb or "").strip()
    if not s:
        return False
    if "(+" in s:
        return False
    if s.startswith("/static/"):
        return True
    raw = s.split(",", 1)[-1] if s.startswith("data:") else s
    return len(raw) >= 64


from mino_nexus.contract.execution_event import is_action, is_failure, normalize  # noqa: E402


def _normalize_thumb(thumb: str) -> str:
    s = str(thumb or "").strip()
    if not _is_valid_thumb(s):
        return ""
    if s.startswith("data:"):
        return s.split(",", 1)[-1]
    return s


def _observe_thumbs_by_turn(events: list[dict[str, Any]]) -> dict[int, str]:
    out: dict[int, str] = {}
    for row in events:
        if str(row.get("type") or "") != "observe/screen":
            continue
        turn = int(row.get("turn") or 0)
        if turn <= 0:
            continue
        thumb = _normalize_thumb(str((row.get("payload") or {}).get("thumb") or ""))
        if thumb:
            out[turn] = thumb
    return out


def _resolve_event_thumb(
    payload: dict[str, Any],
    *,
    turn: int,
    observe_thumbs: dict[int, str],
) -> None:
    thumb = _normalize_thumb(str(payload.get("thumb") or ""))
    if not thumb and turn > 0:
        thumb = observe_thumbs.get(turn) or ""
    if thumb:
        payload["thumb"] = thumb
    elif payload.get("thumb"):
        payload["thumb"] = ""


def merge_engine_thumbs(
    engine_steps: list[dict[str, Any]] | None,
    ui_events: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    steps = [dict(x) for x in (engine_steps or []) if isinstance(x, dict)]
    if not steps:
        return steps
    by_seq: dict[int, str] = {}
    for ev in ui_events or []:
        if not isinstance(ev, dict):
            continue
        thumb = _normalize_thumb(str(ev.get("thumb") or ""))
        if not thumb:
            continue
        step = ev.get("step")
        if isinstance(step, int) and step > 0:
            by_seq.setdefault(step, thumb)
    if not by_seq:
        for row in steps:
            row["thumb"] = _normalize_thumb(str(row.get("thumb") or ""))
        return steps
    for row in steps:
        existing = _normalize_thumb(str(row.get("thumb") or ""))
        seq = row.get("seq")
        if existing:
            row["thumb"] = existing
        elif isinstance(seq, int) and seq in by_seq:
            row["thumb"] = by_seq[seq]
        else:
            row["thumb"] = ""
    return steps


def _turn_sidecars(
    events: list[dict[str, Any]],
) -> tuple[dict[int, str], dict[int, dict], dict[int, dict], list[dict[str, Any]]]:
    dispatch: dict[int, str] = {}
    slots: dict[int, dict[str, Any]] = {}
    menus: dict[int, dict[str, Any]] = {}
    inspections: list[dict[str, Any]] = []
    for row in events:
        typ = str(row.get("type") or "")
        turn = int(row.get("turn") or 0)
        payload = dict(row.get("payload") or {})
        if typ == "llm/response" and turn:
            did = str(payload.get("dispatch_id") or "").strip()
            if did:
                dispatch[turn] = did
        elif typ == "context/slots" and turn:
            body = payload.get("slots") if isinstance(payload.get("slots"), dict) else payload
            slots[turn] = dict(body or {})
        elif typ == "context/menu" and turn:
            menus[turn] = dict(payload or {})
        elif typ == "inspection/done":
            inspections.append({
                "turn": turn,
                "seq": row.get("seq"),
                "ts": row.get("ts") or "",
                **payload,
            })
    return dispatch, slots, menus, inspections


def _exec_mode_by_turn(events: list[dict[str, Any]]) -> dict[int, str]:
    out: dict[int, str] = {}
    for row in events:
        typ = str(row.get("type") or "")
        turn = int(row.get("turn") or 0)
        payload = dict(row.get("payload") or {})
        mode = str(payload.get("exec_mode") or "")
        if typ == "exec/replay":
            mode = "replay"
        elif typ == "exec/heal_skip":
            mode = "heal_skip"
        elif typ in ("exec/interrupt", "interrupt/push"):
            mode = "interrupt"
        elif typ == "binding_cache/hit":
            mode = mode or "replay"
        if turn > 0 and mode:
            out[turn] = mode
    return out


def _enrich_ui_event(
    payload: dict[str, Any],
    *,
    turn: int,
    dispatch: dict[int, str],
    slots: dict[int, dict[str, Any]],
    menus: dict[int, dict[str, Any]],
    inspections: list[dict[str, Any]],
    exec_mode: str = "",
) -> dict[str, Any]:
    out = dict(payload or {})
    if turn <= 0:
        return out
    did = dispatch.get(turn)
    if did and not out.get("dispatch_id"):
        out["dispatch_id"] = did
    slot_row = slots.get(turn)
    if slot_row and not out.get("context_slots"):
        out["context_slots"] = slot_row
    menu_row = menus.get(turn)
    if menu_row and not out.get("context_menu"):
        out["context_menu"] = menu_row
        out["menu_flags"] = _menu_flags(menu_row)
    turn_inspections = [x for x in inspections if int(x.get("turn") or 0) == turn]
    if turn_inspections and not out.get("inspections"):
        out["inspections"] = turn_inspections
    if exec_mode and not out.get("exec_mode"):
        out["exec_mode"] = exec_mode
    return out


def _menu_flags(menu: dict[str, Any] | None) -> dict[str, Any]:
    payload = dict(menu or {})
    cap_ids = [str(c) for c in (payload.get("cap_ids") or []) if c]
    tool_kinds = [str(k) for k in (payload.get("tool_kinds") or []) if k]
    recovery_caps = [c for c in cap_ids if c.startswith("recover_") or c == "run_flow_block"]
    return {
        "cap_ids": cap_ids,
        "tool_kinds": tool_kinds,
        "menu_count": len(cap_ids),
        "recovery_in_menu": bool(recovery_caps) or "recovery" in tool_kinds,
        "recovery_caps": recovery_caps,
        "ask_human_in_menu": "signal_ask_human" in cap_ids,
    }


def _turn_bucket(turns: dict[int, dict[str, Any]], turn: int) -> dict[str, Any]:
    n = int(turn or 0)
    if n not in turns:
        turns[n] = {
            "turn": n,
            "phase": "",
            "ts_start": "",
            "menu": None,
            "menu_flags": None,
            "slots": None,
            "llm_calls": [],
            "decisions": [],
            "guards": [],
            "recovery": [],
            "interrupt": [],
            "binding_cache": [],
            "exec_mode": "",
            "inspections": [],
            "tools": [],
            "turn_end": None,
            "think": None,
            "stream": [],
            "trace": None,
        }
    return turns[n]


def project_turns(session_id: str) -> dict[str, Any] | None:
    sid = str(session_id or "").strip()
    if not sid:
        return None
    meta = session_store.get_meta(sid)
    events = session_store.read_events(sid, limit=2000)
    if meta is None and not events:
        return None

    turns: dict[int, dict[str, Any]] = {}
    pending_llm: dict[int, dict[str, Any]] = {}

    for row in events:
        typ = str(row.get("type") or "")
        turn = int(row.get("turn") or 0)
        phase = str(row.get("phase") or "")
        payload = dict(row.get("payload") or {})
        ts = str(row.get("ts") or "")

        if typ == "inspection/done" and turn <= 0:
            bucket = _turn_bucket(turns, 0)
            bucket["inspections"].append({"ts": ts, **payload})
            continue

        if turn <= 0 and typ not in ("session/start", "session/end"):
            if typ in ("recovery/match", "tool/call", "tool/result", "node/enter", "node/leave",
                       "script/call", "script/note", "script/error", "script/pretest", "script/posttest", "script/run"):
                bucket = _turn_bucket(turns, 0)
            else:
                continue
        else:
            bucket = _turn_bucket(turns, turn)

        if phase and not bucket.get("phase"):
            bucket["phase"] = phase
        if ts and not bucket.get("ts_start"):
            bucket["ts_start"] = ts

        if typ == "turn/start":
            bucket["history_lines"] = payload.get("history_lines") or []
            bucket["cursor_phase"] = payload.get("cursor_phase") or phase
        elif typ == "context/menu":
            bucket["menu"] = payload
            bucket["menu_flags"] = _menu_flags(payload)
        elif typ == "context/slots":
            body = payload.get("slots") if isinstance(payload.get("slots"), dict) else payload
            bucket["slots"] = dict(body or {})
        elif typ == "context/trace":
            bucket["trace"] = dict(payload or {})
        elif typ == "llm/request":
            pending_llm[turn] = {
                "job_id": payload.get("job_id") or "",
                "messages": payload.get("messages") or [],
                "ts": ts,
            }
        elif typ == "llm/response":
            item = {
                "job": payload.get("job") or "",
                "dispatch_id": payload.get("dispatch_id") or "",
                "model": payload.get("model") or "",
                "status": payload.get("status") or "",
                "elapsed_ms": payload.get("elapsed_ms") or 0,
                "total_tokens": payload.get("total_tokens") or 0,
                "error": payload.get("error") or "",
                "output_hash": payload.get("output_hash") or "",
                "ts": ts,
            }
            req = pending_llm.pop(turn, None)
            if req and req.get("job_id") == item.get("job"):
                item["request"] = req
            bucket["llm_calls"].append(item)
        elif typ in ("decision/ask_human", "decision/give_up"):
            bucket["decisions"].append({"type": typ, "ts": ts, **payload})
        elif typ == "guard/block":
            bucket["guards"].append({"ts": ts, **payload})
        elif typ == "recovery/match":
            bucket["recovery"].append({"ts": ts, **payload})
        elif typ.startswith("interrupt/"):
            bucket["interrupt"].append({"type": typ, "ts": ts, **payload})
            if typ == "interrupt/push":
                bucket["exec_mode"] = "interrupt"
        elif typ.startswith("binding_cache/") or typ in ("exec/replay", "exec/heal_skip", "exec/interrupt"):
            bucket["binding_cache"].append({"type": typ, "ts": ts, **payload})
            if typ == "exec/replay" or typ == "binding_cache/hit":
                bucket["exec_mode"] = bucket.get("exec_mode") or "replay"
            elif typ == "exec/heal_skip":
                bucket["exec_mode"] = "heal_skip"
            elif typ == "exec/interrupt":
                bucket["exec_mode"] = "interrupt"
        elif typ == "exec/vision" and payload.get("exec_mode"):
            bucket["exec_mode"] = str(payload.get("exec_mode") or "")
        elif typ == "inspection/done":
            bucket["inspections"].append({"ts": ts, **payload})
        elif typ == "turn/end":
            bucket["turn_end"] = {"ts": ts, **payload}
        elif typ == "tool/call":
            bucket["tools"].append({"kind": "call", "ts": ts, **payload})
        elif typ == "tool/result":
            bucket["tools"].append({"kind": "result", "ts": ts, **payload})
        elif typ == "node/enter":
            role = str(payload.get("role") or "")
            if role == "check":
                bucket["expected"] = str(payload.get("expected") or payload.get("text") or "")
            else:
                bucket["instruction"] = str(payload.get("instruction") or payload.get("text") or "")
            bucket["case_step"] = int(payload.get("n") or turn or 0)
        elif typ == "script/error":
            bucket["script_error"] = {"ts": ts, **payload}
        elif typ in ("script/call", "script/note", "script/pretest", "script/posttest", "script/run", "node/leave"):
            bucket.setdefault("script_calls", []).append({"type": typ, "ts": ts, **payload})
        elif typ == "stream/emit":
            phase_name = str(payload.get("phase") or "")
            slim = {
                "phase": phase_name,
                "ts": ts,
                "thought": payload.get("thought") or "",
                "step_text": payload.get("step_text") or "",
                "status": payload.get("status") or "",
                "capability_id": payload.get("capability_id") or "",
                "dispatch_id": payload.get("dispatch_id") or "",
                "summary": payload.get("summary") or "",
                "line": payload.get("line") or 0,
                "script_source": payload.get("script_source") or "",
            }
            if slim["step_text"] and not bucket.get("instruction"):
                bucket["instruction"] = str(slim["step_text"])
            bucket["stream"].append(slim)
            if phase_name == "think" and not bucket.get("think"):
                bucket["think"] = slim
        elif typ == "phase/change":
            bucket.setdefault("phase_changes", []).append({"ts": ts, **payload})

    ordered = [turns[k] for k in sorted(turns.keys())]
    for row in ordered:
        te = row.get("turn_end") or {}
        row["outcome_cap"] = te.get("decision_cap") or ""
        row["outcome_status"] = te.get("decision_status") or ""
        if not row.get("think") and row.get("stream"):
            for s in row["stream"]:
                if s.get("phase") == "think":
                    row["think"] = s
                    break

    start = next((e for e in events if e.get("type") == "session/start"), None)
    end = next((e for e in reversed(events) if e.get("type") == "session/end"), None)
    return {
        "session_id": sid,
        "meta": meta,
        "turns": ordered,
        "turn_count": len(ordered),
        "source": "session_log",
        "goal": str((start or {}).get("payload", {}).get("goal") or ""),
        "overall": (end or {}).get("payload", {}).get("status") or (meta or {}).get("status") or "",
        "summary": (end or {}).get("payload", {}).get("summary") or (meta or {}).get("summary") or "",
    }


def _ui_status_from_raw(status: str) -> str:
    raw = str(status or "").strip().lower()
    if raw in ("pass", "passed", "ok", "success", "done"):
        return "pass"
    if raw in ("skip", "skipped", "guard_skip"):
        return "skip"
    if raw in ("retry", "retried"):
        return "retry"
    if raw in ("fail", "failed", "give_up", "declined", "error", "blocked"):
        return "fail"
    return "pending"


def _stamp_ui_status(events: list[dict[str, Any]]) -> None:
    counts: dict[str, int] = {}
    for row in events:
        sid = str(row.get("step_id") or row.get("milestone_id") or "").strip()
        if sid:
            counts[sid] = counts.get(sid, 0) + 1
    for row in events:
        sid = str(row.get("step_id") or row.get("milestone_id") or "").strip()
        if sid and counts.get(sid, 0) > 1:
            row["ui_status"] = "retry"
        elif not row.get("ui_status"):
            row["ui_status"] = _ui_status_from_raw(str(row.get("status") or ""))


def project_trajectory(session_id: str) -> dict[str, Any] | None:
    sid = resolve_session_id(session_id)
    if not sid:
        return None
    meta = session_store.get_meta(sid)
    events = session_store.read_events(sid, limit=2000)
    if meta is None and not events:
        return None

    dispatch, slots_by_turn, menus_by_turn, inspections = _turn_sidecars(events)
    observe_thumbs = _observe_thumbs_by_turn(events)
    exec_modes = _exec_mode_by_turn(events)
    stream_rows = [e for e in events if e.get("type") == "stream/emit"]
    start = next((e for e in events if e.get("type") == "session/start"), None)
    end = next((e for e in reversed(events) if e.get("type") == "session/end"), None)

    case_id = (meta or {}).get("case_id") or (start or {}).get("payload", {}).get("case_id") or ""
    goal = str((start or {}).get("payload", {}).get("goal") or "")
    skill_id = ""
    view_id = ""
    slots: dict[str, Any] = {}

    ui_events: list[dict[str, Any]] = []
    turn_elapsed = _turn_elapsed_ms(events)
    if stream_rows:
        for row in stream_rows:
            payload = dict(row.get("payload") or {})
            if str(payload.get("phase") or "") == "result":
                step = int(payload.get("step") or row.get("turn") or 0)
                stamped = turn_elapsed.get(step)
                if stamped:
                    payload["elapsed_ms"] = stamped
            turn = int(payload.get("step") or row.get("turn") or 0)
            payload = _enrich_ui_event(
                payload,
                turn=turn,
                dispatch=dispatch,
                slots=slots_by_turn,
                menus=menus_by_turn,
                inspections=inspections,
                exec_mode=exec_modes.get(turn) or "",
            )
            _resolve_event_thumb(payload, turn=turn, observe_thumbs=observe_thumbs)
            if payload.get("goal") and not goal:
                goal = str(payload.get("goal") or "")
            if payload.get("skill_id"):
                skill_id = str(payload.get("skill_id") or "")
            if payload.get("view_id"):
                view_id = str(payload.get("view_id") or "")
            if isinstance(payload.get("slots"), dict):
                slots = payload.get("slots") or slots
            ui_events.append(payload)
    else:
        ui_events = _structured_to_ui(
            events,
            dispatch=dispatch,
            slots_by_turn=slots_by_turn,
            menus_by_turn=menus_by_turn,
            inspections=inspections,
            exec_modes=exec_modes,
        )

    status = (end or {}).get("payload", {}).get("status") or (meta or {}).get("status") or ""
    summary = (end or {}).get("payload", {}).get("summary") or (meta or {}).get("summary") or ""
    finished = status not in ("", "running")

    ui_events = _merge_resource_transition_events(events, ui_events)
    ui_events = _enrich_stream_outcomes(events, ui_events)
    _stamp_ui_status(ui_events)

    return {
        "run_id": sid,
        "session_id": sid,
        "case_id": case_id,
        "goal": goal,
        "events": ui_events,
        "overall": status,
        "summary": summary,
        "finished": finished,
        "skill_id": skill_id,
        "view_id": view_id,
        "slots": slots,
        "event_count": len(events),
        "source": "session_log",
        "llm_calls": project_llm_calls(sid),
        "exec_metrics": _exec_metrics(events),
        "inspections": [
            dict(row.get("payload") or {})
            for row in events
            if str(row.get("type") or "") == "inspection/done"
        ],
    }


def _exec_metrics(events: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {
        "vision_plan": 0,
        "vision_exec": 0,
        "replay": 0,
        "heal_skip": 0,
        "interrupt_push": 0,
        "interrupt_pop": 0,
        "promote_hint": 0,
        "cache_hit": 0,
        "cache_miss": 0,
        "cache_skip_write": 0,
        "cache_write": 0,
        "plan_append_rejected": 0,
    }
    for row in events:
        typ = str(row.get("type") or "")
        if typ == "plan/vision":
            counts["vision_plan"] += 1
        elif typ == "exec/vision":
            counts["vision_exec"] += 1
        elif typ == "exec/replay":
            counts["replay"] += 1
        elif typ == "exec/heal_skip":
            counts["heal_skip"] += 1
        elif typ == "interrupt/push":
            counts["interrupt_push"] += 1
        elif typ == "interrupt/pop":
            counts["interrupt_pop"] += 1
        elif typ == "interrupt/promote_hint":
            counts["promote_hint"] += 1
        elif typ == "binding_cache/hit":
            counts["cache_hit"] += 1
        elif typ == "binding_cache/miss":
            counts["cache_miss"] += 1
        elif typ == "binding_cache/skip_write":
            counts["cache_skip_write"] += 1
        elif typ == "binding_cache/write":
            counts["cache_write"] += 1
        elif typ == "plan_append/rejected":
            counts["plan_append_rejected"] += 1
    return counts


def _parse_event_ts(ts: str) -> float | None:
    text = str(ts or "").strip()
    if not text:
        return None
    try:
        from datetime import datetime

        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _turn_elapsed_ms(events: list[dict[str, Any]]) -> dict[int, int]:
    start: dict[int, float] = {}
    end: dict[int, float] = {}
    for row in events:
        turn = int(row.get("turn") or 0)
        if turn <= 0:
            continue
        ts = _parse_event_ts(str(row.get("ts") or ""))
        if ts is None:
            continue
        typ = str(row.get("type") or "")
        if typ == "turn/start":
            start.setdefault(turn, ts)
        elif typ == "stream/emit":
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            if str(payload.get("phase") or "") == "result":
                end[turn] = ts
        elif typ == "turn/end" and turn not in end:
            end[turn] = ts
    out: dict[int, int] = {}
    for turn, t1 in end.items():
        t0 = start.get(turn)
        if t0 is None or t1 < t0:
            continue
        out[turn] = max(1, int((t1 - t0) * 1000))
    return out


def _resource_transition_summary(payload: dict[str, Any]) -> str:
    tid = str(payload.get("trigger_id") or "").strip()
    src = str(payload.get("source") or "").strip()
    cap = str(payload.get("cap_id") or "").strip()
    parts = [f"资源转移 · {tid}" if tid else "资源转移"]
    if src:
        parts.append(f"来源 {src}")
    if cap:
        parts.append(f"cap {cap}")
    rules = payload.get("rule_ids")
    if isinstance(rules, list) and rules:
        parts.append(f"规则 {', '.join(str(x) for x in rules[:3])}")
    return " · ".join(parts)


def _enrich_stream_outcomes(
    events: list[dict[str, Any]],
    ui_events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    turn_ends: dict[int, dict[str, Any]] = {}
    guard_turns: set[int] = set()
    device_turns: set[int] = set()
    for row in events:
        typ = str(row.get("type") or "")
        turn = int(row.get("turn") or 0)
        if turn <= 0:
            continue
        if typ == "turn/end":
            turn_ends[turn] = dict(row.get("payload") or {})
        elif typ == "guard/block":
            guard_turns.add(turn)
        elif typ == "tool/call":
            device_turns.add(turn)
    out: list[dict[str, Any]] = []
    for ev in ui_events:
        row = dict(ev)
        step = int(row.get("step") or 0)
        if step > 0:
            te = turn_ends.get(step) or {}
            if te.get("decision_cap") and not row.get("decision_cap"):
                row["decision_cap"] = te.get("decision_cap")
            if te.get("decision_status") and not row.get("decision_status"):
                row["decision_status"] = te.get("decision_status")
            if row.get("phase") == "result":
                st = str(row.get("status") or row.get("result_status") or "")
                row.setdefault("result_status", st)
                if step in guard_turns and step not in device_turns:
                    row.setdefault("device_dispatched", False)
                    row.setdefault("execution_kind", "guard_skip")
                elif step in device_turns:
                    row.setdefault("device_dispatched", True)
                    row.setdefault("execution_kind", "device")
        out.append(row)
    return out


def _merge_resource_transition_events(
    events: list[dict[str, Any]],
    ui_events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    pins: list[tuple[float, int, dict[str, Any]]] = []
    max_step = 0
    for i, ev in enumerate(ui_events):
        step = int(ev.get("step") or 0)
        if step > max_step:
            max_step = step
        pins.append((float(step), i, ev))
    slot = 0
    for row in events:
        if str(row.get("type") or "") != "resource/transition":
            continue
        payload = dict(row.get("payload") or {})
        turn = int(row.get("turn") or 0)
        seq = int(row.get("seq") or 0)
        step = turn if turn > 0 else max_step
        slot += 1
        pins.append(
            (
                float(step) + 0.001 * slot,
                10_000 + seq,
                {
                    "phase": "resource",
                    "step": step if step > 0 else max_step + slot,
                    "capability_id": "resource_transition",
                    "status": "pass",
                    "result_status": "pass",
                    "summary": _resource_transition_summary(payload),
                    "resource_transition": payload,
                    "event_seq": seq,
                },
            )
        )
    pins.sort(key=lambda t: (t[0], t[1]))
    return [t[2] for t in pins]


def _ext_to_ui(typ: str, payload: dict[str, Any], *, turn: int, phase: str, status: str = "") -> dict[str, Any]:
    kind = typ.split("/", 1)[1]
    label = " ".join(str(payload.get(k)) for k in ("action", "target") if payload.get(k))
    summary = str(payload.get("note") or payload.get("result") or label or kind)
    base: dict[str, Any] = {
        "phase": "step" if kind in ("action", "phase_start") else "result",
        "step": int(payload.get("case_step") or 0),
        "loop_phase": str(payload.get("phase") or phase),
        "capability_id": f"ext.{payload.get('action') or kind}",
        "summary": summary[:300],
        "source": "external_agent",
        "ext_kind": kind,
        "status": status,
        "duration_ms": payload.get("duration_ms"),
    }
    if payload.get("error"):
        base["error"] = payload["error"]
    ref = str(payload.get("screenshot_ref") or "")
    if ref:
        base["thumb"] = _normalize_thumb(ref)
    return base


def _structured_to_ui(
    events: list[dict[str, Any]],
    *,
    dispatch: dict[int, str] | None = None,
    slots_by_turn: dict[int, dict[str, Any]] | None = None,
    menus_by_turn: dict[int, dict[str, Any]] | None = None,
    inspections: list[dict[str, Any]] | None = None,
    exec_modes: dict[int, str] | None = None,
) -> list[dict[str, Any]]:
    dispatch = dispatch or {}
    slots_by_turn = slots_by_turn or {}
    menus_by_turn = menus_by_turn or {}
    inspections = inspections or []
    exec_modes = exec_modes or {}
    out: list[dict[str, Any]] = []
    for row in events:
        typ = str(row.get("type") or "")
        payload = dict(row.get("payload") or {})
        turn = int(row.get("turn") or 0)
        phase = str(row.get("phase") or "")
        base: dict[str, Any] | None = None
        if typ == "turn/start":
            base = {"phase": "think", "step": turn, "loop_phase": phase, "thought": "turn start"}
        elif typ == "observe/screen":
            base = {
                "phase": "observe",
                "step": turn,
                "loop_phase": phase,
                "thumb": _normalize_thumb(
                    str(payload.get("thumb") or payload.get("thumb_ref") or "")
                ),
            }
        elif typ == "tool/call":
            base = {
                "phase": "step",
                "step": turn,
                "loop_phase": phase,
                "capability_id": payload.get("capability_id") or "",
                "action": payload,
            }
        elif typ == "tool/result":
            base = {
                "phase": "result",
                "step": turn,
                "loop_phase": phase,
                "capability_id": payload.get("capability_id") or "",
                "status": payload.get("status") or "",
                "summary": payload.get("summary") or "",
            }
        elif typ == "node/enter":
            shown = str(payload.get("text") or payload.get("instruction") or "")
            base = {
                "phase": "step",
                "step": int(payload.get("n") or turn or 0),
                "role": payload.get("role") or "",
                "step_text": shown,
                "thought": shown,
                "summary": shown,
                "capability_id": "script." + str(payload.get("role") or "do"),
                "source": "case_script",
            }
        elif typ in ("script/call", "script/note"):
            shown = str(payload.get("text") or payload.get("instruction") or "")
            base = {
                "phase": "result",
                "step": int(payload.get("case_step") or turn or 0),
                "role": payload.get("role") or "",
                "step_text": shown,
                "thought": shown,
                "capability_id": payload.get("name") or "",
                "status": payload.get("status") or "",
                "summary": payload.get("summary") or "",
                "source": "case_script",
            }
        elif typ == "script/error":
            base = {
                "phase": "result",
                "step": int(payload.get("n") or turn or 0),
                "step_text": payload.get("instruction") or "",
                "thought": payload.get("instruction") or payload.get("phase") or "",
                "status": "fail",
                "summary": payload.get("message") or "",
                "line": payload.get("line") or 0,
                "script_source": payload.get("source") or "",
                "exc_type": payload.get("exc_type") or "",
                "source": "case_script",
            }
        elif typ == "llm/response":
            base = {
                "phase": "think",
                "step": turn,
                "loop_phase": phase,
                "thought": payload.get("tool_name") or payload.get("job") or "llm",
                "dispatch_id": payload.get("dispatch_id") or "",
            }
        elif typ == "resource/transition":
            base = {
                "phase": "resource",
                "step": turn if turn > 0 else 0,
                "loop_phase": phase,
                "capability_id": "resource_transition",
                "status": "pass",
                "result_status": "pass",
                "summary": _resource_transition_summary(payload),
                "resource_transition": payload,
            }
        elif typ.startswith("ext/") and typ not in ("ext/begin",):
            base = _ext_to_ui(typ, payload, turn=turn, phase=phase, status=(normalize(row) or {}).get("status", ""))
        if base is not None:
            out.append(_enrich_ui_event(
                base,
                turn=turn,
                dispatch=dispatch,
                slots=slots_by_turn,
                menus=menus_by_turn,
                inspections=inspections,
                exec_mode=exec_modes.get(turn) or "",
            ))
    if events and str(events[-1].get("type") or "") == "session/end":
        end_payload = dict(events[-1].get("payload") or {})
        out.append({
            "phase": "done",
            "status": end_payload.get("status") or "",
            "summary": end_payload.get("summary") or "",
        })
    return out


def project_llm_calls(session_id: str) -> list[dict[str, Any]]:
    sid = str(session_id or "").strip()
    if not sid:
        return []
    rows = session_store.read_events(sid, limit=2000)
    out: list[dict[str, Any]] = []
    pending: dict[str, Any] | None = None
    for row in rows:
        typ = str(row.get("type") or "")
        payload = dict(row.get("payload") or {})
        if typ == "llm/request":
            pending = {
                "turn": row.get("turn"),
                "phase": row.get("phase") or "",
                "job_id": payload.get("job_id") or "",
                "messages": payload.get("messages") or [],
                "ts": row.get("ts") or "",
            }
        elif typ == "llm/response":
            item = {
                "turn": row.get("turn"),
                "phase": row.get("phase") or "",
                "dispatch_id": payload.get("dispatch_id") or "",
                "job": payload.get("job") or "",
                "model": payload.get("model") or "",
                "status": payload.get("status") or "",
                "elapsed_ms": payload.get("elapsed_ms") or 0,
                "total_tokens": payload.get("total_tokens") or 0,
                "error": payload.get("error") or "",
                "ts": row.get("ts") or "",
            }
            if pending and pending.get("job_id") == item.get("job"):
                item["request"] = pending
            out.append(item)
            pending = None
    return out


def project_metrics(session_id: str) -> dict[str, Any]:
    sid = str(session_id or "").strip()
    meta = session_store.get_meta(sid) or {}
    events = session_store.read_events(sid, limit=2000)
    llm_rows = [e for e in events if e.get("type") == "llm/response"]
    tool_calls = [e for e in events if e.get("type") == "tool/call" or is_action(e)]
    tool_results = [e for e in events if e.get("type") == "tool/result"]
    ext_failures = sum(1 for e in events if str(e.get("type") or "").startswith("ext/") and is_failure(e))
    recovery = [e for e in events if e.get("type") == "recovery/match"]
    guards = [e for e in events if e.get("type") == "guard/block"]
    inspection_rows = [e for e in events if e.get("type") == "inspection/done"]
    tokens = sum(int((e.get("payload") or {}).get("total_tokens") or 0) for e in llm_rows)
    failed_tools = sum(
        1
        for e in tool_results
        if str((e.get("payload") or {}).get("status") or "").lower() in {"fail", "failed", "declined", "blocked"}
    ) + ext_failures
    end = next((e for e in reversed(events) if e.get("type") == "session/end"), None)
    task_status = (end or {}).get("payload", {}).get("status") or meta.get("status") or ""
    return {
        "session_id": sid,
        "task_success": task_status == "pass",
        "status": task_status,
        "step_count": len(tool_calls),
        "llm_calls": len(llm_rows),
        "llm_tokens": tokens,
        "tool_calls": len(tool_calls),
        "tool_failures": failed_tools,
        "recovery_hits": len(recovery),
        "guard_blocks": len(guards),
        "inspection_count": len(inspection_rows),
        "event_count": len(events),
    }
