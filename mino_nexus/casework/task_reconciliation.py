"""Owner-scoped, paginated resource inventory; no execution or release side effects."""
from copy import deepcopy
import hashlib
import json

from sqlalchemy import text

from mino_nexus.core.database import session_scope
from mino_nexus.models.device_reservation import DeviceReservation
from mino_nexus.models.execution_resource import ExecutionResource
from mino_nexus.models.pool_account import PoolAccount
from mino_nexus.models.resource_ops import DeviceResourceLease
from mino_nexus.models.run import AppRegressionRun
from mino_nexus.models.scout_record import ScoutRecord
from mino_nexus.platform.identity import require_user_id
from mino_nexus.resources import scout_record_store as records
from mino_nexus.resources.node_registry import get_registry

PAGE_BYTES = 24576


def _pick(value, fields):
    return {key: deepcopy(value[key]) for key in fields if key in value}


def snapshot(task_id, *, offset=0, limit=20):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError('snapshot_query_invalid')
    owner = require_user_id()
    items = []
    with session_scope() as db:
        # Pin all SQLite reads to one deferred read transaction, never a writer.
        db.execute(text('BEGIN'))
        run = db.get(AppRegressionRun, task_id)
        if run is None or run.owner_user_id != owner:
            raise ValueError('task_not_found')
        doc = deepcopy(run.payload or {})
        indexed = db.query(ScoutRecord).filter_by(task_id=task_id, owner_user_id=owner).all()
        aliases = {task_id, *(row.session_id for row in indexed)}
        sessions = {row.session_id for row in indexed}
        for case in doc.get('cases') or []:
            if isinstance(case, dict):
                sid = str(case.get('report_run_id') or case.get('session_id') or '')
                items.append({'kind': 'case_projection', **_pick(case, (
                    'case_id', 'execution_unit_id', 'attempt_id', 'status', 'record_node_id')),
                    'session_id': sid, 'durable_receipt_registered': sid in sessions,
                    'projection_is_execution_evidence': False})
        for row in indexed:
            value = records.view(row)
            summary, context = value['summary'], value['context']
            items.append({'kind': 'attempt', **_pick(value, (
                'session_id', 'attempt_id', 'case_id', 'node_id', 'sn', 'status',
                'summary_version', 'cancel_requested', 'updated_at')),
                'summary': _pick(summary, ('sealed', 'execution_started', 'execution_stopped', 'browser_closed',
                    'scout_process_generation', 'last_event_seq', 'reason_code', 'failure_stage')),
                'context': _pick(context, ('scoped_store', 'record_store_id', 'submission_fence',
                    'legacy_never_submitted', 'legacy_submission_generation', 'baseline_process_generation',
                    'receipt_verification')),
                'resource_request': _pick(context.get('resource_request') or {}, (
                    'attempt_id', 'execution_unit_id', 'resource_epochs', 'sn', 'run_id')),
                'release_evidence_confirmed': records.release_evidence_confirmed(value),
                'execution_trace': records.execution_trace(value)})
        for row in db.query(ExecutionResource).filter_by(run_id=task_id, owner_user_id=owner):
            items.append({'kind': 'execution_resource', **{key: getattr(row, key) for key in (
                'resource_key', 'execution_unit_id', 'attempt_id', 'sn', 'epoch', 'state', 'expires_at')}})
        for row in db.query(DeviceReservation).filter(DeviceReservation.run_id.in_(aliases)):
            items.append({'kind': 'reservation', 'resource_key': row.resource_key, 'run_id': row.run_id})
        for row in db.query(DeviceResourceLease).filter(DeviceResourceLease.run_id.in_(aliases)):
            items.append({'kind': 'device_lease', **{key: getattr(row, key) for key in (
                'id', 'run_id', 'sn', 'case_id', 'leased_at', 'expires_at')}})
        # JSON extraction selects holder aliases without exporting credentials.
        for row in db.query(PoolAccount).filter(
                text("json_extract(pool_accounts.lease, '$.run_id') IN (SELECT value FROM json_each(:aliases))")
                ).params(aliases=json.dumps(sorted(aliases))):
            items.append({'kind': 'account_lease', 'account_id': row.id,
                          'lease': _pick(row.lease or {}, ('run_id', 'case_id', 'sn', 'expires_at', 'attempt_id'))})
        for node_id in sorted({row.node_id for row in indexed}):
            node = get_registry().get_node(node_id)
            items.append({'kind': 'node_observation', 'node_id': node_id,
                'available': bool(node and node.owner_user_id == owner),
                **({key: getattr(node, key, None) for key in (
                    'alive', 'scout_process_generation', 'node_connection_generation')}
                   if node and node.owner_user_id == owner else {}),
                'proves_attempt_stopped': False})
    items.sort(key=lambda item: json.dumps(item, sort_keys=True, default=str))
    version = hashlib.sha256(json.dumps([doc.get('status'), doc.get('cancel_requested'), items],
                                      sort_keys=True, default=str).encode()).hexdigest()
    page = []
    for item in items[offset:offset + limit]:
        if len(json.dumps([*page, item], default=str).encode()) > PAGE_BYTES:
            if not page:
                raise ValueError('reconciliation_item_too_large')
            break
        page.append(item)
    return {'task_id': task_id, 'status': doc.get('status'), 'cancel_requested': bool(doc.get('cancel_requested')),
            'view': 'reconciliation', 'read_only': True, 'version': version,
            'items': page, 'total': len(items), 'next_offset': offset + len(page),
            'has_more': offset + len(page) < len(items), 'automatic_replay_allowed': False,
            'reservation_release': False,
            'consistency': 'SQLite snapshot; registry observations are not atomic stop evidence',
            'next_action': 'Compare versions across pages; unknown attempts require original stop or never-accepted proof'}
