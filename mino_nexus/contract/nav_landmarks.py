"""导航文档与屏幕识别共用的文本噪声规则，不读取设备或存储。"""
from __future__ import annotations

import re
from typing import Any

_PRICE_RE = re.compile(r"^[\d.]+$|^¥|^#")
_VOLATILE_RE = re.compile(r"^\d+(\.\d+)?$|^#.+$|^\d+分钟|^\d+小时")
_CLOCK_RE = re.compile(r"^\d{1,2}:\d{2}$")
_PERCENT_RE = re.compile(r"^\d{1,3}%$")
_NUMERIC_PAGE_ID_RE = re.compile(r"^page\.\d+(?:_\d+)?$")
_STATUS_BAR_TEXT_RE = re.compile(
    r"通知|信号强度|正在充电|已完成百分之|WLAN|Wi[-\s]?Fi|4G|5G|KB/s|MB/s|"
    r"中国移动|中国联通|中国电信|电量|剩余|蓝牙|NFC|VPN|闹钟|"
    r"加载\d*%|疯狂加载|Android\s*系统",
    re.I,
)


def is_status_bar_chrome_text(text: str) -> bool:
    """系统状态栏 / 通知头：不得参与聚类、拆分、预览标题。"""
    val = str(text or "").strip()
    if not val:
        return True
    if _STATUS_BAR_TEXT_RE.search(val):
        return True
    if val.endswith("通知：") or val.endswith("通知:"):
        return True
    if _CLOCK_RE.match(val) or _PERCENT_RE.match(val):
        return True
    return False


def is_volatile_text(text: str) -> bool:
    """流式/商品/价格类文案，不能进 identify。"""
    val = str(text or "").strip()
    if len(val) < 2 or len(val) > 64:
        return True
    if _PRICE_RE.match(val) or _VOLATILE_RE.match(val) or _CLOCK_RE.match(val) or _PERCENT_RE.match(val):
        return True
    if val.startswith("#") and len(val) > 12:
        return True
    if re.search(r"\d{3,}", val):
        return True
    return False


def identify_is_volatile_only(st: dict[str, Any] | None) -> bool:
    """identify 仅由电量百分比/时钟等易变文案构成、且无结构信号 → 噪声态。"""
    row = st if isinstance(st, dict) else {}
    sid = str(row.get("id") or row.get("state_id") or "").strip()
    if sid and not _NUMERIC_PAGE_ID_RE.match(sid):
        return False
    identify = row.get("identify") if isinstance(row.get("identify"), dict) else {}
    blocks = identify.get("required") if isinstance(identify.get("required"), list) else []
    landmarks: list[str] = []
    has_structural_signal = False
    for block in blocks:
        if not isinstance(block, dict):
            continue
        signal = str(block.get("signal") or "").strip()
        if signal in ("tab_bar", "layout_framework"):
            has_structural_signal = True
        for val in block.get("any") or []:
            text = str(val or "").strip()
            if text:
                landmarks.append(text)
        match = block.get("match") if isinstance(block.get("match"), dict) else {}
        for val in match.values():
            text = str(val or "").strip()
            if text:
                landmarks.append(text)
    if has_structural_signal:
        return False
    return bool(landmarks) and all(is_volatile_text(x) or _PERCENT_RE.match(x) or _CLOCK_RE.match(x) for x in landmarks)


def drop_volatile_landmark_states(doc: dict[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
    """从 NavFSM doc 去掉电量百分比等噪声 state 及其边。"""
    out = dict(doc or {})
    states = list(out.get("states") or [])
    drop_ids = [str(st.get("id") or "") for st in states if identify_is_volatile_only(st)]
    drop_ids = [sid for sid in drop_ids if sid]
    if not drop_ids:
        return out, []
    dropped = set(drop_ids)
    out["states"] = [st for st in states if str(st.get("id") or "") not in dropped]
    edges = []
    for ed in out.get("edges") or []:
        if not isinstance(ed, dict):
            continue
        if str(ed.get("from") or ed.get("from_state") or "") in dropped:
            continue
        if str(ed.get("to") or ed.get("to_state") or "") in dropped:
            continue
        edges.append(ed)
    out["edges"] = edges
    return out, drop_ids
