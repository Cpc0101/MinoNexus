from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager
import time

from sqlalchemy import text

from mino_nexus.core.database import session_scope
from mino_nexus.core.ids import prefixed
from mino_nexus.models.case import ProjectCase
from mino_nexus.models.case_source import CaseSource, CaseSourceRead, CaseSourceRow
from mino_nexus.core.stable_digest import digest, now
from mino_nexus.platform.project_guard import owned

FIELDS = {"name", "precondition", "steps_raw", "expected_raw", "platform", "module"}


def view(row):
    return {key: deepcopy(getattr(row, key)) for key in (
        "source_id", "project_id", "requirement_id", "generation", "kind", "configuration",
        "active_read_id", "failures", "last_receipt")}


def _get(db, project_id, source_id, *, write=True):
    actor = owned(db, project_id, write=write)
    row = db.get(CaseSource, source_id)
    if row is None or row.project_id != project_id or row.owner_user_id != actor:
        raise ValueError("source_missing")
    return row


def validate_configuration(kind, config):
    config = deepcopy(config)
    if kind == "case_api":
        from mino_nexus.casework.case_source_api import configuration
        return configuration(config)
    if kind not in {"file", "sheets", "upload"}:
        raise ValueError("source_kind_invalid")
    if not isinstance(config.get("columns"), dict) or not {"external_case_no", "steps_raw", "expected_raw"} <= set(config["columns"]):
        raise ValueError("source_column_mapping_required")
    if set(config["columns"]) - FIELDS - {"external_case_no"}:
        raise ValueError("source_column_mapping_invalid")
    if any(type(value) is not int or not 0 <= value < 256 for value in config["columns"].values()):
        raise ValueError("source_column_mapping_invalid")
    if type(config.get("header_rows", 1)) is not int or not 0 <= config.get("header_rows", 1) <= 100:
        raise ValueError("source_header_rows_invalid")
    if kind != "upload" and not str(config.get("node_id") or "").strip():
        raise ValueError("source_node_required")
    if kind == "file" and not str(config.get("path") or "").strip():
        raise ValueError("source_file_path_required")
    if kind == "sheets" and any(not config.get(key) for key in ("spreadsheet_token", "sheet_id", "range")):
        raise ValueError("source_sheets_range_required")
    return config


@contextmanager
def _write_transaction(db=None):
    if db is not None:
        yield db
    else:
        with session_scope() as own:
            own.execute(text('BEGIN IMMEDIATE'))
            yield own


def save(project_id, body, source_id="", *, db=None):
    configuration = validate_configuration(body.kind, body.configuration)
    requirement_id = str(getattr(body, "requirement_id", "") or "").strip()
    with _write_transaction(db) as db:
        actor = owned(db, project_id)
        if requirement_id:
            from mino_nexus.resources import requirement_store
            requirement_store.get(db, project_id, requirement_id)
        conflict = None
        if requirement_id:
            query = db.query(CaseSource).filter_by(project_id=project_id, requirement_id=requirement_id)
            if source_id:
                query = query.filter(CaseSource.source_id != source_id)
            conflict = query.first()
        if conflict is not None:
            raise ValueError("source_requirement_conflict")
        if configuration.get("app_id"):
            from mino_nexus.models.project import App
            app = db.get(App, configuration["app_id"])
            if app is None or app.project_id != project_id:
                raise ValueError("source_app_scope_mismatch")
        if body.kind != "upload":
            from mino_nexus.resources.node_registry import get_registry
            node = get_registry().get_node(configuration["node_id"])
            if node is None or node.owner_user_id != actor:
                raise ValueError("source_node_scope_mismatch")
        if source_id:
            row = _get(db, project_id, source_id)
            if row.generation != body.expected_generation:
                raise ValueError("source_generation_conflict")
            rebinding = row.kind != body.kind or row.configuration != configuration
            prior_requirement = str(row.requirement_id or "")
            requirement_rebinding = prior_requirement != requirement_id and (prior_requirement or requirement_id)
            if (rebinding or requirement_rebinding) and not body.confirm_rebind:
                raise ValueError("source_rebind_confirmation_required")
            if rebinding:
                row.generation += 1
                row.active_read_id, row.read_lease_until = "", 0
        else:
            row = CaseSource(source_id=prefixed("src"), project_id=project_id,
                owner_user_id=actor, generation=1)
            db.add(row)
        row.kind, row.configuration, row.requirement_id = body.kind, configuration, requirement_id
        db.flush()
        return view(row)


