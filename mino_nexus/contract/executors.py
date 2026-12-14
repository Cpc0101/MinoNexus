from __future__ import annotations


WDA_CAPS = frozenset({
    "launch_app", "open_app", "close_app", "kill_app", "tap_element", "tap_xy",
    "input_text", "swipe", "press_key", "install_app", "uninstall_app",
    "self_prove",
})


def normalize_executor(executor: str, platform: str) -> str:
    ex = str(executor or "").strip()
    plat = str(platform or "").strip().lower()
    if ex == "desktop" and plat in {"mac", "win"}:
        return plat
    return ex


def cap_uses_wda(capability_id: str) -> bool:
    return str(capability_id or "").strip() in WDA_CAPS


def executors_for_platform(platform: str) -> tuple[str, ...]:
    plat = str(platform or "").strip().lower()
    if plat == "api":
        return ("api",)
    if plat in ("web", "browser", "playwright"):
        return ("playwright",)
    if plat in ("ios",):
        return ("ios_wda",)
    if plat == "mac":
        return ("mac", "desktop")
    if plat == "win":
        return ("win", "desktop")
    if plat == "desktop":
        return ("mac", "win")
    if plat == "android":
        return ("adb", "remote")
    return ()
