from __future__ import annotations

from typing import Any

from mino_nexus.navigation.atlas.nav_fsm_store import CALIBRATE_MARK, DEFAULT_VERSION

DEFAULT_SCREENS: tuple[tuple[str, str], ...] = (
    ("page.home", "page"),
    ("page.list", "page"),
    ("page.detail", "page"),
    ("dialog.confirm", "dialog"),
)


def _identify_skeleton(state_id: str, kind: str) -> dict[str, Any]:
    signals: list[dict[str, Any]] = [
        {"signal": "text_landmarks", "any": [CALIBRATE_MARK], "none_of": []}
    ]
    if kind == "page" and state_id.startswith("page."):
        signals.append({"signal": "tab_bar", "match": {"selected": CALIBRATE_MARK}})
    return {"required": signals}


def _guard_skeleton() -> dict[str, Any]:
    return {
        "widget.primary": {
            "states": {
                "on": {
                    "guard_id": "primary.on",
                    "detect": {
                        "strength": CALIBRATE_MARK,
                        "match_any": [
                            {"hierarchy_contains": CALIBRATE_MARK},
                            {"resource_id_regex": CALIBRATE_MARK},
                        ],
                        "match_none": [],
                        "on_miss": "steer_only",
                    },
                    "tap_forbidden": [],
                    "tap_recommended": [],
                    "wiki_ref": "",
                },
                "off": {
                    "guard_id": "primary.off",
                    "detect": {
                        "strength": CALIBRATE_MARK,
                        "match_any": [{"hierarchy_contains": CALIBRATE_MARK}],
                        "match_none": [],
                        "on_miss": "steer_only",
                    },
                    "tap_allowed": [],
                },
            }
        }
    }


def _effect_assert_skeleton() -> dict[str, Any]:
    return {
        "within_ms": 8000,
        "require_any": [
            {"text_landmarks": [CALIBRATE_MARK]},
            {"resource_id_regex": CALIBRATE_MARK},
        ],
        "require_none": [],
        "state_delta": {},
    }


def build_template(
    app_id: str,
    *,
    project_id: str = "",
    version: str = DEFAULT_VERSION,
    screens: list[tuple[str, str]] | None = None,
    anchor_field: str = "case.nav_anchor.author_name",
) -> dict[str, Any]:
    rows = list(screens or DEFAULT_SCREENS)
    ids = [sid for sid, _ in rows]

    states = [
        {
            "id": sid,
            "kind": kind,
            "identify": _identify_skeleton(sid, kind),
            "guards": _guard_skeleton() if kind == "page" and sid != ids[0] else {},
            "wiki_ref": "",
        }
        for sid, kind in rows
    ]

    edges: list[dict[str, Any]] = []
    for i in range(len(ids) - 1):
        src, dst = ids[i], ids[i + 1]
        edge: dict[str, Any] = {
            "id": f"edge.{src.split('.')[-1]}_to_{dst.split('.')[-1]}",
            "kind": "nav",
            "from": src,
            "to": dst,
            "guard": {},
            "execute": {"steps": [CALIBRATE_MARK]},
            "effect_assert": _effect_assert_skeleton(),
            "on_fail": {},
            "scroll_into_view": {},
        }
        if i == 1:
            edge["guard"] = {
                "widget.primary": "on",
                "anchor": {"author_name": "{{" + anchor_field + "}}"},
            }
            edge["scroll_into_view"] = {
                "required": CALIBRATE_MARK,
                "anchor_match": {
                    "text_landmarks": ["{{" + anchor_field + "}}"],
                    "parent_resource_id_regex": CALIBRATE_MARK,
                },
                "max_swipes": 8,
                "direction": "up",
            }
        edges.append(edge)

    for cap in ("press_back", "close_dialog", "go_home", "restart_target_app"):
        edges.append(
            {
                "id": f"recover.{cap}",
                "kind": "recover",
                "from": "",
                "to": ids[0],
                "guard": {},
                "execute": {"steps": [f"recover_{cap}"]},
                "effect_assert": {},
                "on_fail": {},
                "scroll_into_view": {},
            }
        )

    return {
        "app_id": str(app_id or ""),
        "project_id": str(project_id or ""),
        "version": version,
        "meta": {
            "hierarchy_calibration": {
                "calibration_id": CALIBRATE_MARK,
                "evidence_rel_path": CALIBRATE_MARK,
                "account_id": CALIBRATE_MARK,
                "project_id": str(project_id or ""),
                "hierarchy_format": "accessibility_json",
                "hierarchy_result_key": "nodes",
                "follow_filled_detectable": CALIBRATE_MARK,
                "guard_recheck_on_anchor_hit": True,
                "anchor_on_first_screen": CALIBRATE_MARK,
            },
            "guard_catalog": [],
        },
        "test_data": {
            "lease_requirements": {},
            "anchor_field": anchor_field,
        },
    } | {"states": states, "edges": edges}


def pending_marks(doc: dict[str, Any]) -> list[str]:
    out: list[str] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, str):
            if CALIBRATE_MARK in node:
                out.append(path or "<root>")
        elif isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}.{k}" if path else str(k))
        elif isinstance(node, (list, tuple)):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]")

    walk(doc, "")
    return out
