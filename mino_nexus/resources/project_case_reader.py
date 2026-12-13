"""已授权项目的用例行投影与列表读取。保持需求筛选和库内顺序。"""
from __future__ import annotations

from typing import Any

from mino_nexus.core.protocol import normalize_case_tags as _normalize_case_tags


def normalize_case_tags(value: Any) -> list[str]:
    """Normalize execution tags while keeping their display spelling stable."""
    return _normalize_case_tags(value)


def public_case(row) -> dict[str, Any]:
    extra = dict(row.extra or {}) if isinstance(row.extra, dict) else {}
    out = {
        **extra,
        "case_id": row.case_id,
        "project_id": row.project_id,
        "name": row.name or extra.get("name") or row.case_id,
        "module": row.module or extra.get("module") or "",
        "platform": row.platform or extra.get("platform") or "",
        "aspect": row.aspect or extra.get("aspect") or "正向",
        "precondition": row.precondition or extra.get("precondition") or "",
        "steps": list(row.steps or extra.get("steps") or []),
        "expected": list(row.expected or extra.get("expected") or []),
        "steps_raw": row.steps_raw or extra.get("steps_raw") or "",
        "expected_raw": row.expected_raw or extra.get("expected_raw") or "",
        "point_ids": list(row.point_ids or extra.get("point_ids") or []),
        "source": row.source or extra.get("source") or "",
        "requirement_id": row.requirement_id or extra.get("requirement_id") or "",
        "tags": normalize_case_tags(extra.get("tags")),
        "index": row.sort_index,
        "updated_at": row.updated_at or "",
    }
    return out


def list_cases(project_id: str, requirement_id: str = "") -> list[dict[str, Any]]:
    from mino_nexus.core.database import SessionLocal, ensure_db
    from mino_nexus.models.case import ProjectCase

    pid = str(project_id or "").strip()
    if not pid:
        return []
    ensure_db()
    db = SessionLocal()
    try:
        q = db.query(ProjectCase).filter(ProjectCase.project_id == pid)
        rid = str(requirement_id or "").strip()
        if rid:
            q = q.filter(ProjectCase.requirement_id == rid)
        rows = q.order_by(ProjectCase.sort_index, ProjectCase.pk).all()
        return [public_case(r) for r in rows]
    finally:
        db.close()
