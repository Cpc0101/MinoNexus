from __future__ import annotations

from typing import Any, Optional

from mino_nexus.navigation.geometry.hierarchy_slots import match_any, node_matches

DEFAULT_WEIGHTS: dict[str, float] = {
    "session": 1.0,
    "skeleton_wireframe": 0.88,
    "tab_bar": 0.9,
    "layout_framework": 0.85,
    "text_landmarks": 0.7,
    "vlm_landmarks": 0.78,
    "history": 0.6,
    "phash_delta": 0.2,
}

_DEGRADED_CONF_CAP = 0.72
_LOW_FEED_CAP = 0.55
_LOW_INFINITE_WIDTH_CAP = 0.60
_NAV_STABLE_FIXED_CAP = 0.85

BAND_HIGH = 0.75
BAND_LOW = 0.45

_TAB_TEXT_ONLY = 0.2
_REQUIRED_MISS_FACTOR = 0.25
_AMBIGUOUS_DELTA = 0.08


def band_of(confidence: float) -> str:
    if confidence >= BAND_HIGH:
        return "high"
    if confidence >= BAND_LOW:
        return "explore"
    return "recover"


def localize(
    *,
    states: list[dict[str, Any]],
    nodes: list[dict[str, Any]] | None = None,
    session_block: str = "",
    last_edge_to: str = "",
    last_edge_passed: bool = False,
    weights: dict[str, float] | None = None,
    extra_signals: dict[str, dict[str, float]] | None = None,
    state_wireframes: dict[str, Any] | None = None,
    current_wireframe: dict[str, Any] | None = None,
    hierarchy_weak: bool = False,
) -> dict[str, Any]:
    w = {**DEFAULT_WEIGHTS, **(weights or {})}
    nodes = list(nodes or [])
    degraded = not nodes or bool(hierarchy_weak and nodes)

    candidates: list[dict[str, Any]] = []
    for state in states or []:
        sid = str(state.get("id") or state.get("state_id") or "").strip()
        if not sid:
            continue
        signals, required_miss = _score_state(
            state,
            nodes=nodes,
            session_block=session_block,
            last_edge_to=last_edge_to,
            last_edge_passed=last_edge_passed,
            state_id=sid,
        )
        for name, val in (extra_signals or {}).get(sid, {}).items():
            signals[name] = float(val)
        if state_wireframes and current_wireframe and isinstance(current_wireframe, dict):
            ref = state_wireframes.get(sid)
            if isinstance(ref, dict) and ref.get("regions"):
                from mino_nexus.navigation.atlas.nav_app_skeleton import wireframe_jaccard

                j = wireframe_jaccard(current_wireframe, ref)
                if j > 0:
                    signals["skeleton_wireframe"] = float(j)
        conf = _weighted(signals, w)
        if required_miss:
            conf *= _REQUIRED_MISS_FACTOR
        reviewed = state.get("reviewed_features") or {}
        if reviewed:
            def matches(term):
                return match_any(nodes, [{"text_eq": term}, {"content_desc_contains": term}]) is not None
            if not nodes or not any(matches(t) for t in reviewed.get("positive", [])) or any(matches(t) for t in reviewed.get("negative", [])):
                conf = 0.0
                required_miss = True
        candidates.append(
            {
                "state_id": sid,
                "confidence": round(conf, 4),
                "signals": {k: round(v, 3) for k, v in signals.items()},
                "required_miss": required_miss,
                "knowledge_review_id": reviewed.get("review_id", ""),
            }
        )

    candidates.sort(key=lambda c: (-c["confidence"], c["state_id"]))
    top = candidates[0] if candidates else None
    second = candidates[1] if len(candidates) > 1 else None
    conf = float(top["confidence"]) if top else 0.0
    ambiguous = bool(
        top and second and (conf - float(second["confidence"])) < _AMBIGUOUS_DELTA and conf > 0
    )
    result = {
        "candidates": candidates[:5],
        "chosen": str(top["state_id"]) if top and conf > 0 else "",
        "confidence": round(conf, 4),
        "ambiguous": ambiguous,
        "band": band_of(conf),
        "degraded": degraded,
    }
    return result


