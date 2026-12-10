"""项目用例库。真源表 project_cases。"""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any, Literal

from mino_nexus.core.protocol import normalize_case_tags as _normalize_case_tags

ConflictAction = Literal["overwrite", "skip"]


def normalize_case_tags(value: Any) -> list[str]:
    """Normalize execution tags while keeping their display spelling stable."""
    return _normalize_case_tags(value)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _client_updated_at(raw):
    stamps = [raw[key] for key in ('expected_updated_at', 'updated_at') if raw.get(key) is not None]
    if len(stamps) == 2 and stamps[0] != stamps[1]:
        raise ValueError('case_revision_conflict')
    return stamps[0] if stamps else None


def _public(row) -> dict[str, Any]:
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


def allocate_case_id(project_id: str, *, db=None) -> str:
    from mino_nexus.core.database import session_scope
    from mino_nexus.core.ids import prefixed
    from mino_nexus.models.case import ProjectCase

    pid = str(project_id or "").strip()
    if not pid:
        raise ValueError("缺少 project_id")
    with (nullcontext(db) if db is not None else session_scope()) as db:
        for _ in range(32):
            cid = prefixed("case", 8)
            if db.query(ProjectCase.pk).filter_by(project_id=pid, case_id=cid).first() is None:
                return cid
    raise ValueError("无法分配用例编号")


def get_case_ids(project_id: str, case_ids: list[str]) -> list[str]:
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.case import ProjectCase

    with session_scope() as db:
        return [row[0] for row in db.query(ProjectCase.case_id).filter(
            ProjectCase.project_id == project_id, ProjectCase.case_id.in_(case_ids)).all()]


def list_case_page(project_id: str, *, limit: int, offset: int = 0, search: str = "", module: str = "",
                   app_id: str = "", result: str = "all") -> dict[str, Any]:
    from sqlalchemy import func, or_
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.case import ProjectCase
    from mino_nexus.casework.run_store import last_case_results

    results = last_case_results(app_id) if result != "all" else {}
    with session_scope() as db:
        base = db.query(ProjectCase).filter(ProjectCase.project_id == project_id)
        query = base
        if search:
            query = query.filter(or_(ProjectCase.case_id.contains(search, autoescape=True),
                                     ProjectCase.name.contains(search, autoescape=True),
                                     ProjectCase.module.contains(search, autoescape=True),
                                     ProjectCase.precondition.contains(search, autoescape=True)))
        if module:
            query = query.filter(func.coalesce(func.nullif(func.trim(ProjectCase.module), ""), "未分组") == module)
        if result == "failed":
            ids = [cid for cid, row in results.items() if str(row["status"] or "").lower() in ("fail", "failed", "error", "exception")]
            query = query.filter(ProjectCase.case_id.in_(ids))
        elif result == "never":
            query = query.filter(ProjectCase.case_id.not_in(list(results)))
        total = query.count()
        rows = query.order_by(ProjectCase.sort_index, ProjectCase.pk).limit(limit).offset(offset).all()
        cases = []
        for row in rows:
            public = _public(row)
            cases.append(
                {
                    "case_id": row.case_id,
                    "title": row.name or row.case_id,
                    "name": row.name or row.case_id,
                    "module": row.module or "",
                    "platform": row.platform or "",
                    "requirement_id": row.requirement_id or "",
                    "precondition": (row.precondition or "")[:2000],
                    "steps": [str(value)[:2000] for value in (row.steps or [])],
                    "expected": [str(value)[:2000] for value in (row.expected or [])],
                    "tags": normalize_case_tags(public.get("tags")),
                    "web_capabilities": list(public.get("web_capabilities") or []),
                    "meta": dict(public.get("meta") or {}),
                }
            )
        return {"cases": cases, "total": total, "limit": limit, "offset": offset, "project_id": project_id}


