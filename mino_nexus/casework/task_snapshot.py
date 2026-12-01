"""Read-only, bounded projections of the current task; never dispatch or recapture."""
from collections import Counter
from copy import deepcopy
import hashlib
import json


def snapshot(doc, *, status="", phase="", phase_status="", offset=0, limit=100):
    if status not in {"", "pending", "running", "pass", "fail", "blocked", "cancelled", "unknown", "queued", "declined", "skipped", "failed", "passed", "success"}:
        raise ValueError("snapshot_status_invalid")
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200 or not isinstance(phase, str) or len(phase) > 80:
        raise ValueError("snapshot_query_invalid")
    if phase_status not in {"", "running", "observed", "completed", "reconciled", "failed", "blocked", "unknown"}:
        raise ValueError("snapshot_phase_status_invalid")
    items, counts, versions = [], Counter(), []
    for case in doc.get("cases") or []:
        current = str(case.get("status") or "pending")
        counts[current] += 1
        phases = deepcopy(case.get("phases") or [])
        versions.append([case.get("execution_unit_id"), None if doc.get("execution_kind") == "debug" else case.get("summary_version"), current,
                         case.get("reason_code"), phases])
        if phase or phase_status:
            phases = [row for row in phases if (not phase or row.get("name") == phase) and (not phase_status or row.get("state") == phase_status)]
        if status and current != status or (phase or phase_status) and not phases:
            continue
        items.append({key: deepcopy(case.get(key)) for key in (
            "case_id", "execution_unit_id", "matrix_variant_id", "session_id", "attempt_id", "status",
            "summary", "reason_code", "failure_stage", "elapsed_ms", "started_at", "finished_at",
            "record_node_id", "detail_availability", "sealed", "summary_version", "resource_isolated")}
            | {"phases": phases, "status": current})
    from mino_nexus.contract.case_receipts import project
    activity = project(doc) if doc.get('execution_kind') == 'debug' else None
    identity = [doc.get("run_id"), doc.get("status"), doc.get("cancel_requested"), versions,
                [[row['session_id'], row['activity'], row['request_id'], row['command_state'], row['command_status'], row['reason_code']] for row in activity['debug_sessions']] if activity else []]
    version = hashlib.sha256(json.dumps(identity, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()
    page, size = [], 0
    for item in items[offset:offset+limit]:
        encoded = len(json.dumps(item, default=str, ensure_ascii=False).encode())
        if encoded > 180000:
            item = {k: v for k, v in item.items() if k not in {"summary", "phases"}} | {"projection_omitted": True}
            encoded = len(json.dumps(item, default=str).encode())
        if page and size + encoded > 180000:
            break
        page.append(item)
        size += encoded
    return {"task_id": doc["run_id"], "status": doc.get("status"), "version": version,
            "execution_pending": activity['execution_pending'] if activity else str(doc.get("status") or "") in {"running", "pending", "queued", "cancel_requested"},
            **({k: activity[k] for k in ('debug_sessions', 'sessions_open', 'status_issue')} if activity else {}),
            "counts": dict(counts), "total": len(items), "items": page,
            "next_offset": offset + len(page),
            "has_more": offset + len(page) < len(items), "read_only": True}