def listing(project_id, *, summary=False, limit=20, offset=0, source_id='', requirement_id='',
            spreadsheet_token='', sheet_id=''):
    with session_scope() as db:
        actor = owned(db, project_id, write=False)
        query = db.query(CaseSource).filter_by(project_id=project_id, owner_user_id=actor)
        if source_id:
            query = query.filter_by(source_id=source_id)
        if requirement_id:
            query = query.filter_by(requirement_id=requirement_id)
        rows = query.order_by(CaseSource.source_id).all()
        rows = [r for r in rows if (not spreadsheet_token or
                (r.configuration or {}).get('spreadsheet_token') == spreadsheet_token) and
                (not sheet_id or (r.configuration or {}).get('sheet_id') == sheet_id)]
        if not summary:
            return {'items': [view(row) for row in rows]}
        total = len(rows)
        items = []
        for row in rows[offset:offset + limit]:
            item = view(row)
            receipt = item['last_receipt'] or {}
            units = receipt.get('units') or []
            item['last_receipt'] = {k: receipt[k] for k in ('read_id', 'generation', 'complete',
                'rows', 'content_hash', 'snapshot_id', 'reason_code') if k in receipt}
            item['last_receipt'].update(units_count=len(units), units_preview=units[:3],
                units_complete=len(units) <= 3)
            item['identity'] = _canonical_source(row)
            items.append(item)
        next_offset = offset + len(items)
        return {'items': items, 'total': total, 'offset': offset, 'limit': limit,
                'next_offset': next_offset, 'has_more': next_offset < total,
                'response_complete': next_offset >= total,
                'scope_manifest': False,
                'instruction': 'Match source identity, not list order or unit count. '
                               'Follow next_offset; only a successful source read locks the full scope.'}


def discover(project_id, config, operation):
    from mino_nexus.casework.case_source_api import configuration
    from mino_nexus.casework.case_source_transport import read_source
    if operation not in {"projects", "sessions"}:
        raise ValueError("source_api_operation_invalid")
    config = configuration(config, operation=operation)
    with session_scope() as db:
        actor = owned(db, project_id)
    result = read_source({"configuration": config, "kind": "case_api", "owner_user_id": actor,
        "source_id": prefixed("src"), "read_id": prefixed("read"), "generation": 1}, operation=operation)
    if result.get("complete") is not True or not isinstance(result.get("options"), list) or len(result["options"]) > 10000:
        raise ValueError("source_api_payload_invalid")
    from mino_nexus.casework.case_source_api import identifier, origin
    options = []
    for option in result["options"]:
        if not isinstance(option, dict) or not isinstance(option.get("label"), str):
            raise ValueError("source_api_payload_invalid")
        options.append({"id": identifier(option.get("id")), "label": option["label"][:500]})
    service_url = origin(result.get("service_url"))
    if config.get("service_url") and config["service_url"] != service_url:
        raise ValueError("source_api_service_mismatch")
    return {"items": options, "service_url": service_url}


def history(project_id, source_id, *, limit=50, offset=0):
    with session_scope() as db:
        row = _get(db, project_id, source_id, write=False)
        query = db.query(CaseSourceRead).filter_by(source_id=source_id)
        reads = query.order_by(CaseSourceRead.created_at.desc(), CaseSourceRead.read_id).offset(offset).limit(limit).all()
        mappings = db.query(CaseSourceRow).filter_by(source_id=source_id).order_by(CaseSourceRow.id).offset(offset).limit(limit).all()
        return {"source": view(row), "total": query.count(), "limit": limit, "offset": offset,
            "reads": [{key: deepcopy(getattr(read, key)) for key in ("read_id", "generation", "status", "created_at", "finished_at", "receipt")} for read in reads],
            "rows": [{key: deepcopy(getattr(item, key)) for key in ("external_case_no", "case_id", "source_position", "retired_candidate", "detached")} for item in mappings]}