def case_modules(project_id: str) -> dict[str, Any]:
    from sqlalchemy import func
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.case import ProjectCase

    module = func.coalesce(func.nullif(func.trim(ProjectCase.module), ""), "未分组")
    with session_scope() as db:
        rows = db.query(module, func.count()).filter(ProjectCase.project_id == project_id).group_by(module).all()
        return {"items": [{"name": name, "count": count} for name, count in rows], "total": sum(row[1] for row in rows)}


def count_cases(project_id: str, requirement_id: str = "") -> int:
    from mino_nexus.core.database import SessionLocal, ensure_db
    from mino_nexus.models.case import ProjectCase

    pid = str(project_id or "").strip()
    if not pid:
        return 0
    ensure_db()
    db = SessionLocal()
    try:
        q = db.query(ProjectCase).filter(ProjectCase.project_id == pid)
        rid = str(requirement_id or "").strip()
        if rid:
            q = q.filter(ProjectCase.requirement_id == rid)
        return q.count()
    finally:
        db.close()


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
        return [_public(r) for r in rows]
    finally:
        db.close()


def find_similar_case(
    project_id: str,
    requirement_id: str,
    row: dict[str, Any],
) -> dict[str, Any] | None:
    """同需求下按名称（+ 模块）找内容相同的已有用例。无编号导入时防重复。"""
    name = str(row.get("name") or "").strip()
    if not name:
        return None
    from sqlalchemy import func, or_
    from mino_nexus.core.database import SessionLocal, ensure_db
    from mino_nexus.models.case import ProjectCase

    module = str(row.get("module") or "").strip()
    rid = str(requirement_id or "").strip()
    ensure_db()
    database = SessionLocal()
    try:
        case_name = func.coalesce(func.nullif(ProjectCase.name, ""), func.nullif(ProjectCase.extra["name"].as_string(), ""), ProjectCase.case_id)
        query = database.query(ProjectCase).filter(ProjectCase.project_id == str(project_id or "").strip(), func.trim(case_name) == name)
        if rid:
            query = query.filter(ProjectCase.requirement_id == rid)
        if module:
            case_module = func.trim(func.coalesce(func.nullif(ProjectCase.module, ""), ProjectCase.extra["module"].as_string(), ""))
            query = query.filter(or_(case_module == "", case_module == module))
        match = query.order_by(ProjectCase.sort_index, ProjectCase.pk).first()
        return _public(match) if match else None
    finally:
        database.close()


def get_case(project_id: str, case_id: str) -> dict[str, Any] | None:
    from mino_nexus.core.database import SessionLocal, ensure_db
    from mino_nexus.models.case import ProjectCase

    pid = str(project_id or "").strip()
    cid = str(case_id or "").strip()
    if not pid or not cid:
        return None
    ensure_db()
    db = SessionLocal()
    try:
        row = (
            db.query(ProjectCase)
            .filter(ProjectCase.project_id == pid, ProjectCase.case_id == cid)
            .first()
        )
        return _public(row) if row else None
    finally:
        db.close()


