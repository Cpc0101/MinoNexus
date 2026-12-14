# -*-coding:utf-8 -*-
from __future__ import annotations

import re
from typing import Any, Optional

TAG = "SessionGate"

_WECHAT_ONLY_RE = re.compile(
    r"微信(一键)?登录|使用微信登录|微信授权|WeChat\s*Login|打开微信",
    re.I,
)
_PHONE_LOGIN_RE = re.compile(r"手机号|验证码|短信|一键登录|本机号码")
_LOGIN_MODULE_RE = re.compile(r"登录|login", re.I)
_LOGIN_TEST_STEP_RE = re.compile(
    r"登录方式|登录页|游客|一键登录|微信登录|苹果|账号密码|手机号登录|验证码登录|账号登录",
    re.I,
)

_SESSION_PREP = frozenset({"relogin", "logout", "skip"})
_REQUIRED = frozenset({"logged_in", "guest", "any"})
_DEVICE_NEED = frozenset({"app", "web", "app_web", "ab_pair"})
from mino_nexus.core.platform_contract import TARGET_PLATFORMS, target_platform

_SCENE_PLATFORM = frozenset(TARGET_PLATFORMS)
PREP_KINDS = frozenset({
    "clear_cache",
    "check_sim",
    "check_wechat",
    "check_no_wechat",
    "check_ios_device",
    "check_android_device",
    "check_logged_in",
    "check_not_logged_in",
    "check_env",
    "keep_permission_prompt",
    "check_app_foreground",
    "check_app_version",
    "web_config",
    "remote_config",
    "backend_data",
    "sms_live",
    "external_channel",
    "device_mock",
    "unknown",
})
_AFTER_LAUNCH = frozenset({"check_logged_in", "check_not_logged_in", "check_env"})


def split_precondition_text(text: str) -> list[str]:
    raw = str(text or "").strip()
    if not raw:
        return []
    parts = re.split(r"(?:\n|^)\s*\d+[.、．)\）]\s*", raw, flags=re.M)
    lines = [p.strip() for p in parts if p and p.strip()]
    if len(lines) <= 1 and raw:
        return [raw]
    return lines


def prep_kind_phase(kind: str) -> str:
    return "after_launch" if str(kind or "") in _AFTER_LAUNCH else "before_launch"


def clamp_prep_items(raw: Any, warnings: Optional[list[str]] = None) -> list[dict[str, Any]]:
    if raw is None:
        raw = []
    if not isinstance(raw,list) or len(raw)>20: raise ValueError("scene_prep_items_invalid")
    out=[]
    for item in raw:
        if not isinstance(item,dict) or not isinstance(item.get("text"),str) or not item["text"].strip():
            raise ValueError("scene_prep_text_required")
        if item.get("kind") not in PREP_KINDS or item.get("kind")=="unknown": raise ValueError("scene_prep_kind_invalid")
        if item.get("phase") not in {"before_launch","after_launch"}: raise ValueError("scene_prep_phase_invalid")
        out.append(dict(item))
    return out


