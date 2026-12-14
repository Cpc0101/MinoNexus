from __future__ import annotations

from typing import Any

EVENT_LOCALIZE = "nav/localize"
EVENT_EDGE_ATTEMPT = "nav/edge_attempt"
EVENT_GUARD_HIT = "nav/guard_hit"
EVENT_GUARD_MISS = "nav/guard_miss_candidate"
EVENT_STEP_EFFECT = "nav/step_effect"

_KEYS = (
    "turn_id",
    "run_id",
    "case_id",
    "state_id",
    "confidence",
    "edge_id",
    "guard_id",
    "strength",
    "action",
    "strong_text_consecutive_hits",
    "cap_id",
    "result",
    "hierarchy_stale",
    "observe_hierarchy",
)


def _emit(event: str, payload: dict[str, Any]) -> None:
    try:
        from mino_nexus.records.eventlog.writer import active_writer

        writer = active_writer()
        if writer is None:
            return
        row = {k: payload.get(k) for k in _KEYS}
        row.update({k: v for k, v in payload.items() if k not in _KEYS})
        writer.append(event, row)
    except Exception:  # noqa: BLE001
        pass


def localize(**payload: Any) -> None:
    _emit(EVENT_LOCALIZE, payload)


def edge_attempt(**payload: Any) -> None:
    _emit(EVENT_EDGE_ATTEMPT, payload)


def guard_hit(**payload: Any) -> None:
    _emit(EVENT_GUARD_HIT, payload)


def vlm_widget_state(**payload: Any) -> None:
    _emit("nav/vlm_widget_state", payload)


def step_effect(**payload: Any) -> None:
    _emit(EVENT_STEP_EFFECT, payload)


def guard_miss_candidate(**payload: Any) -> None:
    _emit(EVENT_GUARD_MISS, payload)


ANNOTATION_EVENT = "nav/annotation"

VERDICT_TRUE_POSITIVE = "true_positive"
VERDICT_FALSE_POSITIVE = "false_positive"
VERDICT_CONFIRMED_FN = "confirmed_fn"
VERDICT_NOT_FN = "not_fn"

VERDICTS = frozenset(
    {VERDICT_TRUE_POSITIVE, VERDICT_FALSE_POSITIVE, VERDICT_CONFIRMED_FN, VERDICT_NOT_FN}
)

_BLOCKING_ACTIONS = frozenset({"block", "stop"})


class AnnotationError(ValueError):
    pass


def annotate(
    session_id: str,
    *,
    target_seq: int,
    verdict: str,
    note: str = "",
    by: str = "",
) -> dict[str, Any]:
    from mino_nexus.records.eventlog import store as session_store

    sid = str(session_id or "").strip()
    v = str(verdict or "").strip()
    if v not in VERDICTS:
        raise AnnotationError(f"verdict 只能是 {sorted(VERDICTS)} 之一，收到 {verdict!r}")

    target = _event_at(sid, int(target_seq))
    if target is None:
        raise AnnotationError(f"session={sid} 里没有 seq={target_seq}")
    ttype = str(target.get("type") or "")
    if ttype == EVENT_GUARD_HIT and v not in (VERDICT_TRUE_POSITIVE, VERDICT_FALSE_POSITIVE):
        raise AnnotationError(f"{EVENT_GUARD_HIT} 只能标 true_positive / false_positive")
    if ttype == EVENT_GUARD_MISS and v not in (VERDICT_CONFIRMED_FN, VERDICT_NOT_FN):
        raise AnnotationError(f"{EVENT_GUARD_MISS} 只能标 confirmed_fn / not_fn")
    if ttype not in (EVENT_GUARD_HIT, EVENT_GUARD_MISS):
        raise AnnotationError(f"seq={target_seq} 是 {ttype}，不是可标注的 guard 事件")

    payload = {
        "target_seq": int(target_seq),
        "target_event": ttype,
        "verdict": v,
        "note": str(note or "")[:600],
        "by": str(by or ""),
        "guard_id": str((target.get("payload") or {}).get("guard_id") or ""),
    }
    session_store.append_event(
        session_id=sid,
        type=ANNOTATION_EVENT,
        payload=payload,
        turn=int(target.get("turn") or 0),
    )
    return payload


def _event_at(session_id: str, seq: int) -> dict[str, Any] | None:
    from mino_nexus.records.eventlog import store as session_store

    rows = session_store.read_events(session_id, from_seq=int(seq), limit=1)
    if not rows or int(rows[0].get("seq") or -1) != int(seq):
        return None
    return rows[0]