def _row_fields(
    raw: dict[str, Any],
    *,
    project_id: str,
    requirement_id: str,
    sort_index: int,
    force_recompile_resource_key: bool = False,
    compiled: bool = False,
    tags_fallback: Any = None,
) -> dict[str, Any]:
    from copy import deepcopy
    from mino_nexus.core.protocol import validate_web_capabilities

    raw = deepcopy(raw)
    cid = str(raw.get("case_id") or "").strip()
    raw["name"] = str(raw.get("name") or raw.get("title") or cid)
    raw["precondition"] = str(raw.get("precondition") or raw.get("pre") or "")
    for field in ("steps", "expected"):
        raw[field] = list(raw.get(field) or [])
        raw[field + "_raw"] = str(raw.get(field + "_raw") or "")
    raw["platform"] = str(raw.get("platform") or "")
    raw["web_capabilities"] = validate_web_capabilities(raw.get("web_capabilities", []))
    if raw["platform"] != "web" and raw["web_capabilities"]:
        raise ValueError("web_capability_platform_invalid")
    raw["meta"] = dict(raw.get("meta") or {})
    raw["tags"] = normalize_case_tags(
        raw.get("tags") if "tags" in raw and raw.get("tags") is not None else tags_fallback
    )
    if force_recompile_resource_key:
        raw.pop("resource_key", None)
        raw["meta"].pop("resource_key", None)
    cid = str(raw.get("case_id") or "").strip()
    extra = dict(raw)
    extra.pop("expected_updated_at", None)
    extra.pop("updated_at", None)
    return dict(
        case_id=cid,
        project_id=project_id,
        requirement_id=requirement_id or str(raw.get("requirement_id") or ""),
        name=str(raw.get("name") or raw.get("title") or cid),
        module=str(raw.get("module") or ""),
        platform=str(raw.get("platform") or ""),
        aspect=str(raw.get("aspect") or "正向"),
        precondition=str(raw.get("precondition") or raw.get("pre") or ""),
        steps=list(raw.get("steps") or []),
        expected=list(raw.get("expected") or []),
        steps_raw=str(raw.get("steps_raw") or ""),
        expected_raw=str(raw.get("expected_raw") or ""),
        point_ids=[str(x) for x in (raw.get("point_ids") or []) if str(x).strip()],
        source=str(raw.get("source") or "generated"),
        extra=extra,
        sort_index=int(raw.get("index") if raw.get("index") is not None else sort_index),
        updated_at=_now(),
    )


def _persist_fields(db, fields, obj=None, *, origin=None, expected_updated_at=None):
    from mino_nexus.models.case import ProjectCase
    previous = _public(obj) if obj is not None else None
    extra = fields['extra']
    if obj is not None and expected_updated_at is not None and expected_updated_at != obj.updated_at:
        raise ValueError('case_revision_conflict')
    lifecycle = (obj.extra or {}).get('lifecycle', 'active') if obj is not None else 'active'
    if lifecycle == 'deprecated':
        raise ValueError('standard_case_restore_required')
    frozen = ((obj.extra or {}).get('standard') if obj is not None else None)
    standardized = bool(frozen or extra.get('standard_profile_id') or obj is None and fields.get('source') != 'bound_source')
    if extra.get('lifecycle', 'active') != lifecycle and (standardized or extra.get('lifecycle') != 'deprecated'):
        raise ValueError('standard_case_requires_revisioned_lifecycle')
    if standardized:
        if obj is not None and not expected_updated_at:
            raise ValueError('case_revision_conflict')
        from mino_nexus.casework.quality_standards import resolve
        from mino_nexus.contract.quality_standards import validate, case_content
        from mino_nexus.platform.identity import require_user_id
        profile = frozen or resolve(db, fields['project_id'], require_user_id(), 'case', extra.get('standard_profile_id', ''), extra.get('standard_profile_revision'))
        result = validate(profile, case_content({**extra, **fields}, profile), 'update' if obj else 'create', extra.get('standard_reason', ''))
        if not result['valid']:
            raise ValueError('standard_validation_failed:' + str(result['issues']))
        extra['standard'], extra['standard_validation'] = profile, result
    binding = (obj.extra or {}).get("source_binding") if obj is not None else None
    fields["extra"].pop("source_binding", None)
    if binding:
        from mino_nexus.models.case_source import CaseSource
        source = db.get(CaseSource, binding["source_id"])
        mapped = set((source.configuration if source else {}).get("columns") or {}) - {"external_case_no"}
        if source is None or any(getattr(obj, key) != fields[key] for key in mapped):
            raise ValueError("source_bound_fields_readonly")
        fields["extra"]["source_binding"] = dict(binding)
    if previous is not None:
        from copy import deepcopy
        previous["meta"] = deepcopy((obj.extra or {}).get("meta") or {})
    if obj is None:
        obj = ProjectCase(**fields)
        db.add(obj)
    else:
        for key, value in fields.items():
            setattr(obj, key, value)
    db.flush()
    return obj

