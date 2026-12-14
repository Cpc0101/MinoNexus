from __future__ import annotations

from enum import Enum
from typing import Any


class UiChannel(str, Enum):
    ANDROID = "android"
    IOS = "ios"
    WEB = "web"
    DESKTOP = "desktop"


def ui_channel_from_ctx(ctx: Any | None) -> UiChannel:
    if ctx is None:
        return UiChannel.ANDROID
    from mino_nexus.contract.execution.device import is_web_slot

    sn = str(getattr(ctx, "sn", "") or "")
    plat = str(getattr(ctx, "platform", "") or "").strip().lower()
    if is_web_slot(sn, plat) or plat in ("web", "playwright"):
        return UiChannel.WEB
    if plat in {"desktop", "mac", "win"}:
        return UiChannel.DESKTOP
    if plat == "ios":
        return UiChannel.IOS
    return UiChannel.ANDROID


def ui_channel_label(channel: UiChannel | str) -> str:
    c = str(getattr(channel, "value", channel) or UiChannel.ANDROID.value).strip().lower()
    if c == UiChannel.WEB.value:
        return "web_dom"
    if c == UiChannel.DESKTOP.value:
        return "native_hierarchy"
    if c == UiChannel.IOS.value:
        return "ios"
    return "android_hierarchy"