def _all_events(session_id: str) -> list[dict[str, Any]]:
    from mino_nexus.records.eventlog import store as session_store

    out: list[dict[str, Any]] = []
    cursor = 0
    while True:
        page = session_store.read_events(session_id, from_seq=cursor, limit=2000)
        if not page:
            break
        out.extend(page)
        cursor = int(page[-1].get("seq") or 0) + 1
        if len(page) < 2000:
            break
    return out


def _ratio(hit: int, total: int) -> float | None:
    return round(hit / total, 4) if total else None


def aggregate_session(session_id: str, events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    rows = events if events is not None else _all_events(session_id)

    localize = [e for e in rows if e.get("type") == EVENT_LOCALIZE]
    edges = [e for e in rows if e.get("type") == EVENT_EDGE_ATTEMPT]
    guard_hits = [e for e in rows if e.get("type") == EVENT_GUARD_HIT]
    guard_miss = [e for e in rows if e.get("type") == EVENT_GUARD_MISS]

    verdicts: dict[int, str] = {}
    for e in rows:
        if e.get("type") != ANNOTATION_EVENT:
            continue
        payload = e.get("payload") or {}
        verdicts[int(payload.get("target_seq") or -1)] = str(payload.get("verdict") or "")

    localized = [e for e in localize if str((e.get("payload") or {}).get("state_id") or "")]
    edge_pass = [e for e in edges if str((e.get("payload") or {}).get("result") or "") == "pass"]
    edge_fail = [e for e in edges if str((e.get("payload") or {}).get("result") or "") == "fail"]
    blocking = [
        e for e in guard_hits
        if str((e.get("payload") or {}).get("action") or "") in _BLOCKING_ACTIONS
    ]

    fp_rows = [e for e in blocking if int(e.get("seq") or -1) in verdicts]
    fp_bad = [e for e in fp_rows if verdicts[int(e["seq"])] == VERDICT_FALSE_POSITIVE]
    fn_rows = [e for e in guard_miss if int(e.get("seq") or -1) in verdicts]
    fn_bad = [e for e in fn_rows if verdicts[int(e["seq"])] == VERDICT_CONFIRMED_FN]

    by_state: dict[str, int] = {}
    for e in localized:
        sid = str((e.get("payload") or {}).get("state_id") or "")
        by_state[sid] = by_state.get(sid, 0) + 1

    by_guard: dict[str, dict[str, int]] = {}
    for e in guard_hits:
        payload = e.get("payload") or {}
        gid = str(payload.get("guard_id") or "")
        bucket = by_guard.setdefault(gid, {"steer": 0, "block": 0, "stop": 0})
        action = str(payload.get("action") or "")
        if action in bucket:
            bucket[action] += 1

    return {
        "session_id": str(session_id or ""),
        "localize_turns": len(localize),
        "localize_hit": len(localized),
        "localize_resolved_rate": _ratio(len(localized), len(localize)),
        "localize_states": by_state,
        "edge_attempts": len(edges),
        "edge_success_rate": _ratio(len(edge_pass), len(edge_pass) + len(edge_fail)),
        "edge_pass": len(edge_pass),
        "edge_fail": len(edge_fail),
        "guard_hits": len(guard_hits),
        "guard_blocking": len(blocking),
        "guard_by_id": by_guard,
        "guard_fp": _ratio(len(fp_bad), len(fp_rows)),
        "guard_fp_reviewed": len(fp_rows),
        "guard_fp_pending": len(blocking) - len(fp_rows),
        "guard_fn": _ratio(len(fn_bad), len(fn_rows)),
        "guard_fn_reviewed": len(fn_rows),
        "guard_fn_pending": len(guard_miss) - len(fn_rows),
        "guard_miss_candidates": len(guard_miss),
        "vlm_invoked": sum(
            1 for e in localize if (e.get("payload") or {}).get("vlm_invoked")
        ),
        "vlm_invoked_rate": _ratio(
            sum(1 for e in localize if (e.get("payload") or {}).get("vlm_invoked")), len(localize)
        ),
        "hierarchy_stale_turns": sum(
            1 for e in localize if (e.get("payload") or {}).get("hierarchy_stale")
        ),
    }


def localize_samples(session_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
    rows = [e for e in _all_events(session_id) if e.get("type") == EVENT_LOCALIZE]
    out = []
    for e in rows[: max(1, int(limit))]:
        payload = e.get("payload") or {}
        out.append(
            {
                "seq": int(e.get("seq") or 0),
                "turn_id": payload.get("turn_id"),
                "state_id": payload.get("state_id"),
                "confidence": payload.get("confidence"),
                "band": payload.get("band"),
                "ambiguous": payload.get("ambiguous"),
                "degraded": payload.get("degraded"),
            }
        )
    return out


def pending_reviews(session_id: str) -> list[dict[str, Any]]:
    rows = _all_events(session_id)
    done = {
        int((e.get("payload") or {}).get("target_seq") or -1)
        for e in rows
        if e.get("type") == ANNOTATION_EVENT
    }
    out = []
    for e in rows:
        etype = str(e.get("type") or "")
        payload = e.get("payload") or {}
        if etype == EVENT_GUARD_HIT and str(payload.get("action") or "") not in _BLOCKING_ACTIONS:
            continue
        if etype not in (EVENT_GUARD_HIT, EVENT_GUARD_MISS):
            continue
        seq = int(e.get("seq") or -1)
        if seq in done:
            continue
        out.append(
            {
                "session_id": str(session_id or ""),
                "seq": seq,
                "event": etype,
                "turn_id": payload.get("turn_id"),
                "guard_id": payload.get("guard_id"),
                "strength": payload.get("strength"),
                "action": payload.get("action"),
                "cap_id": payload.get("cap_id"),
                "state_id": payload.get("state_id"),
                "verdict_options": (
                    [VERDICT_TRUE_POSITIVE, VERDICT_FALSE_POSITIVE]
                    if etype == EVENT_GUARD_HIT
                    else [VERDICT_CONFIRMED_FN, VERDICT_NOT_FN]
                ),
            }
        )
    return out


def aggregate_app(app_id: str, *, run_id: str = "", limit: int = 50) -> dict[str, Any]:
    from mino_nexus.records.eventlog import store as session_store

    sessions, _total = session_store.list_sessions(
        app_id=str(app_id or ""), run_id=str(run_id or ""), limit=max(1, min(200, int(limit)))
    )
    per: list[dict[str, Any]] = []
    totals = {
        "localize_turns": 0, "localize_hit": 0,
        "edge_pass": 0, "edge_fail": 0,
        "guard_hits": 0, "guard_blocking": 0, "guard_miss_candidates": 0,
        "guard_fp_reviewed": 0, "guard_fp_bad": 0,
        "guard_fn_reviewed": 0, "guard_fn_bad": 0,
        "vlm_invoked": 0,
    }
    for row in sessions:
        sid = str(row.get("session_id") or "")
        if not sid:
            continue
        events = _all_events(sid)
        if not any(str(e.get("type") or "").startswith("nav/") for e in events):
            continue
        m = aggregate_session(sid, events=events)
        per.append(m)
        for key in ("localize_turns", "localize_hit", "edge_pass", "edge_fail",
                    "guard_hits", "guard_blocking", "guard_miss_candidates",
                    "guard_fp_reviewed", "guard_fn_reviewed", "vlm_invoked"):
            totals[key] += int(m.get(key) or 0)
        if m.get("guard_fp") is not None:
            totals["guard_fp_bad"] += round(float(m["guard_fp"]) * int(m["guard_fp_reviewed"]))
        if m.get("guard_fn") is not None:
            totals["guard_fn_bad"] += round(float(m["guard_fn"]) * int(m["guard_fn_reviewed"]))

    return {
        "app_id": str(app_id or ""),
        "run_id": str(run_id or ""),
        "sessions": len(per),
        "localize_resolved_rate": _ratio(totals["localize_hit"], totals["localize_turns"]),
        "edge_success_rate": _ratio(totals["edge_pass"], totals["edge_pass"] + totals["edge_fail"]),
        "guard_fp": _ratio(totals["guard_fp_bad"], totals["guard_fp_reviewed"]),
        "guard_fn": _ratio(totals["guard_fn_bad"], totals["guard_fn_reviewed"]),
        "vlm_invoked_rate": _ratio(totals["vlm_invoked"], totals["localize_turns"]),
        "totals": totals,
        "targets": {
            "localize_acc": ">= 0.90（人工抽检骨干屏）",
            "edge_success_rate": ">= 0.85（关键边）",
            "guard_fp": "< 0.10",
            "guard_fn": "< 0.05",
        },
        "per_session": per,
    }