def _canonical_source(source):
    """Derive the Agent-visible source identity without trusting Agent input."""
    config = source.configuration or {}
    if source.kind == "file":
        reference = str(config.get("path") or "")
    elif source.kind == "upload" and config.get("native"):
        reference = config["native"]["reference"]
    elif source.kind == "sheets":
        reference = f"{config.get('spreadsheet_token', '')}#{config.get('sheet_id', '')}!{config.get('range', '')}"
    elif source.kind == "case_api":
        reference = str(config.get("remote_project_id") or config.get("service_url") or config.get("node_id") or "")
    else:
        reference = source.source_id
    out = {
        "source_id": source.source_id,
        "kind": source.kind,
        "requirement_id": str(getattr(source, "requirement_id", "") or ""),
        "reference": reference,
        "revision": str((config.get("native") or {}).get("revision") or source.generation),
        "content_hash": source.content_digest,
    }
    if config.get('native'):
        out['provider'] = config['native']['provider']
    for key in ("spreadsheet_token", "sheet_id", "range"):
        if config.get(key):
            out[key] = str(config[key])
    return out


def _resolve_successful_read(db, read_id, owner_user_id):
    """Resolve a successful read against one caller-owned transaction."""
    read_id = str(read_id or "").strip()
    owner = str(owner_user_id or "").strip()
    if not read_id or not owner:
        raise ValueError("source_read_required")
    read = db.get(CaseSourceRead, read_id)
    if read is None:
        raise ValueError("source_read_missing")
    source = db.get(CaseSource, read.source_id)
    if source is None or source.owner_user_id != owner:
        raise ValueError("source_read_scope_mismatch")
    actor = owned(db, source.project_id, write=False)
    if actor != owner or actor != source.owner_user_id:
        raise ValueError("source_read_scope_mismatch")
    if read.status != "succeeded" or read.generation != source.generation:
        raise ValueError("source_read_not_current_success")
    receipt = deepcopy(read.receipt or {})
    if receipt.get("source_id") != source.source_id or receipt.get("read_id") != read.read_id:
        raise ValueError("source_read_identity_mismatch")
    if receipt.get("complete") is not True:
        raise ValueError("source_read_incomplete")
    if receipt.get("generation") != source.generation:
        raise ValueError("source_read_generation_mismatch")
    content_hash = str(receipt.get("content_hash") or "")
    if not content_hash or content_hash != source.content_digest:
        raise ValueError("source_read_content_hash_mismatch")
    rows = db.query(CaseSourceRow).filter(
        CaseSourceRow.source_id == source.source_id,
        CaseSourceRow.detached == 0,
        CaseSourceRow.retired_candidate == 0,
    ).all()
    expected_units = sorted(str(item.external_case_no) for item in rows)
    receipt_units = receipt.get("units")
    if (
        not isinstance(receipt_units, list)
        or any(type(item) is not str or not item for item in receipt_units)
        or sorted(receipt_units) != expected_units
    ):
        raise ValueError("source_read_units_mismatch")
    from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
    snapshot = db.get(CaseSourceSnapshot, read_id)
    case_sources = {}
    source_positions = {}
    if snapshot is None or snapshot.content_hash != content_hash or snapshot.source_id != source.source_id or snapshot.project_id != source.project_id:
        raise ValueError('source_read_snapshot_required')
    if snapshot is not None:
        for item in snapshot.rows:
            fields = item['fields']
            source_text = {'case_id': item['number'], 'preconditions': str(fields.get('precondition') or '').strip(),
                           'steps': str(fields.get('steps_raw') or '').strip(), 'expectations': str(fields.get('expected_raw') or '').strip()}
            case_sources[item['number']] = {'text': source_text, 'text_hash': digest(source_text)}
            source_positions[item['number']] = item.get('position') or {}
    if set(case_sources) != set(expected_units):
        raise ValueError('source_read_snapshot_units_mismatch')
    return {
        "project_id": source.project_id,
        "source_id": source.source_id,
        "read_id": read.read_id,
        "generation": source.generation,
        "content_hash": content_hash,
        "kind": source.kind,
        "requirement_id": str(getattr(source, "requirement_id", "") or ""),
        "source": _canonical_source(source),
        "expected_units": expected_units,
        "receipt": receipt,
        "case_sources": case_sources,
        "source_positions": source_positions,
    }


def resolve_successful_read(read_id, owner_user_id, *, db=None):
    """Return the authoritative source snapshot bound to one successful read.

    Callers that already hold a write transaction pass ``db`` so source
    validation and workflow creation observe the same generation.
    """
    if db is not None:
        return _resolve_successful_read(db, read_id, owner_user_id)
    with session_scope() as own_db:
        return _resolve_successful_read(own_db, read_id, owner_user_id)