def save_case(project_id: str, row: dict[str, Any], *, requirement_id: str = "") -> dict[str, Any]:
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.case import ProjectCase

    pid = str(project_id or "").strip()
    if not pid:
        raise ValueError("缺少 project_id")
    cid = str(row.get("case_id") or "").strip()
    if not cid:
        cid = allocate_case_id(pid)
        row = {**row, "case_id": cid}
    rid = str(requirement_id or row.get("requirement_id") or "").strip()
    existing = get_case(pid, cid)
    pre_new = str(row.get("precondition") or row.get("pre") or "").strip()
    pre_old = str((existing or {}).get("precondition") or "").strip()
    force_rk = bool(existing and pre_new != pre_old and "resource_key" not in row)
    fields = _row_fields(
        row,
        project_id=pid,
        requirement_id=rid,
        sort_index=int(row.get("index") or 0),
        force_recompile_resource_key=force_rk,
        tags_fallback=(existing or {}).get("tags") if "tags" not in row else None,
    )
    from sqlalchemy import text
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        obj = db.query(ProjectCase).filter_by(project_id=pid, case_id=cid).one_or_none()
        # Preparation happened before the lock; reject concurrent source saves.
        if (existing is None) != (obj is None) or (obj is not None and obj.updated_at != existing.get("updated_at")):
            raise ValueError("case_revision_conflict")
        _persist_fields(db, fields, obj, expected_updated_at=_client_updated_at(row))
    saved = get_case(pid, cid)
    return saved or {**row, "case_id": cid, "project_id": pid, "requirement_id": rid}


def upsert_cases(
    project_id: str,
    requirement_id: str,
    rows: list[dict[str, Any]],
    *,
    replace: bool = False,
) -> list[dict[str, Any]]:
    """LLM / 配置回写。replace=True 时整需求替换。"""
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.case import ProjectCase

    pid = str(project_id or "").strip()
    rid = str(requirement_id or "").strip()
    if not pid:
        raise ValueError("缺少 project_id")
    incoming = [x for x in rows if isinstance(x, dict) and str(x.get("case_id") or "").strip()]
    if replace and rid and not incoming:
        return list_cases(pid, rid)
    from sqlalchemy import text
    expected_rows = {raw["case_id"]: get_case(pid, raw["case_id"]) for raw in incoming}
    prepared = [
        _row_fields(
            raw,
            project_id=pid,
            requirement_id=rid,
            sort_index=i,
            tags_fallback=(expected_rows.get(raw["case_id"]) or {}).get("tags")
            if "tags" not in raw else None,
        )
        for i, raw in enumerate(incoming)
    ]
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        for fields in prepared:
            current = db.query(ProjectCase).filter_by(project_id=pid, case_id=fields["case_id"]).one_or_none()
            expected = expected_rows[fields["case_id"]]
            if (current is None) != (expected is None) or current is not None and current.updated_at != expected["updated_at"]:
                raise ValueError("case_revision_conflict")
        incoming_ids = {fields["case_id"] for fields in prepared}
        if replace and rid:
            for old in db.query(ProjectCase).filter_by(project_id=pid, requirement_id=rid).all():
                if old.case_id not in incoming_ids and not (old.extra or {}).get("source_binding"):
                    if (old.extra or {}).get("standard"):
                        raise ValueError("standard_case_requires_revisioned_archive")
                    db.delete(old)
        for fields, raw in zip(prepared, incoming):
            obj = db.query(ProjectCase).filter_by(project_id=pid, case_id=fields["case_id"]).one_or_none()
            _persist_fields(db, fields, obj, origin={"kind": "upsert"}, expected_updated_at=_client_updated_at(raw))
    return list_cases(pid, rid)


