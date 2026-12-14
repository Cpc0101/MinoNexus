from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from mino_nexus.core.paths import nav_calibration_dir
from mino_nexus.navigation.geometry.hierarchy_slots import HIERARCHY_FORMAT

MANIFEST_NAME = "manifest.json"
WALKTHROUGH_NAME = "walkthrough.json"
HIERARCHY_DIR = "hierarchy"


def new_calibration_id() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def start(
    app_id: str,
    *,
    project_id: str = "",
    account_id: str = "",
    calibration_id: str = "",
    hierarchy_result_key: str = "nodes",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cid = str(calibration_id or "").strip() or new_calibration_id()
    manifest = {
        "calibration_id": cid,
        "app_id": str(app_id or ""),
        "project_id": str(project_id or ""),
        "account_id": str(account_id or ""),
        "hierarchy_format": HIERARCHY_FORMAT,
        "hierarchy_result_key": str(hierarchy_result_key or "nodes"),
        "started_at": int(time.time()),
        "samples": [],
        **dict(extra or {}),
    }
    root = nav_calibration_dir(app_id, cid)
    _write_json(root / MANIFEST_NAME, manifest)
    _write_json(root / WALKTHROUGH_NAME, {"calibration_id": cid, "steps": []})
    return manifest


def append_step(
    app_id: str,
    calibration_id: str,
    *,
    step_key: str,
    hierarchy_text: str = "",
    nodes: list[dict[str, Any]] | None = None,
    run_id: str = "",
    case_id: str = "",
    turn_id: int = 0,
    note: str = "",
) -> dict[str, Any]:
    root = nav_calibration_dir(app_id, calibration_id)
    doc = _read_json(root / WALKTHROUGH_NAME, {"calibration_id": calibration_id, "steps": []})
    steps = list(doc.get("steps") or [])
    idx = len(steps) + 1
    rel = f"{HIERARCHY_DIR}/step_{idx:03d}.txt"

    body = hierarchy_text
    if not body and nodes is not None:
        from mino_nexus.navigation.geometry.hierarchy_slots import flatten

        body = flatten(nodes)
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body or "", encoding="utf-8")
    if nodes is not None:
        _write_json(root / HIERARCHY_DIR / f"step_{idx:03d}.json", nodes)

    step = {
        "step_key": str(step_key or f"W{idx}"),
        "index": idx,
        "run_id": str(run_id or ""),
        "case_id": str(case_id or ""),
        "turn_id": int(turn_id or 0),
        "hierarchy_rel_path": rel,
        "node_count": len(nodes or []),
        "note": str(note or ""),
        "at": int(time.time()),
    }
    steps.append(step)
    doc["steps"] = steps
    _write_json(root / WALKTHROUGH_NAME, doc)
    return step


def finish(app_id: str, calibration_id: str, *, conclusions: dict[str, Any] | None = None) -> dict[str, Any]:
    root = nav_calibration_dir(app_id, calibration_id)
    manifest = _read_json(root / MANIFEST_NAME, {})
    manifest.update(dict(conclusions or {}))
    manifest["finished_at"] = int(time.time())
    walkthrough = _read_json(root / WALKTHROUGH_NAME, {"steps": []})
    manifest["samples"] = [
        {k: s.get(k) for k in ("step_key", "index", "turn_id", "node_count", "hierarchy_rel_path")}
        for s in (walkthrough.get("steps") or [])
    ]
    _write_json(root / MANIFEST_NAME, manifest)
    return manifest


def read(app_id: str, calibration_id: str) -> dict[str, Any] | None:
    root = nav_calibration_dir(app_id, calibration_id)
    if not root.exists():
        return None
    return {
        "app_id": str(app_id or ""),
        "calibration_id": str(calibration_id or ""),
        "evidence_rel_path": f"nav/calibration/{app_id}/{calibration_id}",
        "manifest": _read_json(root / MANIFEST_NAME, {}),
        "walkthrough": _read_json(root / WALKTHROUGH_NAME, {"steps": []}),
    }


def read_step(app_id: str, calibration_id: str, index: int) -> str:
    path = nav_calibration_dir(app_id, calibration_id) / HIERARCHY_DIR / f"step_{int(index):03d}.txt"
    if not path.exists():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def list_calibrations(app_id: str) -> list[dict[str, Any]]:
    root = nav_calibration_dir(app_id)
    if not root.exists():
        return []
    rows: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), reverse=True):
        if not child.is_dir():
            continue
        manifest = _read_json(child / MANIFEST_NAME, {})
        walkthrough = _read_json(child / WALKTHROUGH_NAME, {"steps": []})
        rows.append(
            {
                "calibration_id": child.name,
                "account_id": str(manifest.get("account_id") or ""),
                "hierarchy_format": str(manifest.get("hierarchy_format") or ""),
                "started_at": int(manifest.get("started_at") or 0),
                "finished_at": int(manifest.get("finished_at") or 0),
                "step_count": len(walkthrough.get("steps") or []),
            }
        )
    return rows


def save_draft(app_id: str, doc: dict[str, Any], *, updated_by: str = "") -> dict[str, Any]:
    from mino_nexus.navigation.atlas import nav_fsm_store as store
    return store.save_draft(app_id, doc, updated_by=updated_by)


def read_draft(app_id: str) -> dict[str, Any] | None:
    from mino_nexus.navigation.atlas import nav_fsm_store as store
    return store.read_draft(app_id)


def delete_draft(app_id: str) -> bool:
    from mino_nexus.navigation.atlas import nav_fsm_store as store
    return store.delete(app_id, version=store.DRAFT_VERSION)


def promote_draft(app_id: str, *, updated_by: str = "") -> dict[str, Any]:
    from mino_nexus.navigation.atlas import nav_fsm_store as store

    return store.promote_draft(app_id, updated_by=updated_by)
