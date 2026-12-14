from __future__ import annotations

from typing import Dict, Tuple

CAPABILITY_KINDS: Tuple[str, ...] = ("check", "generic")
RECOVERY_KIND = "recovery"
BASE_KIND = "base"
PACK_KINDS: Tuple[str, ...] = (RECOVERY_KIND, BASE_KIND)
ALL_KINDS: Tuple[str, ...] = CAPABILITY_KINDS + PACK_KINDS
MENU_ATOMIC_KINDS: Tuple[str, ...] = CAPABILITY_KINDS + (RECOVERY_KIND,)

LOCAL_EXECUTOR_IDS = frozenset({
    "lease_account", "get_otp", "get_phone", "release_account",
    "operation.check_box", "dismiss_ime", "confirm_login_state",
    "assert_visual", "persona_subtask", "wait_ms", "wait_screen_ready",
    "signal_nav_calib_step", "run_flow_block",
    "note", "sample",
})
LOCAL_ORCH_IDS = LOCAL_EXECUTOR_IDS

KIND_META: Dict[str, Dict[str, str]] = {
    "check": {"label": "预期", "desc": "任意阶段都可执行"},
    "generic": {"label": "通用", "desc": "任意阶段都可执行"},
    "recovery": {"label": "恢复", "desc": "模型无法继续时，或程序内部处理屏幕不可用"},
    "base": {"label": "基座", "desc": "平台入口与提供面。不进模型菜单"},
}

MUTATE_CAPS = frozenset({
    "tap_element", "multi_tap", "swipe_element_to_element", "swipe_direction",
    "input_text", "press_key", "long_press_element",
    "operation.check_box", "dismiss_ime",
})

PROGRESS_CAPS = MUTATE_CAPS | frozenset({
    "wait_ms",
    "wait_screen_ready",
    "lease_account",
    "get_otp",
    "note",
    "sample",
})
