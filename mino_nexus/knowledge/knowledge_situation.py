from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from mino_nexus.core.log import SLog

TAG = "KnowledgeSituation"

FACETS = ("chrome", "server", "hybrid", "exception")
SURFACES = ("app", "web")
LANES = ("prep", "step", "expect")
NEEDS = ("fill", "judge_selected", "judge", "howto")
SCREEN_ROLES = ("chrome_nav", "auth_form", "content", "dialog")
SLOTS = ("identity.otp", "identity.phone", "identity.password")
ENVS = ("test", "staging", "prod")

HITL_FIELD_TO_SLOT = {
    "sms_code": "identity.otp",
    "phone": "identity.phone",
}

_ENV_CANON = {
    "test": "test",
    "testing": "test",
    "dev": "test",
    "qa": "test",
    "测试": "test",
    "staging": "staging",
    "stg": "staging",
    "pre": "staging",
    "预发": "staging",
    "prod": "prod",
    "production": "prod",
    "live": "prod",
    "正式": "prod",
    "生产": "prod",
}

SIT_MATCH_USED = 3
BACKFILL_BATCH = 8

_BACKFILL_DONE: set[str] = set()


def slot_for_hitl_field(field: str) -> str:
    return HITL_FIELD_TO_SLOT.get(str(field or "").strip().lower(), "")


def content_fingerprint(title: str, content: str) -> str:
    raw = f"{(title or '').strip()}\n{(content or '').strip()}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


def canon_env(raw: str) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    return _ENV_CANON.get(s, s if s in ENVS else s)


def _pick(raw: Any, allowed: tuple[str, ...] | list[str]) -> str:
    s = str(raw or "").strip().lower()
    return s if s in set(allowed) else ""


def normalize_situation(raw: Any) -> dict[str, str]:
    src = raw if isinstance(raw, dict) else {}
    sit = {
        "surface": _pick(src.get("surface"), SURFACES),
        "lane": _pick(src.get("lane"), LANES),
        "need": _pick(src.get("need"), NEEDS),
        "slot": _pick(src.get("slot"), SLOTS),
        "screen_role": _pick(src.get("screen_role"), SCREEN_ROLES),
    }
    return {k: v for k, v in sit.items() if v}


def normalize_bind(raw: Any) -> dict[str, str]:
    src = raw if isinstance(raw, dict) else {}
    slot = _pick(src.get("slot"), SLOTS)
    value = str(src.get("value") or "").strip()
    env = canon_env(src.get("env"))
    if env not in ENVS:
        env = ""
    surface = _pick(src.get("surface"), SURFACES)
    bind: dict[str, str] = {}
    if slot:
        bind["slot"] = slot
    if value:
        bind["value"] = value
    if env:
        bind["env"] = env
    if surface:
        bind["surface"] = surface
    if bind.get("value") and not bind.get("slot"):
        bind["slot"] = "identity.otp"
    return bind


def normalize_facet(raw: Any) -> str:
    return _pick(raw, FACETS)


def bind_slot_of(item: dict[str, Any]) -> str:
    bind = normalize_bind(item.get("bind"))
    if bind.get("slot"):
        return bind["slot"]
    sit = normalize_situation(item.get("situation"))
    return sit.get("slot") or ""


def situation_fingerprint_of(item: dict[str, Any]) -> str:
    return str(item.get("situation_fp") or "").strip()


def apply_card(item: dict[str, Any], card: dict[str, Any]) -> dict[str, Any]:
    row = dict(item)
    facet = normalize_facet(card.get("facet"))
    sit = normalize_situation(card.get("situation"))
    bind = normalize_bind(card.get("bind"))
    if bind.get("slot") and not sit.get("slot"):
        sit["slot"] = bind["slot"]
    if bind.get("value") and not sit.get("need"):
        sit["need"] = "fill"
    if bind.get("value") and not facet:
        facet = "exception"
    if bind.get("surface") and not sit.get("surface"):
        sit["surface"] = bind["surface"]
    if bind.get("value") and sit.get("surface") and not bind.get("surface"):
        bind["surface"] = sit["surface"]
    if facet:
        row["facet"] = facet
    elif "facet" in row and not facet:
        row.pop("facet", None)
    if sit:
        row["situation"] = sit
    else:
        row.pop("situation", None)
    if bind:
        row["bind"] = bind
    else:
        row.pop("bind", None)
    return row


