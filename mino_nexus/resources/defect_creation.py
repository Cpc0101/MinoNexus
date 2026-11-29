"""One durable creation permission per owner/destination/failure fingerprint."""
import hashlib
import json
import re
import time
from sqlalchemy import text
from mino_nexus.core.database import session_scope
from mino_nexus.core.callback_scope import callback_boundary, require_callback_current
from mino_nexus.models.defect_creation import DefectCreation
from mino_nexus.resources import scout_record_store as records
from mino_nexus.resources.node_registry import get_registry


def coordinate(node_id, params):
    if (not isinstance(params, dict) or set(params) != {'session_id', 'destination_hash', 'fingerprint', 'job_id', 'op', 'issue'}
            or not isinstance(params['session_id'], str) or not 1 <= len(params['session_id']) <= 200
            or not isinstance(params['op'], str) or params['op'] not in {'claim', 'publish'}
            or any(not isinstance(params[k], str) or not re.fullmatch('[0-9a-f]{64}', params[k]) for k in ('destination_hash', 'fingerprint', 'job_id'))
            or not isinstance(params['issue'], str) or len(params['issue']) > 200
            or params['issue'] and not re.fullmatch(r'[A-Za-z0-9_-]+', params['issue'])
            or (params['op'] == 'publish') != bool(params['issue'])):
        raise ValueError('defect_creation_request_invalid')
    with callback_boundary():
        require_callback_current()
        node = get_registry().get_node(node_id)
        record = records.for_node(params['session_id'], node_id)
        if (not node or not node.alive or not record or record['owner_user_id'] != node.owner_user_id
                or record['status'] != 'fail' or record['summary'].get('sealed') is not True
                or record['summary'].get('run_purpose') not in {'regression', 'verification'}
                or (record['payload'].get('source_context') or {}).get('purpose') == 'prepare'
                or (record['summary'].get('assertions') or {}).get('fail', 0) < 1):
            raise PermissionError('defect_creation_origin_unverified')
        owner = node.owner_user_id
        key = hashlib.sha256(json.dumps([owner, params['destination_hash'], params['fingerprint']]).encode()).hexdigest()
        with session_scope() as db:
            db.execute(text('BEGIN IMMEDIATE'))
            row = db.get(DefectCreation, key)
            if row is None:
                now = int(time.time())
                row = DefectCreation(id=key, owner_user_id=owner, destination_hash=params['destination_hash'],
                    fingerprint=params['fingerprint'], node_id=node_id, job_id=params['job_id'],
                    issue='', created_at=now, updated_at=now)
                db.add(row)
                db.flush()
            if params['op'] == 'publish':
                if row.issue and row.issue != params['issue']:
                    raise ValueError('defect_creation_issue_conflict')
                row.issue = params['issue']
                row.updated_at = int(time.time())
            permitted = not row.issue and row.node_id == node_id and row.job_id == params['job_id']
            # A claimed but unobserved external write is never handed to another node.
            return {'contract': 'defect_creation.v1', 'claim_id': key, 'can_create': permitted,
                'issue': row.issue, 'state': 'published' if row.issue else 'claimed'}