def claim(project_id, source_id, expected_generation, *, db=None):
    with _write_transaction(db) as db:
        row = _get(db, project_id, source_id)
        if row.generation != expected_generation:
            raise ValueError("source_generation_conflict")
        if row.active_read_id and row.read_lease_until > time.time():
            raise ValueError("source_read_in_progress")
        if row.active_read_id:
            previous = db.get(CaseSourceRead, row.active_read_id)
            if previous and previous.status == "reading":
                previous.status, previous.finished_at = "interrupted", now()
                previous.receipt = {"reason_code": "source_read_lease_expired"}
        read_id = prefixed("read")
        db.add(CaseSourceRead(read_id=read_id, source_id=source_id, generation=row.generation,
            status="reading", created_at=now()))
        row.active_read_id, row.read_lease_until = read_id, time.time() + 180
        db.flush()
        return {**view(row), "read_id": read_id, "owner_user_id": row.owner_user_id}


def normalize_table(table, configuration):
    if not isinstance(table, list) or len(table) > 10000:
        raise ValueError("source_table_size_invalid")
    rows, seen = [], set()
    columns = configuration["columns"]
    for position, values in enumerate(table[configuration.get("header_rows", 1):], configuration.get("header_rows", 1) + 1):
        if not isinstance(values, list) or len(values) > 256:
            raise ValueError("source_row_invalid")
        if not any(value is not None and str(value).strip() for value in values):
            continue
        number_index = columns["external_case_no"]
        number = values[number_index] if number_index < len(values) else None
        if not isinstance(number, str) or not number.strip() or number != number.strip():
            raise ValueError("source_stable_text_case_number_required")
        if number in seen:
            raise ValueError("source_duplicate_case_number")
        seen.add(number)
        fields = {}
        for key, index in columns.items():
            if key == "external_case_no":
                continue
            value = values[index] if index < len(values) else ""
            if value is not None and not isinstance(value, (str, int, float, bool)):
                raise ValueError("source_cell_invalid")
            fields[key] = str(value) if value is not None else ""
            if len(fields[key]) > 60000:
                raise ValueError("source_cell_too_large")
        fields.setdefault("platform", configuration.get("default_platform", ""))
        if fields["platform"] not in {"", "web", "android", "ios", "mac", "win", "linux", "api"}:
            raise ValueError("source_platform_invalid")
        fields.setdefault("name", number)
        fields.update(app_id=configuration.get("app_id", ""))
        import re
        match = re.match(r"[A-Z]+([0-9]+):", configuration.get("range") or "")
        row_offset = int(match[1]) - 1 if match else 0
        rows.append({"number": number, "fields": fields, "position": {"row": position + row_offset,
            "sheet_id": configuration.get("sheet_id") or configuration.get("worksheet", "")}})
    return rows


