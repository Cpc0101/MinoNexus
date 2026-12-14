from __future__ import annotations

import contextvars
from typing import Any, Optional

from mino_nexus.platform import settings_store
from mino_nexus.core.log import SLog

TAG = "Settings"


def default_provider_id() -> str:
    return str(settings_store.list_ai_providers().get("default_provider") or "openai").lower()


def get_ai_provider_credentials(provider_id: Optional[str] = None) -> dict[str, Any]:
    cred = dict(settings_store.get_ai_provider_credentials(provider_id))
    cred["source"] = "settings_store"
    return cred


def validate_provider_owner(provider: dict[str, Any]) -> None:
    from mino_nexus.platform.identity import require_user_id
    if str(provider.get("owner_user_id") or "") != require_user_id():
        raise PermissionError("模型配置不属于执行账号")


def _compress_ratio(raw: Any, default: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if 1.0 <= value <= 10.0:
        return value
    return default


def _provider_for_ratio(provider_id: Optional[str] = None) -> dict[str, Any]:
    pid = str(provider_id or "").strip() or find_case_execution_provider_id()
    return get_ai_provider_credentials(pid or None)


def get_ai_web_compress_ratio(provider_id: Optional[str] = None) -> float:
    raw = _provider_for_ratio(provider_id).get("web_compress_ratio")
    return _compress_ratio(raw, 2.0)


def get_ai_android_compress_ratio(provider_id: Optional[str] = None) -> float:
    raw = _provider_for_ratio(provider_id).get("android_compress_ratio")
    return _compress_ratio(raw, 1.0)


def get_ai_pc_compress_ratio(provider_id: Optional[str] = None) -> float:
    raw = _provider_for_ratio(provider_id).get("pc_compress_ratio")
    return _compress_ratio(raw, 1.0)


def get_ai_plan_compress_ratio(provider_id: Optional[str] = None) -> float:
    raw = _provider_for_ratio(provider_id).get("plan_compress_ratio")
    return _compress_ratio(raw, 3.0)


_channel_capture_ratio: contextvars.ContextVar[float] = contextvars.ContextVar(
    "mino_channel_capture_ratio", default=1.0
)
_channel_capture_authoritative: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mino_channel_capture_authoritative", default=False
)


def note_channel_capture_ratio(ratio: float, *, authoritative: bool = False) -> None:
    try:
        value = float(ratio)
    except (TypeError, ValueError):
        value = 1.0
    _channel_capture_ratio.set(value if value > 0 else 1.0)
    _channel_capture_authoritative.set(authoritative)


def llm_shrink_after_capture() -> float:
    if _channel_capture_authoritative.get() or _channel_capture_ratio.get() > 1.0:
        return 1.0
    return get_ai_plan_compress_ratio()


def channel_screenshot_compress_ratio(platform: str, provider_id: Optional[str] = None) -> float:
    plat = str(platform or "").strip().lower()
    if plat in ("web", "browser", "playwright"):
        return get_ai_web_compress_ratio(provider_id)
    if plat in ("android", "adb"):
        return get_ai_android_compress_ratio(provider_id)
    if plat in ("desktop", "pc", "macos", "windows"):
        return get_ai_pc_compress_ratio(provider_id)
    return 1.0


def find_case_execution_provider_id() -> str:
    return settings_store.find_case_execution_provider_id()


def should_use_ai_planning(channel: str, provider_id: Optional[str] = None) -> dict[str, Any]:
    return settings_store.should_use_ai_planning(channel, provider_id=provider_id)


def summary() -> dict[str, Any]:
    return {"source": "user_scoped", "providers": [p["id"] for p in settings_store.AI_PROVIDER_PRESETS]}


def __getattr__(name: str) -> Any:
    if name.startswith("_"):
        raise AttributeError(name)
    try:
        return getattr(settings_store, name)
    except AttributeError:
        raise AttributeError(
            f"mino_nexus.settings 和 settings_store 都没有 {name!r}"
            "（settings.py 只做 env 覆盖 + 转发，真源是 settings_store，见 CLAUDE.md §8）"
        ) from None
