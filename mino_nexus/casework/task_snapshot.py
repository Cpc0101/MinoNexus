"""Read-only task summaries and byte-bounded pages; never dispatch or recapture."""
from collections import Counter
from copy import deepcopy
import hashlib
import json

PAGE_BYTES = 24576
CASE_FIELDS = (
    'case_id', 'execution_unit_id', 'matrix_variant_id', 'session_id', 'attempt_id', 'status',
    'summary', 'reason_code', 'failure_stage', 'elapsed_ms', 'started_at', 'finished_at',
    'record_node_id', 'detail_availability', 'sealed', 'summary_version', 'resource_isolated',
)


def _size(value):
    return len(json.dumps(value, default=str, ensure_ascii=False).encode())


def snapshot(doc, *, status='', phase='', phase_status='', offset=0, limit=20, view='page'):
    if view == 'reconciliation':
        from mino_nexus.casework.task_reconciliation import snapshot as reconcile_snapshot
        if status or phase or phase_status:
            raise ValueError('reconciliation_filters_unsupported')
        return reconcile_snapshot(doc['run_id'], offset=offset, limit=limit)
    from mino_nexus.resources.device_admission import only_resource_waits, public_account_waits, public_dispatch_waits, public_waits
    if status not in {'', 'pending', 'running', 'pass', 'fail', 'blocked', 'cancelled', 'unknown', 'queued', 'declined', 'skipped', 'failed', 'passed', 'success'}:
        raise ValueError('snapshot_status_invalid')
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200 or not isinstance(phase, str) or len(phase) > 80:
        raise ValueError('snapshot_query_invalid')
    if phase_status not in {'', 'running', 'observed', 'completed', 'reconciled', 'failed', 'blocked', 'unknown'} or view not in {'summary', 'page'}:
        raise ValueError('snapshot_phase_status_invalid' if view in {'summary', 'page'} else 'snapshot_view_invalid')
    selected, counts = [], Counter()
    digest = hashlib.sha256()
    waits = [*public_waits(doc), *public_account_waits(doc), *public_dispatch_waits(doc)]
    digest.update(json.dumps([doc.get('run_id'), doc.get('status'), doc.get('cancel_requested'),
                             doc.get('resource_isolated'), waits], default=str).encode())
    for case in doc.get('cases') or []:
        current = str(case.get('status') or 'pending')
        counts[current] += 1
        phases = case.get('phases') or []
        # Elapsed time is presentation, not progress; evidence/isolation changes are progress.
        digest.update(json.dumps([{key: case.get(key) for key in CASE_FIELDS if key != 'elapsed_ms'}, phases],
                                 sort_keys=True, default=str, separators=(',', ':')).encode())
        matching = [row for row in phases if (not phase or row.get('name') == phase)
                    and (not phase_status or row.get('state') == phase_status)] if phase or phase_status else phases
        if (status and current != status) or ((phase or phase_status) and not matching):
            continue
        selected.append((case, matching, current))
    activity = None
    if doc.get('execution_kind') == 'debug':
        from mino_nexus.contract.case_receipts import project
        activity = project(doc)
        digest.update(json.dumps([[row['session_id'], row['activity'], row['request_id'], row['command_state'],
                                   row['command_status'], row['reason_code']] for row in activity['debug_sessions']],
                                 sort_keys=True, default=str).encode())
    result = {'task_id': doc['run_id'], 'status': doc.get('status'), 'version': digest.hexdigest(),
              'execution_pending': activity['execution_pending'] if activity else str(doc.get('status') or '') in {'running', 'pending', 'queued', 'cancel_requested'},
              'counts': dict(counts), 'total': len(selected), 'items': [], 'next_offset': offset,
              'has_more': offset < len(selected), 'read_only': True, 'view': view,
              'cancel_requested': bool(doc.get('cancel_requested')),
              'waiting_resources': waits,
              'resource_wait_only': only_resource_waits(doc, waits),
              'resource_isolated': bool(doc.get('resource_isolated')) or any(bool(case.get('resource_isolated')) for case in doc.get('cases') or [])
                                   or any(wait.get('verification_state') == 'timed_out' for wait in waits)}
    if activity:
        result.update(sessions_open=activity['sessions_open'], status_issue=activity['status_issue'])
        if view == 'page':
            sessions = []
            for row in activity['debug_sessions'][offset:offset + limit]:
                if _size([*sessions, row]) > PAGE_BYTES // 3:
                    break
                sessions.append(row)
            result.update(debug_sessions=sessions, debug_sessions_total=len(activity['debug_sessions']),
                          debug_sessions_next_offset=offset + len(sessions),
                          debug_sessions_has_more=offset + len(sessions) < len(activity['debug_sessions']))
    if view == 'summary':
        if result['resource_isolated']:
            result['resource_recovery'] = {
                'automatic_replay_allowed': False, 'terminal_status_releases_resources': False,
                'required_action': 'read_original_sealed_scout_evidence_before_recovery',
                'original_event': 'session_record.first_unknown_write locates the original event/request when present; '
                                  'missing legacy metadata is not proof of no unknown write',
                'result_audit': 'task_resource_reconcile requires complete known write outcomes and bound stop proof',
                'unknown_outcome': 'Keep isolation; task_write_safety_baseline requires explicit recovery authorization '
                                   'and original Scout stop/evidence checks. Resource recovery is not a business verdict.'}
            result['next_action'] = 'task_snapshot(view=page); then original session_record/session_events; '
            result['next_action'] += 'do not replay, reset, or release isolated resources from terminal status'
        elif result['resource_wait_only']:
            result['next_action'] = 'Nexus will dispatch the original task when resources are available; no resubmission or repeated polling is required'
        else:
            result['next_action'] = 'task_snapshot(view=page,status=<needed status>,offset=0); then original session evidence as needed'
        return result
    for case, phases, current in selected[offset:offset + limit]:
        item = {key: deepcopy(case.get(key)) for key in CASE_FIELDS} | {'phases': deepcopy(phases), 'status': current}
        if _size(item) > PAGE_BYTES // 2:
            # Full text/phase records remain on the original Scout; never truncate a verdict silently.
            item = {key: value for key, value in item.items() if key not in {'summary', 'phases'}}
            item.update(projection_omitted=True, detail_action='session_record/session_events on original session_id')
        if _size({**result, 'items': [*result['items'], item]}) > PAGE_BYTES - 128:
            if not result['items']:
                raise ValueError('snapshot_identity_too_large')
            break
        result['items'].append(item)
    result['next_offset'] = offset + len(result['items'])
    result['has_more'] = result['next_offset'] < len(selected)
    return result