def apply_evidence_policy(
    localized: dict[str, Any],
    *,
    state_meta: dict[str, Any] | None = None,
    fsm_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from mino_nexus.navigation.atlas.nav_viewport import evidence_tier_from_counts

    out = dict(localized or {})
    meta = dict(state_meta or {})
    conf = float(out.get("confidence") or 0.0)
    cap = 1.0
    notes: list[str] = []

    if out.get("degraded"):
        cap = min(cap, _DEGRADED_CONF_CAP)
        notes.append("结构定位，待 hierarchy/VLM 印证")

    morph_count = int(meta.get("morph_count") or 0)
    tier = evidence_tier_from_counts(
        visit_count=int(meta.get("visit_count") or 0),
        session_count=int(meta.get("session_count") or 0),
        morph_count=morph_count,
    )
    layout_class = str(meta.get("layout_class") or "")
    extent = meta.get("layout_extent") if isinstance(meta.get("layout_extent"), dict) else {}
    width_inf = str(extent.get("width") or "") == "infinite"

    nav_stable = bool((fsm_meta or {}).get("nav_stable"))
    if nav_stable and layout_class == "fixed_viewport":
        cap = min(cap, _NAV_STABLE_FIXED_CAP)
    elif tier == "low" and layout_class == "infinite_feed":
        cap = min(cap, _LOW_FEED_CAP)
    elif tier == "low" and width_inf:
        cap = min(cap, _LOW_INFINITE_WIDTH_CAP)

    if cap < 1.0 and conf > cap:
        out["confidence"] = round(min(conf, cap), 4)
        out["band"] = band_of(float(out["confidence"]))
    out["evidence_tier"] = tier
    if notes:
        out["policy_note"] = "；".join(notes)
    return out


def _weighted(signals: dict[str, float], weights: dict[str, float]) -> float:
    total = 0.0
    hit = 0.0
    for name, val in signals.items():
        weight = float(weights.get(name, 0.5))
        total += weight
        hit += weight * float(val)
    return hit / total if total > 0 else 0.0


def _score_state(
    state: dict[str, Any],
    *,
    nodes: list[dict[str, Any]],
    session_block: str,
    last_edge_to: str,
    last_edge_passed: bool,
    state_id: str,
) -> tuple[dict[str, float], bool]:
    identify = state.get("identify") if isinstance(state.get("identify"), dict) else {}
    signals: dict[str, float] = {}
    required_miss = False

    for bucket, is_required in (("required", True), ("optional", False)):
        for spec in identify.get(bucket) or []:
            if not isinstance(spec, dict):
                continue
            name = str(spec.get("signal") or "").strip()
            if not name:
                continue
            val = _eval_signal(
                name,
                spec,
                nodes=nodes,
                session_block=session_block,
                last_edge_to=last_edge_to,
                last_edge_passed=last_edge_passed,
                state_id=state_id,
            )
            if val is None:
                continue
            signals[name] = max(signals.get(name, 0.0), val)
            if is_required and val <= 0.0:
                required_miss = True
    return signals, required_miss


def _eval_signal(
    name: str,
    spec: dict[str, Any],
    *,
    nodes: list[dict[str, Any]],
    session_block: str,
    last_edge_to: str,
    last_edge_passed: bool,
    state_id: str,
) -> Optional[float]:
    if name == "session":
        return _eval_session(spec, session_block)
    if name == "history":
        if not last_edge_to:
            return None
        return 1.0 if (last_edge_passed and last_edge_to == state_id) else 0.0
    if not nodes:
        return None
    if name == "tab_bar":
        return _eval_tab_bar(spec, nodes)
    if name == "layout_framework":
        from mino_nexus.navigation.geometry.nav_layout import match_layout_framework

        return match_layout_framework(nodes, spec)
    if name == "text_landmarks":
        return _eval_landmarks(spec, nodes)
    if name == "hierarchy":
        return 1.0 if match_any(nodes, spec.get("match_any") or []) else 0.0
    return None


def _eval_session(spec: dict[str, Any], session_block: str) -> Optional[float]:
    blob = str(session_block or "").strip()
    if not blob:
        return None
    match = spec.get("match") if isinstance(spec.get("match"), dict) else {}
    if not match:
        return None
    for key, want in match.items():
        if f"{key}={want}" not in blob:
            return 0.0
    return 1.0


def _eval_tab_bar(spec: dict[str, Any], nodes: list[dict[str, Any]]) -> Optional[float]:
    match = spec.get("match") if isinstance(spec.get("match"), dict) else {}
    rid_re = str(match.get("selected_resource_id_regex") or "").strip()
    if rid_re and match_any(nodes, [{"resource_id_regex": rid_re}]):
        return 1.0
    label = str(match.get("selected") or "").strip()
    if not label:
        return None if not rid_re else 0.0
    node = match_any(nodes, [{"text_eq": label}, {"content_desc_contains": label}])
    if node is None:
        return 0.0
    if node.get("selected") is True or node.get("checked") is True:
        return 1.0
    rid = str(node.get("resource_id") or "").lower()
    if any(tok in rid for tok in ("selected", "active", "checked")):
        return 1.0
    return _TAB_TEXT_ONLY


def _landmark_terms_are_noise(terms: Any) -> bool:
    from mino_nexus.navigation.geometry.nav_layout import is_status_bar_chrome_text

    rows = [str(t).strip() for t in (terms or []) if str(t).strip()]
    if not rows:
        return False
    return all(is_status_bar_chrome_text(t) for t in rows)


def _eval_landmarks(spec: dict[str, Any], nodes: list[dict[str, Any]]) -> Optional[float]:
    any_terms = spec.get("any") or spec.get("any_of") or []
    none_terms = spec.get("none_of") or spec.get("none") or []
    if _landmark_terms_are_noise(any_terms):
        any_terms = []
    if _landmark_terms_are_noise(none_terms):
        none_terms = []
    if not any_terms and not none_terms:
        return None
    if none_terms and match_any(nodes, none_terms) is not None:
        return 0.0
    if not any_terms:
        return 1.0
    return 1.0 if match_any(nodes, any_terms) is not None else 0.0