def parse_extract_payload(raw: Any) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    if isinstance(src.get("items"), list) and src["items"]:
        first = src["items"][0] if isinstance(src["items"][0], dict) else {}
        src = {**src, **first}
    return {
        "facet": normalize_facet(src.get("facet")),
        "situation": normalize_situation(src.get("situation")),
        "bind": normalize_bind(src.get("bind")),
    }


def _card_from_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "facet": normalize_facet(item.get("facet")),
        "situation": normalize_situation(item.get("situation")),
        "bind": normalize_bind(item.get("bind")),
    }


def _incoming_has_card_key(item: dict[str, Any]) -> bool:
    return any(k in item for k in ("facet", "situation", "bind"))


def infer_card_from_metadata(item: dict[str, Any]) -> dict[str, Any]:
    cat = str(item.get("category") or "").strip().lower()
    title = str(item.get("title") or "").strip().lower()
    tags = " ".join(str(t).strip().lower() for t in (item.get("tags") or []))
    blob = f"{cat} {title} {tags}"
    navish = bool(re.search(r"tab\s*bar|tabbar|导航|底栏|底部栏|底tab|chrome", blob, re.I))
    authish = bool(re.search(r"登录|注册|验证码|otp|密码|手机号", blob, re.I))
    if navish or cat in {"ui导航", "navigation", "nav"} or "导航" in cat:
        return {
            "facet": "chrome",
            "situation": {"screen_role": "chrome_nav", "need": "judge_selected"},
        }
    if authish or cat in {"登录", "账号", "auth"}:
        return {
            "situation": {"screen_role": "auth_form", "need": "fill"},
        }
    return {}


def item_for_situation_match(item: dict[str, Any]) -> dict[str, Any]:
    card = _card_from_item(item)
    if card.get("facet") or card.get("situation") or card.get("bind"):
        return apply_card(dict(item), card)
    inferred = infer_card_from_metadata(item)
    if inferred:
        return apply_card(dict(item), inferred)
    return dict(item)


def env_matches(bind_env: str, run_env: str) -> bool:
    want = canon_env(bind_env)
    have = canon_env(run_env)
    if not want:
        return True
    if not have:
        return False
    return want == have


def surface_matches(item_surface: str, run_surface: str) -> bool:
    want = _pick(item_surface, SURFACES)
    have = _pick(run_surface, SURFACES)
    if not want or not have:
        return True
    return want == have


def situation_overlap(item: dict[str, Any], scene: dict[str, Any] | None) -> int:
    scene = scene if isinstance(scene, dict) else {}
    row = item_for_situation_match(item)
    sit = normalize_situation(row.get("situation"))
    bind = normalize_bind(row.get("bind"))
    facet = normalize_facet(row.get("facet"))
    score = 0

    item_slot = bind.get("slot") or sit.get("slot") or ""
    scene_slot = _pick(scene.get("slot"), SLOTS)
    if scene_slot and item_slot == scene_slot:
        score += 6
    elif scene_slot and item_slot and item_slot != scene_slot:
        score -= 3

    pairs = (
        ("need", sit.get("need"), _pick(scene.get("need"), NEEDS), 3, 2),
        ("lane", sit.get("lane"), _pick(scene.get("lane"), LANES), 2, 2),
        ("facet", facet, _pick(scene.get("facet"), FACETS), 2, 1),
        ("surface", sit.get("surface") or bind.get("surface"), _pick(scene.get("surface"), SURFACES), 2, 3),
        ("screen_role", sit.get("screen_role"), _pick(scene.get("screen_role"), SCREEN_ROLES), 2, 1),
    )
    for _key, iv, sv, hit, miss in pairs:
        if iv and sv and iv == sv:
            score += hit
        elif iv and sv and iv != sv:
            score -= miss
    return score


def _used_via(bind_hit: int, sit_score: int, pct: int) -> str:
    if bind_hit:
        return "bind"
    if sit_score >= SIT_MATCH_USED:
        return "situation"
    if pct >= 40:
        return "text"
    return ""


