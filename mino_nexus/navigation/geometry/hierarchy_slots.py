from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional

HIERARCHY_FORMAT = "accessibility_json"

_MAX_TEXT_NODES = 220
_MAX_TEXT_CHARS = 6000

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


def safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        try:
            return int(value)
        except (OverflowError, ValueError):
            return default
    text = str(value).strip()
    if not text:
        return default
    try:
        return int(text)
    except (TypeError, ValueError):
        try:
            return int(float(text))
        except (TypeError, ValueError, OverflowError):
            return default


def observe_hierarchy_enabled(ctx: Any) -> bool:
    env = str(os.environ.get("MINO_OBSERVE_HIERARCHY", "") or "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    return True


def nav_calibration_enabled(ctx: Any) -> bool:
    if not observe_hierarchy_enabled(ctx):
        return False
    env = str(os.environ.get("MINO_NAV_CALIBRATION", "") or "").strip().lower()
    if env:
        return env in _TRUE
    playbook = getattr(ctx, "playbook", None)
    if isinstance(playbook, dict):
        return playbook.get("nav_calibration") is True
    return False


def calibration_step_keys(ctx: Any, case: dict[str, Any] | None = None) -> list[str]:
    playbook = getattr(ctx, "playbook", None)
    if isinstance(playbook, dict):
        raw = playbook.get("nav_calibration_steps") or playbook.get("calibration_step_keys")
        if isinstance(raw, list) and raw:
            return [str(x).strip() for x in raw if str(x).strip()]
    block = (case or {}).get("nav_calibration")
    if isinstance(block, dict):
        raw = block.get("steps") or block.get("step_keys")
        if isinstance(raw, list) and raw:
            return [str(x).strip() for x in raw if str(x).strip()]
    return []


@dataclass
class HierarchySnapshot:

    ok: bool = False
    nodes: list[dict[str, Any]] = field(default_factory=list)
    text: str = ""
    turn_id: int = 0
    stale: bool = False
    error: str = ""
    elapsed_ms: int = 0
    source: str = ""
    format: str = HIERARCHY_FORMAT
    web_focus: dict[str, Any] = field(default_factory=dict)
    observation: dict[str, Any] = field(default_factory=dict)

    def usable(self) -> bool:
        return bool(self.ok and self.nodes and not self.stale)

    def brief(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "node_count": len(self.nodes),
            "stale": self.stale,
            "turn_id": self.turn_id,
            "elapsed_ms": self.elapsed_ms,
            "source": self.source,
            "format": self.format,
            "error": self.error[:200],
            "text_len": len(self.text),
        }


def capture(proxy: Any, *, turn_id: int, screenshot_turn_id: int | None = None) -> HierarchySnapshot:
    if str(getattr(proxy, "action_scheme", "") or "").strip().lower() == "visual":
        return HierarchySnapshot(turn_id=turn_id, error="skipped:visual")
    try:
        shot = proxy.observe("hierarchy", force_fresh=True)
    except Exception as exc:  # noqa: BLE001 — 观察失败不能拖垮跑批
        return HierarchySnapshot(turn_id=turn_id, error=f"{type(exc).__name__}: {exc}")

    if not getattr(shot, "ok", False):
        return HierarchySnapshot(
            turn_id=turn_id,
            error=str(getattr(shot, "error", "") or "hierarchy 未返回"),
            elapsed_ms=safe_int(getattr(shot, "elapsed_ms", 0), 0),
        )

    try:
        detail = dict(getattr(shot, "remote_detail", None) or {})
        nodes = normalize_nodes(detail.get("nodes"))
        wf = detail.get("web_focus")
        web_focus = dict(wf) if isinstance(wf, dict) else {}
        stale = False
        if screenshot_turn_id is not None:
            stale = safe_int(screenshot_turn_id, 0) != safe_int(turn_id, 0)
        return HierarchySnapshot(
            ok=True,
            nodes=nodes,
            text=("观察范围=" + str((detail.get("observation") or {}).get("scope") or "unknown")
                  + "；截断=" + str(bool((detail.get("observation") or {}).get("truncated")))
                  + "；缺口=" + ",".join((detail.get("observation") or {}).get("missing") or [])
                  + "\n" + flatten(nodes)),
            turn_id=safe_int(turn_id, 0),
            stale=stale,
            elapsed_ms=safe_int(
                getattr(shot, "elapsed_ms", 0) or detail.get("elapsed_ms") or 0,
                0,
            ),
            source=str(detail.get("source") or getattr(shot, "source", "") or ""),
            web_focus=web_focus,
            observation=dict(detail.get("observation") or {}),
        )
    except Exception as exc:  # noqa: BLE001 — 脏 bounds 只降级，不让整案崩溃
        return HierarchySnapshot(
            turn_id=safe_int(turn_id, 0),
            error=f"{type(exc).__name__}: {exc}",
            elapsed_ms=safe_int(getattr(shot, "elapsed_ms", 0), 0),
        )


_STATUS_BAR_MAX_Y = 80
_SYSTEMUI_MARKERS = ("com.android.systemui",)
_SYSTEM_BLOB_RE = re.compile(
    r"通知：|通知:|信号强度|正在充电|已完成百分之|WLAN|Wi[-\s]?Fi|4G|5G|"
    r"KB/s|MB/s|Android\s*系统|电量|蓝牙",
    re.I,
)
_PERCENT_TEXT_RE = re.compile(r"^\d{1,3}%$")
_CLOCK_TEXT_RE = re.compile(r"^\d{1,2}:\d{2}$")


_WEAK_LABEL_MAX = 2


def content_label_count(nodes: list[dict[str, Any]] | None) -> int:
    n = 0
    for node in nodes or []:
        if not isinstance(node, dict) or is_system_ui_noise(node):
            continue
        if str(node.get("text") or "").strip() or str(node.get("content_desc") or "").strip():
            n += 1
    return n


def hierarchy_is_weak(nodes: list[dict[str, Any]] | None) -> bool:
    rows = [n for n in (nodes or []) if isinstance(n, dict)]
    return bool(rows) and content_label_count(rows) <= _WEAK_LABEL_MAX


def is_system_ui_noise(node: dict[str, Any]) -> bool:
    rid = str(node.get("resource_id") or "")
    if any(m in rid for m in _SYSTEMUI_MARKERS):
        return True
    bounds = int_list(node.get("bounds"), 4)
    top, bottom = bounds[1], bounds[3]
    if bottom > 0 and bottom <= _STATUS_BAR_MAX_Y:
        return True
    text = str(node.get("text") or "").strip()
    desc = str(node.get("content_desc") or "").strip()
    blob = f"{text} {desc}"
    if _SYSTEM_BLOB_RE.search(blob):
        return True
    if _PERCENT_TEXT_RE.match(text) or _CLOCK_TEXT_RE.match(text):
        return True
    return False


def normalize_nodes(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        row = {
            "resource_id": str(item.get("resource_id") or ""),
            "text": str(item.get("text") or ""),
            "content_desc": str(item.get("content_desc") or ""),
            "class": str(item.get("class") or item.get("cls") or ""),
            "clickable": node_flag(item, "clickable"),
            "checkable": node_flag(item, "checkable"),
            "checked": node_flag(item, "checked"),
            "focused": node_flag(item, "focused"),
            "editable": node_flag(item, "editable"),
            "bounds": int_list(item.get("bounds"), 4),
            "center": int_list(item.get("center"), 2),
        }
        for key in ("node_ref", "snapshot_id", "role", "value", "frame_path",
                    "frame_selectors", "frame_url", "cross_origin",
                    "sensitive", "checked_known", "selected", "visible"):
            if key in item:
                row[key] = item[key]
        row["enabled"] = node_flag(item, "enabled") if "enabled" in item else True
        if row.get("checkable") or "checkbox" in str(row.get("class") or "").lower() or row.get("role") in {"checkbox", "radio", "switch"}:
            row["checkable"] = True
            row["checked_known"] = node_flag(item, "checked_known") if "checked_known" in item else "checked" in item and item["checked"] is not None
        if is_system_ui_noise(row):
            continue
        out.append(row)
    return out


def rid_short(resource_id: str) -> str:
    rid = str(resource_id or "")
    return rid.split("/", 1)[-1] if "/" in rid else rid


def _cls_short(cls: str) -> str:
    return str(cls or "").rsplit(".", 1)[-1]


def flatten(nodes: list[dict[str, Any]]) -> str:
    from mino_nexus.navigation.geometry.nav_layout import is_status_bar_chrome_text

    lines: list[str] = []
    for node in nodes or []:
        if is_system_ui_noise(node):
            continue
        rid = rid_short(node.get("resource_id", ""))
        text = str(node.get("text") or "").strip()
        desc = str(node.get("content_desc") or "").strip()
        labels = [value for value in (text, desc) if value]
        if labels and all(is_status_bar_chrome_text(value) for value in labels):
            continue
        if not (rid or text or desc or node.get("node_ref") or node.get("editable")):
            continue
        bits = []
        if node.get("node_ref"):
            bits.append(f"ref={node['node_ref']}")
        if node.get("role"):
            bits.append(f"role={node['role']}")
        if node.get("enabled") is False:
            bits.append("disabled")
        if node.get("checkable"):
            bits.append(f"checked={bool(node.get('checked'))}" if node.get("checked_known", True) else "checked=unknown")
        if rid:
            bits.append(f"id={rid}")
        if text:
            bits.append(f"text={text}")
        if desc and desc != text:
            bits.append(f"desc={desc}")
        cls = _cls_short(node.get("class", ""))
        if cls:
            bits.append(f"cls={cls}")
        if node.get("clickable"):
            bits.append("clickable")
        if node.get("checkable"):
            bits.append("checkable")
        if node.get("checked"):
            bits.append("checked")
        if node.get("focused"):
            bits.append("focused")
        if node.get("editable"):
            bits.append("editable")
        lines.append(" ".join(bits))
        if len(lines) >= _MAX_TEXT_NODES:
            lines.append(f"...(+{max(0, len(nodes) - len(lines))} 个节点未列出)")
            break
    out = "\n".join(lines)
    return out if len(out) <= _MAX_TEXT_CHARS else out[:_MAX_TEXT_CHARS] + "\n...(截断)"


def _node_blob(node: dict[str, Any]) -> str:
    return "\n".join(
        str(node.get(k) or "") for k in ("resource_id", "text", "content_desc")
    )


def node_matches(node: dict[str, Any], cond: Any) -> bool:
    if isinstance(cond, str):
        cond = {"hierarchy_contains": cond}
    if not isinstance(cond, dict) or not cond:
        return False

    for key, want in cond.items():
        if want in (None, "", [], {}):
            continue
        if key == "hierarchy_contains":
            if str(want) not in _node_blob(node):
                return False
        elif key == "resource_id_regex":
            if not _search(str(want), str(node.get("resource_id") or "")):
                return False
        elif key == "text_eq":
            if str(node.get("text") or "").strip() != str(want).strip():
                return False
        elif key == "text_contains":
            if str(want) not in str(node.get("text") or ""):
                return False
        elif key == "content_desc_contains":
            if str(want) not in str(node.get("content_desc") or ""):
                return False
        elif key == "class_regex":
            if not _search(str(want), str(node.get("class") or "")):
                return False
        elif key == "clickable":
            if bool(node.get("clickable")) is not bool(want):
                return False
        else:
            return False
    return True


def _search(pattern: str, target: str) -> bool:
    try:
        return bool(re.search(pattern, target))
    except re.error:
        return False


def match_any(nodes: list[dict[str, Any]], conds: Any) -> Optional[dict[str, Any]]:
    for cond in conds or []:
        for node in nodes or []:
            if node_matches(node, cond):
                return node
    return None


def match_none(nodes: list[dict[str, Any]], conds: Any) -> bool:
    return match_any(nodes, conds) is None


def dom_structure_fingerprint(nodes: list[dict[str, Any]] | None) -> str:
    import hashlib

    parts: list[str] = []
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        cls = str(node.get("class") or "")[:48]
        b = int_list(node.get("bounds"), 4)
        parts.append(f"{cls}|{b}")
    if not parts:
        return ""
    parts.sort()
    raw = "\n".join(parts[:120]).encode("utf-8", errors="ignore")
    return hashlib.sha1(raw).hexdigest()[:16]


def screen_contains(nodes: list[dict[str, Any]], term: str) -> bool:
    needle = str(term or "").strip()
    if not needle:
        return False
    return any(needle in _node_blob(n) for n in nodes or [])


from mino_nexus.contract.ui_nodes import int_list, node_flag  # noqa: F401,E402