def apply_import_row(
    project_id: str,
    requirement_id: str,
    row: dict[str, Any],
    *,
    on_conflict: ConflictAction = "skip",
    compiled: bool = False,
) -> tuple[str, dict[str, Any] | None]:
    """Legacy callers share the same transactional write path."""
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    prepared = prepare_import_row(project_id, requirement_id, row, on_conflict=on_conflict, compiled=compiled)
    if prepared.get("status") == "skipped":
        return "skipped", get_case(project_id, prepared["case_id"])
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        return apply_prepared_import(db, prepared)


def prepare_import_row(project_id, requirement_id, row, *, on_conflict="skip", compiled=False, expected_updated_at=None):
    payload = dict(row)
    case_id = str(payload.get("case_id") or "").strip()
    existing = get_case(project_id, case_id) if case_id else find_similar_case(project_id, requirement_id, payload)
    if existing and on_conflict == "skip":
        return {"status": "skipped", "case_id": existing["case_id"]}
    if existing and compiled and expected_updated_at is None:
        raise ValueError("import_target_changed")
    if existing and expected_updated_at is not None and existing.get("updated_at") != expected_updated_at:
        raise ValueError("import_target_changed")
    case_id = str(existing["case_id"]) if existing else case_id or allocate_case_id(project_id)
    payload.update(case_id=case_id, source=payload.get("source") or "import")
    fields = _row_fields(payload, project_id=project_id, requirement_id=requirement_id,
        sort_index=int(payload.get("index") or (existing or {}).get("index") or 0), compiled=compiled,
        tags_fallback=(existing or {}).get("tags") if "tags" not in payload else None)
    return {"fields": fields, "expected_updated_at": existing.get("updated_at") if existing else None,
            "client_updated_at": expected_updated_at if expected_updated_at is not None else _client_updated_at(payload),
            "expected_exists": bool(existing)}


def apply_prepared_import(database, prepared):
    from copy import deepcopy
    from mino_nexus.models.case import ProjectCase

    fields = deepcopy(prepared["fields"])
    existing = database.query(ProjectCase).filter_by(project_id=fields["project_id"], case_id=fields["case_id"]).one_or_none()
    if bool(existing) != prepared["expected_exists"] or existing and existing.updated_at != prepared["expected_updated_at"]:
        raise ValueError("import_target_changed")
    status = "updated" if existing is not None else "created"
    existing = _persist_fields(database, fields, existing, origin=prepared.get("origin") or {"kind": "import"},
                               expected_updated_at=prepared.get("client_updated_at"))
    return status, _public(existing)


def delete_case(project_id: str, case_id: str) -> bool:
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.case import ProjectCase

    pid = str(project_id or "").strip()
    cid = str(case_id or "").strip()
    if not pid or not cid:
        return False
    with session_scope() as db:
        obj = (
            db.query(ProjectCase)
            .filter(ProjectCase.project_id == pid, ProjectCase.case_id == cid)
            .first()
        )
        if obj is None:
            return False
        if (obj.extra or {}).get('standard'):
            raise ValueError('standard_case_requires_revisioned_archive')
        if (obj.extra or {}).get("source_binding"):
            raise ValueError("source_bound_fields_readonly")
        from mino_nexus.models.case_platform_script import CasePlatformScript
        from mino_nexus.models.case_script import CaseScript

        db.query(CaseScript).filter(CaseScript.project_id == pid, CaseScript.case_id == cid).delete()
        db.query(CasePlatformScript).filter(
            CasePlatformScript.project_id == pid, CasePlatformScript.case_id == cid,
        ).delete()
        db.delete(obj)
        db.flush()
    return True


def delete_cases(project_id: str, case_ids: list[str]) -> int:
    removed = 0
    for cid in case_ids:
        if delete_case(project_id, str(cid or "").strip()):
            removed += 1
    return removed