def route_knowledge(
    text: str = "",
    *,
    app_id: str = "",
    project_id: str = "",
    scene: dict[str, Any] | None = None,
    limit: int = 3,
    categories: list[str] | None = None,
    exclude_categories: list[str] | None = None,
    account_id: str = "",
    account_ident: str = "",
) -> list[dict[str, Any]]:
    from mino_nexus.knowledge.knowledge_match import (
        SKIP_REASON,
        USE_MIN_PCT,
        _eligible,
        body_text,
        dedupe,
        match_pct,
        score_item,
    )

    query = (text or "").strip()
    scene = scene if isinstance(scene, dict) else {}
    want = {str(c).strip() for c in (categories or []) if str(c).strip()}
    skip = {str(c).strip() for c in (exclude_categories or []) if str(c).strip()}
    scene_slot = _pick(scene.get("slot"), SLOTS)
    ranked: list[tuple[tuple, dict[str, Any], int, int, int]] = []
    for item in _eligible(app_id, project_id, account_id, account_ident):
        cat = str(item.get("category") or "").strip()
        if want and cat not in want:
            continue
        if skip and cat in skip:
            continue
        if not body_text(item).strip() and not normalize_bind(item.get("bind")).get("value"):
            continue
        sit_score = situation_overlap(item, scene)
        text_score = score_item(item, query) if query else 0
        bind_hit = 1 if (
            scene_slot
            and bind_slot_of(item) == scene_slot
            and normalize_bind(item.get("bind")).get("value")
        ) else 0
        ranked.append(((bind_hit, sit_score, text_score), item, sit_score, text_score, bind_hit))
    ranked.sort(key=lambda x: x[0], reverse=True)
    unique = dedupe([item for _, item, _, _, _ in ranked])
    meta = {
        str(item.get("id") or id(item)): (sit_score, text_score, bind_hit)
        for (_, item, sit_score, text_score, bind_hit) in ranked
    }
    out: list[dict[str, Any]] = []
    for item in unique[: max(1, int(limit or 3))]:
        sit_score, text_score, bind_hit = meta.get(str(item.get("id") or id(item)), (0, 0, 0))
        pct = match_pct(text_score)
        used = bool(bind_hit) or sit_score >= SIT_MATCH_USED or pct >= USE_MIN_PCT
        used_via = _used_via(bind_hit, sit_score, pct)
        out.append({
            **item,
            "score": text_score,
            "sit_score": sit_score,
            "bind_hit": bool(bind_hit),
            "match_pct": pct if pct else (100 if bind_hit or sit_score >= SIT_MATCH_USED else 0),
            "used": used,
            "used_via": used_via,
            "skip_reason": "" if used else SKIP_REASON,
        })
    return out


def _extract_via_llm(title: str, content: str) -> dict[str, Any] | None:
    body = (content or "").strip()
    if not body:
        return None
    try:
        from mino_nexus.platform.llm.dispatch_log import bind, reset
        from mino_nexus.platform.llm.client import call_chat_text, resolve_regression_provider
        from mino_nexus.platform.llm.render import render
    except Exception as exc:
        SLog.w(TAG, f"extract import failed: {exc}")
        return None
    provider, gate = resolve_regression_provider()
    if provider is None:
        SLog.i(TAG, f"skip extract, no provider: {(gate or {}).get('reason')}")
        return None
    user = json.dumps({"title": (title or "")[:120], "content": body[:4000]}, ensure_ascii=False)
    tok = bind(
        trigger="knowledge_situation",
        source="knowledge_situation",
        role="knowledge-reviewer",
        job="knowledge-situation",
        skill="knowledge-situation",
    )
    try:
        messages, prompt_meta = render("knowledge-extract", {"user_payload": user})
        call = prompt_meta.get("call") or {}
        raw, meta = call_chat_text(
            provider=provider,
            messages=messages,
            temperature=call.get("temperature", 0),
            max_tokens=int(call.get("max_tokens") or 400),
            timeout_sec=int(call.get("timeout_sec") or 25),
            json_mode=bool(call.get("json_mode")),
        )
    finally:
        reset(tok)
    if raw is None:
        SLog.w(TAG, f"extract llm failed: {(meta or {}).get('error')}")
        return None
    return parse_extract_payload(raw)


