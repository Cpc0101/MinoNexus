"""Read publication receipts from the original Scout; no failure bodies are persisted."""
from urllib.parse import urlsplit
from mino_nexus.casework import run_store
from mino_nexus.resources import scout_record_store
from mino_nexus.resources.node_registry import get_registry
from mino_nexus.platform.identity import require_user_id
from mino_nexus.loop import scout_record_proxy as proxy

_STATES = {'pending', 'creating', 'unknown', 'commenting', 'comment_unknown', 'attaching', 'attachment_unknown', 'synced'}


def status(task_id, *, synchronize=False):
    if run_store.get(task_id) is None:
        raise KeyError(task_id)
    owner = require_user_id()
    records = scout_record_store.for_task(task_id)
    by_node = {}
    for record in records:
        by_node.setdefault(record['node_id'], record)
    items, unavailable = [], []
    for node_id, record in by_node.items():
        node = get_registry().get_node(node_id)
        if node and node.owner_user_id != owner:
            unavailable.append({'node_id': node_id, 'reason_code': 'testing_profile_owner_mismatch'})
            continue
        try:
            result = proxy._request(record, 'defect.sync' if synchronize else 'defect.status', timeout=240 if synchronize else 30)
        except proxy.RecordReadError as exc:
            unavailable.append({'node_id': node_id, 'reason_code': exc.reason_code})
            continue
        rows = result.get('items')
        if result.get('task_id') != task_id or result.get('location') != 'scout_library' or not isinstance(rows, list) or len(rows) > 20000:
            raise ValueError('defect_receipt_invalid')
        attempts = {row['attempt_id']: row for row in records if row['node_id'] == node_id}
        for row in rows:
            if not isinstance(row, dict) or row.get('state') not in _STATES or row.get('attempt_id') not in attempts or row.get('case_id') != attempts[row['attempt_id']]['case_id']:
                raise ValueError('defect_receipt_invalid')
            receipt = {key: row.get(key, '') for key in ('id', 'profile', 'state', 'issue', 'link', 'reason', 'case_id', 'attempt_id')}
            if any(not isinstance(value, str) or len(value) > 4096 for value in receipt.values()):
                raise ValueError('defect_receipt_invalid')
            if receipt['link']:
                url = urlsplit(receipt['link'])
                if url.scheme not in {'http', 'https'} or not url.hostname or url.username or url.password:
                    raise ValueError('defect_receipt_invalid')
            receipt['node_id'] = node_id
            items.append(receipt)
    return {'task_id': task_id, 'items': items, 'unavailable_nodes': unavailable, 'location': 'scout_library'}