def finish(snapshot, result=None, *, error_code="", db=None):
    rows = None
    if not error_code:
        try:
            if not result or result.get("complete") is not True:
                raise ValueError("source_read_incomplete")
            if snapshot["kind"] == "case_api":
                from mino_nexus.casework.case_source_api import normalize
                rows = normalize(result.get("records"), snapshot["configuration"])
            else:
                rows = normalize_table(result.get("table"), snapshot["configuration"])
        except (ValueError, TypeError) as exc:
            error_code = str(exc) if isinstance(exc, ValueError) else "source_result_invalid"
    with _write_transaction(db) as db:
        source = db.get(CaseSource, snapshot["source_id"])
        read = db.get(CaseSourceRead, snapshot["read_id"])
        if read is None:
            raise ValueError("source_read_missing")
        if read.status != "reading":
            return deepcopy(read.receipt)
        current = bool(source and source.active_read_id == read.read_id and source.generation == snapshot["generation"]
            and source.read_lease_until > time.time() and source.owner_user_id == snapshot["owner_user_id"])
        if not current:
            read.status, read.finished_at, read.receipt = "superseded", now(), {"reason_code": "source_generation_changed"}
            return deepcopy(read.receipt)
        owned(db, source.project_id)
        source.active_read_id, source.read_lease_until = "", 0
        read.finished_at = now()
        if error_code:
            source.failures += 1
            read.status, read.receipt = "failed", {"read_id": read.read_id, "reason_code": error_code}
        else:
            from mino_nexus.casework.case_store import _public
            existing = {item.external_case_no: item for item in db.query(CaseSourceRow).filter_by(source_id=source.source_id)}
            changes, jobs, seen = [], [], set()
            for item in rows:
                number, fields = item["number"], item["fields"]
                seen.add(number)
                mapping = existing.get(number)
                if mapping and mapping.detached:
                    continue
                content = digest(fields)
                if mapping:
                    mapping.retired_candidate = 0
                    mapping.source_position = item["position"]
                    case = db.query(ProjectCase).filter_by(project_id=source.project_id, case_id=mapping.case_id).one_or_none()
                    if mapping.content_digest == content and case and ((case.extra or {}).get("source_binding") or {}).get("generation") == source.generation:
                        case.extra = {**(case.extra or {}), "source_binding": {
                            **case.extra["source_binding"], "position": item["position"], "read_id": read.read_id}}
                        continue
                    if case is None:
                        raise ValueError("source_bound_case_missing")
                    previous = _public(case)
                else:
                    from mino_nexus.casework.case_store import allocate_case_id
                    case = ProjectCase(case_id=allocate_case_id(source.project_id, db=db), project_id=source.project_id,
                        sort_index=0, extra={}, steps=[], expected=[])
                    db.add(case)
                    db.flush()
                    previous = None
                    mapping = CaseSourceRow(source_id=source.source_id, external_case_no=number, case_id=case.case_id,
                        content_digest=content, source_position=item["position"])
                    db.add(mapping)
                for key, value in fields.items():
                    if key != "app_id":
                        setattr(case, key, value)
                case.steps, case.expected = [], []
                case.source, case.updated_at = "bound_source", now()
                case.extra = {**(case.extra or {}), "app_id": fields["app_id"], "source_binding": {
                    "source_id": source.source_id, "generation": source.generation,
                    "external_case_no": number, "read_id": read.read_id, "position": item["position"]}}
                mapping.content_digest = content
                changes.append(case.case_id)
            retired = []
            for number, mapping in existing.items():
                if number not in seen and not mapping.detached:
                    mapping.retired_candidate = 1
                    retired.append(mapping.case_id)
            source.failures = 0
            source.content_digest = digest(sorted((item["number"], digest(item["fields"])) for item in rows))
            db.flush()
            units = sorted({item.external_case_no for item in db.query(CaseSourceRow).filter(
                CaseSourceRow.source_id == source.source_id,
                CaseSourceRow.detached == 0,
                CaseSourceRow.retired_candidate == 0,
            ).all()})
            read.status, read.receipt = "succeeded", {"source_id": source.source_id,
                "read_id": read.read_id, "generation": source.generation, "units": units,
                "content_hash": source.content_digest,
                "rows": len(rows), "changed_case_ids": changes, "retired_candidates": retired,
                "jobs": jobs, "complete": True, "empty_snapshot": not rows}
        if read.status == 'succeeded':
            from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
            from mino_nexus.contract.quality import bounded
            db.add(CaseSourceSnapshot(read_id=read.read_id, project_id=source.project_id,
                source_id=source.source_id, generation=source.generation,
                content_hash=source.content_digest, configuration=deepcopy(source.configuration),
                rows=bounded(deepcopy(rows)), created_at=now()))
            read.receipt = {**read.receipt, 'snapshot_id': read.read_id}
        source.last_receipt = deepcopy(read.receipt)
        return deepcopy(read.receipt)


def detach(project_id, source_id, case_id, expected_generation):
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        source = _get(db, project_id, source_id)
        if source.generation != expected_generation:
            raise ValueError("source_generation_conflict")
        mapping = db.query(CaseSourceRow).filter_by(source_id=source_id, case_id=case_id).one_or_none()
        case = db.query(ProjectCase).filter_by(project_id=project_id, case_id=case_id).one_or_none()
        if mapping is None or case is None:
            raise ValueError("source_bound_case_missing")
        if mapping.detached:
            return {"generation": source.generation, "case_id": case_id, "detached": True}
        source.generation += 1
        mapping.detached = 1
        extra = deepcopy(case.extra or {})
        extra.pop("source_binding", None)
        case.extra = extra
        case.source = "platform"
        return {"generation": source.generation, "case_id": case_id, "detached": True}


def refresh(project_id, source_id, expected_generation, table=None):
    snapshot = claim(project_id, source_id, expected_generation)
    if snapshot["kind"] == "upload":
        return finish(snapshot, {"complete": True, "table": table})
    try:
        from mino_nexus.casework.case_source_transport import read_source
        result = read_source(snapshot)
    except Exception as exc:
        code = str(exc)
        return finish(snapshot, error_code=code if isinstance(exc, ValueError) and code.startswith("source_") else "source_node_read_failed")
    return finish(snapshot, result)