def _extract_batch_via_llm(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    payload = []
    for row in rows:
        body = str(row.get("content") or "").strip()
        if not body:
            continue
        payload.append({
            "id": str(row.get("id") or ""),
            "title": str(row.get("title") or "")[:120],
            "content": body[:1200],
        })
    if not payload:
        return {}
    try:
        from mino_nexus.platform.llm.dispatch_log import bind, reset
        from mino_nexus.platform.llm.client import call_chat_text, resolve_regression_provider
        from mino_nexus.platform.llm.render import render
    except Exception as exc:
        SLog.w(TAG, f"batch extract import failed: {exc}")
        return {}
    provider, gate = resolve_regression_provider()
    if provider is None:
        return {}
    tok = bind(
        trigger="knowledge_situation",
        source="knowledge_situation",
        role="knowledge-reviewer",
        job="knowledge-situation-batch",
        skill="knowledge-situation",
    )
    try:
        messages, prompt_meta = render(
            "knowledge-extract-batch",
            {"user_payload": json.dumps(payload, ensure_ascii=False)},
        )
        call = prompt_meta.get("call") or {}
        raw, meta = call_chat_text(
            provider=provider,
            messages=messages,
            temperature=call.get("temperature", 0),
            max_tokens=int(call.get("max_tokens") or 1200),
            timeout_sec=int(call.get("timeout_sec") or 45),
            json_mode=bool(call.get("json_mode")),
        )
    finally:
        reset(tok)
    if not isinstance(raw, dict):
        SLog.w(TAG, f"batch extract failed: {(meta or {}).get('error')}")
        return {}
    items = raw.get("items") if isinstance(raw.get("items"), list) else []
    out: dict[str, dict[str, Any]] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        kid = str(it.get("id") or "").strip()
        if kid:
            out[kid] = parse_extract_payload(it)
    return out


def enrich_item(
    item: dict[str, Any],
    *,
    previous: dict[str, Any] | None = None,
    incoming: dict[str, Any] | None = None,
    skip_extract: bool = False,
) -> dict[str, Any]:
    row = dict(item)
    src = incoming if isinstance(incoming, dict) else row
    title = str(row.get("title") or "")
    content = str(row.get("content") or "").strip()
    fp = content_fingerprint(title, content)
    prev = previous if isinstance(previous, dict) else {}
    incoming_card = _card_from_item(src) if _incoming_has_card_key(src) else None
    prev_card = _card_from_item(prev)
    prev_fp = situation_fingerprint_of(prev)

    if skip_extract or not content:
        out = apply_card(row, incoming_card or prev_card)
        if content:
            out["situation_fp"] = fp
        elif prev_fp:
            out["situation_fp"] = prev_fp
        return out

    need_extract = (fp != prev_fp) or not prev_fp
    card: dict[str, Any] = dict(prev_card)
    if need_extract:
        extracted = _extract_via_llm(title, content)
        if extracted:
            card = extracted
    if incoming_card is not None:
        if incoming_card.get("facet"):
            card["facet"] = incoming_card["facet"]
        if incoming_card.get("situation"):
            merged_sit = dict(card.get("situation") or {})
            merged_sit.update(incoming_card["situation"])
            card["situation"] = merged_sit
        if "bind" in src:
            inc_bind = incoming_card.get("bind") or {}
            if inc_bind.get("value") or inc_bind.get("slot") or not need_extract:
                card["bind"] = inc_bind
    out = apply_card(row, card)
    has_card = bool(out.get("facet") or out.get("situation") or out.get("bind"))
    if has_card or not need_extract:
        out["situation_fp"] = fp
    else:
        out.pop("situation_fp", None)
    return out


def backfill_situations(
    *,
    app_id: str = "",
    project_id: str = "",
    limit: int = BACKFILL_BATCH,
) -> int:
    from mino_nexus.knowledge.knowledge_match import _eligible, body_text
    from mino_nexus.knowledge.knowledge_store import upsert_knowledge_item

    pending: list[dict[str, Any]] = []
    for item in _eligible(app_id, project_id):
        body = body_text(item).strip()
        if not body:
            continue
        fp = content_fingerprint(str(item.get("title") or ""), str(item.get("content") or ""))
        if situation_fingerprint_of(item) == fp:
            continue
        pending.append(item)
        if len(pending) >= max(1, int(limit or BACKFILL_BATCH)):
            break
    if not pending:
        return 0
    extracted = _extract_batch_via_llm(pending)
    n = 0
    for item in pending:
        kid = str(item.get("id") or "")
        card = extracted.get(kid) or {}
        fp = content_fingerprint(str(item.get("title") or ""), str(item.get("content") or ""))
        row = apply_card(dict(item), card)
        row["situation_fp"] = fp
        try:
            upsert_knowledge_item(row, skip_extract=True)
            n += 1
        except Exception as exc:
            SLog.w(TAG, f"backfill upsert failed {kid}: {exc}")
    return n


__all__ = [
    "SIT_MATCH_USED",
    "route_knowledge",
    "situation_overlap",
    "enrich_item",
    "backfill_situations",
]