def case_scene_reference(raw: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    notes: list[str] = []
    if not isinstance(raw, dict):
        return {
            "required_session": "any",
            "session_prep": "skip",
            "device_need": "app",
            "platform": "",
            "prep_items": [],
            "foreign_foreground_llm_image": "deny",
            "auth_under_test": True,
            "how": "reference",
            "reference_only": True,
            "reference_notes": ["case_scene 缺失，以下 session 要求仅作执行参考"],
            "parse_warnings": [],
        }
    row = dict(raw)
    sp = row.get("session_prep")
    if sp not in _SESSION_PREP:
        notes.append(f"session_prep={sp!r} 不在允许枚举，参考值 skip")
        sp = "skip"
    rs = row.get("required_session")
    if rs not in _REQUIRED:
        notes.append(f"required_session={rs!r} 不在允许枚举，参考值 any")
        rs = "any"
    dn = row.get("device_need")
    if dn not in _DEVICE_NEED:
        notes.append(f"device_need={dn!r} 不在允许枚举，参考值 app")
        dn = "app"
    if sp == "relogin" and rs == "guest":
        notes.append("session_prep=relogin 与 required_session=guest 冲突，参考改为 skip + guest")
        sp = "skip"
    plat = target_platform(row.get("platform")) if row.get("platform") is not None else ""
    prep_items: list[dict[str, Any]] = []
    try:
        prep_items = clamp_prep_items(row.get("prep_items"))
    except ValueError as exc:
        notes.append(str(exc))
    policy = row.get("foreign_foreground_llm_image", "deny")
    if policy not in {"deny", "allow_always"}:
        notes.append(f"foreign_foreground_llm_image={policy!r} 无效，参考值 deny")
        policy = "deny"
    lr = row.get("lease_requirements")
    if lr is not None and not isinstance(lr, dict):
        notes.append("lease_requirements 类型无效，已忽略")
        lr = None
    out = {
        **{k: v for k, v in row.items() if k not in ("session_prep", "required_session", "device_need", "platform", "prep_items", "how", "auth_under_test")},
        "session_prep": sp,
        "required_session": rs,
        "device_need": dn,
        "platform": plat,
        "prep_items": prep_items,
        "foreign_foreground_llm_image": policy,
        "auth_under_test": sp != "relogin",
        "how": "reference",
        "reference_only": True,
        "reference_notes": notes,
        "parse_warnings": list(notes),
    }
    if lr is not None:
        out["lease_requirements"] = lr
    return out


def clamp_case_scene(raw: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    if not isinstance(raw,dict): raise ValueError("case_scene_required")
    row=dict(raw)
    if row.get("how") in {"fallback","clamp"}: raise ValueError("case_scene_recompile_required")
    for field, allowed in [("session_prep",_SESSION_PREP),("required_session",_REQUIRED),("device_need",_DEVICE_NEED)]:
        if row.get(field) not in allowed: raise ValueError("case_scene_invalid:"+field)
    if row["session_prep"]=="relogin" and row["required_session"]=="guest":
        raise ValueError("case_scene_session_conflict")
    row["platform"]=target_platform(row.get("platform"))
    row["prep_items"]=clamp_prep_items(row.get("prep_items"))
    if "template_id" in row: raise ValueError("obsolete_scene_template_id")
    if "lease_requirements" in row and not isinstance(row["lease_requirements"],dict): raise ValueError("scene_lease_requirements_invalid")
    policy=row.get("foreign_foreground_llm_image","deny")
    if policy not in {"deny","allow_always"}: raise ValueError("foreign_foreground_policy_invalid")
    row["foreign_foreground_llm_image"]=policy
    row["auth_under_test"]=row["session_prep"]!="relogin"
    row["how"]="validated"
    row["parse_warnings"]=[]
    return row


def session_prep_intent(
    scene: Optional[dict[str, Any]] = None,
    **_legacy: Any,
) -> str:
    del _legacy
    if isinstance(scene, dict) and (scene.get("reference_only") or scene.get("how") == "reference"):
        return str(scene.get("session_prep") or "skip")
    try:
        return str(clamp_case_scene(scene).get("session_prep") or "skip")
    except ValueError:
        return str(case_scene_reference(scene).get("session_prep") or "skip")


def scene_allows_account_reset(scene: Optional[dict[str, Any]] = None) -> bool:
    if isinstance(scene, dict) and (scene.get("reference_only") or scene.get("how") == "reference"):
        row = scene
    else:
        try:
            row = clamp_case_scene(scene)
        except ValueError:
            row = case_scene_reference(scene)
    if str(row.get("session_prep") or "") == "skip":
        return True
    return any(str(it.get("kind") or "") == "clear_cache" for it in (row.get("prep_items") or []))


def is_login_related_case(
    scene: Optional[dict[str, Any]] = None,
    **_legacy: Any,
) -> bool:
    del _legacy
    if not scene:
        return True
    return session_prep_intent(scene) != "relogin"


def required_session(precondition: str = "", scene: Optional[dict[str, Any]] = None) -> str:
    del precondition
    if not scene:
        return "any"
    if isinstance(scene, dict) and (scene.get("reference_only") or scene.get("how") == "reference"):
        return str(scene.get("required_session") or "any")
    try:
        return str(clamp_case_scene(scene).get("required_session") or "any")
    except ValueError:
        return str(case_scene_reference(scene).get("required_session") or "any")


def _case_text_blob(case: dict[str, Any]) -> str:
    bits: list[str] = []
    for key in ("name", "module", "precondition", "precondition_raw", "steps_raw", "expected_raw"):
        val = case.get(key)
        if isinstance(val, list):
            bits.extend(str(x) for x in val if x)
        elif val:
            bits.append(str(val))
    steps = case.get("steps")
    if isinstance(steps, list):
        for item in steps:
            if isinstance(item, dict):
                bits.append(str(item.get("text") or item.get("instruction") or ""))
            elif item:
                bits.append(str(item))
    return " ".join(bits)


def is_login_module_case(
    case: Optional[dict[str, Any]] = None,
    scene: Optional[dict[str, Any]] = None,
) -> bool:
    row = case_scene_reference(scene) if scene else {}
    req = str(row.get("required_session") or "")
    prep = str(row.get("session_prep") or "")
    if req == "guest" or prep == "logout":
        return True
    if not case:
        return False
    module = str(case.get("module") or "").strip()
    if module and _LOGIN_MODULE_RE.search(module):
        return True
    return bool(_LOGIN_TEST_STEP_RE.search(_case_text_blob(case)))


def ensure_case_scene(case: dict[str, Any], ctx_scene: Optional[dict[str, Any]] = None, *,
                      env_doc: Optional[dict[str, Any]] = None, target_package: str = "",
                      env_profile: str = "test") -> dict[str, Any]:
    del env_doc, target_package, env_profile
    if "scene" in case:
        raise ValueError("obsolete_case_scene_field")
    raw = case.get("case_scene")
    merged: dict[str, Any] = {**(ctx_scene or {})}
    if isinstance(raw, dict):
        merged = {**merged, **raw}
    bad_raw = raw is not None and not isinstance(raw, dict)
    if merged.get("platform") is None and case.get("platform") is not None:
        merged["platform"] = target_platform(case["platform"])
    ref = case_scene_reference(merged if merged else None)
    if bad_raw:
        notes = list(ref.get("reference_notes") or [])
        notes.insert(0, "case_scene 非对象，已忽略原值")
        ref["reference_notes"] = notes
        ref["parse_warnings"] = list(notes)
    return ref


def format_required_session_brief(scene: Optional[dict[str, Any]] = None) -> str:
    req = required_session(scene=scene)
    if req == "guest":
        return (
            "本条为登录流程测试，需要未登录或完整登录页（guest）。"
            "批跑可能继承上一条已登录会话；若当前已登录，next 应为 logout。"
        )
    if req == "logged_in":
        return "本条需要已登录态（logged_in）。"
    return "（未限定会话要求，记录当前屏即可）"


def reconcile_inspect_session(row: dict[str, Any], *, required: str = "any") -> dict[str, Any]:
    if not row.get("ok"):
        return row
    req = str(required or "any").strip().lower()
    from mino_nexus.resources.accounts.session_match import normalize_device_session

    session = normalize_device_session(row.get("session") or "")
    nxt = str(row.get("next") or "keep").strip().lower()
    if req == "guest" and session == "logged_in" and nxt == "keep":
        reason = str(row.get("reason") or "").strip()
        extra = "用例要求未登录/登录页，当前已登录，应先退出再测"
        out = dict(row)
        out["next"] = "logout"
        out["reason"] = f"{reason}；{extra}" if reason else extra
        return out
    return row


def is_wechat_untestable(screen_text: str) -> bool:
    blob = str(screen_text or "")
    if not _WECHAT_ONLY_RE.search(blob):
        return False
    if _PHONE_LOGIN_RE.search(blob) and not re.search(r"仅(能|可)微信|必须微信", blob):
        return False
    return True


def observe_session(
    *,
    sn: str = "",
    platform: str = "",
    package: str = "",
    required: str = "any",
    screen_text: str = "",
    inspect_row: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    del sn, platform, package
    row = inspect_row if isinstance(inspect_row, dict) else {}
    inspect_ok = bool(row.get("ok"))
    vlm_session = str(row.get("session") or "").strip().lower() if inspect_ok else ""
    identity = str(row.get("identity") or "unknown").strip().lower() if inspect_ok else "unknown"
    seen = str(row.get("seen") or "")[:240]
    blob = seen or str(screen_text or "")

    from mino_nexus.resources.accounts.session_match import normalize_device_session

    observed = normalize_device_session(vlm_session)
    how = "vlm" if inspect_ok else ""
    reason = str(row.get("reason") or "")
    if observed == "logged_in":
        reason = reason or "看图判定已登录"
    elif not reason:
        reason = "观察明确未登录" if observed in {"guest", "logged_out"} else "登录态尚未确认，需要重新观察"

    wx_blob = f"{seen} {reason}" if inspect_ok else ""
    return {
        "required": required,
        "observed": observed,
        "identity": identity if identity in {"match", "mismatch", "unknown"} else "unknown",
        "how": how,
        "screen_text": blob[:800],
        "reason": reason[:240],
        "seen": seen,
        "wechat_untestable": bool(
            inspect_ok and observed != "logged_in" and is_wechat_untestable(wx_blob)
        ),
        "inspect_ok": inspect_ok,
    }


def evaluate_gate(fact: dict[str, Any]) -> dict[str, Any]:
    from mino_nexus.resources.accounts.session_match import normalize_device_session

    required = str(fact.get("required") or "any")
    observed = normalize_device_session(fact.get("observed") or "")
    if required == "any":
        return {"ok": True, "status": "pass", "category": "", "reason": ""}
    if required == "logged_in":
        if observed == "logged_in":
            return {"ok": True, "status": "pass", "category": "", "reason": ""}
        if fact.get("wechat_untestable"):
            reason = "需要已登录，当前是微信登录页，无法自动化（untestable）"
            return {
                "ok": False,
                "status": "untestable",
                "category": "goal_unreachable",
                "reason": reason,
            }
        reason = fact.get("reason") or "需要已登录，当前不是已登录态"
        if observed == "guest" or "登录" in str(reason):
            reason = f"需要已登录，当前是登录页/游客。{reason}".strip()
        return {
            "ok": False,
            "status": "fail",
            "category": "goal_unreachable",
            "reason": reason[:240],
        }
    if required == "guest":
        if observed in ("guest", "logged_out"):
            return {"ok": True, "status": "pass", "category": "", "reason": ""}
        if observed == "logged_in":
            return {
                "ok": False,
                "status": "fail",
                "category": "goal_unreachable",
                "reason": "需要游客/未登录，当前仍是已登录；会话对齐未能退出",
            }
        return {
            "ok": False,
            "status": "fail",
            "category": "goal_unreachable",
            "reason": fact.get("reason") or "无法确认未登录",
        }
    return {"ok": True, "status": "pass", "category": "", "reason": ""}


def can_reuse_task_session(
    *,
    required: str = "any",
    task_session: Optional[dict[str, Any]] = None,
    picked_phone: str = "",
    dirty: bool = False,
) -> bool:
    if dirty:
        return False
    sess = task_session if isinstance(task_session, dict) else {}
    from mino_nexus.resources.accounts.session_match import normalize_device_session

    observed = normalize_device_session(sess.get("observed") or sess.get("session") or "")
    logged_in = bool(sess.get("logged_in")) or observed == "logged_in"
    want = str(required or "any").strip().lower() or "any"
    phone = re.sub(r"\s+", "", str(picked_phone or ""))
    prev = re.sub(r"\s+", "", str(sess.get("phone") or ""))
    if phone and prev and phone != prev:
        return False
    if want == "logged_in":
        return logged_in
    if want == "guest":
        return observed == "guest" or (not logged_in and observed in {"guest", "logged_out"})
    if want == "any":
        return observed in {"logged_in", "logged_out", "guest"}
    return False