def wait_result(result, after_version):
    changed = result['version'] != after_version
    next_action = ('task_snapshot(view=page) for changed evidence; retain returned version'
                   if changed or not result['execution_pending']
                   else 'wait on the same task/version; do not reread workflow/source/evidence')
    if result.get('resource_wait_only'):
        next_action = 'Report the original queued task; Nexus resumes after release without another submission or repeated polling.'
    # Timeouts never return the page again; clients retain their previous evidence.
    return {**result, 'items': [], 'changed': changed,
            'wait_timed_out': not changed and result['execution_pending'],
            'next_action': next_action}


_TASK_POLL_FALLBACK_SEC = 1.5


def _owned_summary(task_id, owner):
    from mino_nexus.casework.run_store import get_persisted
    from mino_nexus.core.database import session_scope
    from mino_nexus.platform.identity import require_user_id

    with session_scope() as db:
        doc = get_persisted(db, task_id, owner_user_id=require_user_id(owner))
    return snapshot(doc, view="summary") if doc is not None else None


async def wait(task_id: str, owner: str, after_version: str, timeout_sec: float):
    import asyncio
    import random
    from mino_nexus.core.wait_signals import signals

    loop = asyncio.get_running_loop()
    end = loop.time() + timeout_sec
    with signals.subscribe(owner, ("run", owner, task_id)) as event:
        while True:
            # Arm before reading the committed row; a notification during the read stays set.
            event.clear()
            result = await asyncio.to_thread(_owned_summary, task_id, owner)
            if result is None:
                return None
            remaining = end - loop.time()
            if result["version"] != after_version or not result["execution_pending"] or remaining <= 0:
                return wait_result(result, after_version)
            try:
                async with asyncio.timeout(min(remaining, _TASK_POLL_FALLBACK_SEC * random.uniform(0.85, 1.15))):
                    await event.wait()
            except TimeoutError:
                # Uninstrumented/remote writers may not publish a notification.
                pass
