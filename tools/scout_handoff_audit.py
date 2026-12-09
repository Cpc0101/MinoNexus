#!/usr/bin/env python3
"""Read-only inventory of exported original task pages and Scout record receipts.

No client, database, acknowledgement, reservation or execution APIs are invoked.
"""
import argparse
import json
from pathlib import Path

TERMINAL = {'pass', 'fail', 'blocked', 'cancelled', 'done', 'completed', 'skipped'}


def audit(pages, receipts, *, scout_version=None):
    if not pages:
        raise ValueError('original task pages required')
    data = [page['data'] for page in pages if page.get('ok') is True]
    if len(data) != len(pages):
        raise ValueError('unsuccessful task snapshot')
    first = data[0]
    identity = (first['task_id'], first['version'], first['total'])
    if any((page['task_id'], page['version'], page['total']) != identity for page in data):
        raise ValueError('mixed task or snapshot revision')
    offset, indexes = 0, []
    for page in data:
        if page.get('view') != 'page' or page.get('read_only') is not True:
            raise ValueError('original read-only page required')
        items = page['items']
        if page.get('next_offset') != offset + len(items):
            raise ValueError('noncontiguous snapshot pages')
        offset += len(items)
        indexes.extend(items)
    if offset != first['total'] or data[-1].get('has_more') is not False:
        raise ValueError('incomplete task inventory')
    by_session = {}
    for receipt in receipts:
        requested = receipt['requested_session_id']
        if requested in by_session:
            raise ValueError('duplicate original record response')
        by_session[requested] = receipt['response']
    seen, results = set(), []
    for item in indexes:
        session, attempt = item['session_id'], item['attempt_id']
        if not session or not attempt or session in seen:
            raise ValueError('missing or duplicate attempt binding')
        seen.add(session)
        response = by_session.get(session)
        gaps, classification = [], 'execution_unknown'
        record = (response or {}).get('data', {})
        if not response or response.get('ok') is not True:
            gaps.append('original_record_unavailable')
        elif any(record.get(key) != expected for key, expected in (
                ('task_id', first['task_id']), ('session_id', session), ('attempt_id', attempt),
                ('node_id', item['record_node_id']))):
            gaps.append('original_binding_mismatch')
        elif record.get('sealed') is not True or record.get('execution_stopped') is not True:
            gaps.append('sealed_stop_proof_missing')
        elif record.get('execution_started') not in {'yes', 'no'}:
            gaps.append('execution_start_unknown')
        elif record.get('resource_isolated') is not False:
            gaps.append('original_write_or_resource_isolation_unresolved')
        elif record.get('status') not in TERMINAL:
            gaps.append('original_execution_not_terminal')
        elif (record.get('sync_state') != 'acked' or record.get('summary_version') != item.get('summary_version')
              or record.get('status') != item.get('status') or item.get('sealed') is not True):
            classification = 'original_receipt_needs_reconciliation'
            gaps.append('retain_original_receipt_until_supported_sync_ack')
        else:
            classification = 'original_terminal_index_matches'
        results.append({'session_id': session, 'attempt_id': attempt, 'classification': classification,
                        'gaps': gaps, 'record_version': record.get('summary_version'),
                        'last_event_seq': record.get('last_event_seq')})
    if set(by_session) - seen:
        raise ValueError('unrelated original records')
    return {'task_id': first['task_id'], 'snapshot_version': first['version'], 'attempts': results,
            'task_execution_pending': first.get('execution_pending'),
            'task_status': first.get('status'),
            'maintenance_handoff': 'not_authorized_by_read_only_inventory',
            'reported_scout_version': scout_version, 'online_bootstrap_supported': False,
            'reservation_release': False, 'ack_generated': False, 'submit_or_replay': False,
            'limits': 'Matching terminal records do not settle reservations or establish a dispatch fence; missing records are unknown, never not-executed ACKs.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bundle', type=Path, help='JSON with original pages and requested_session_id/response records')
    args = parser.parse_args()
    bundle = json.loads(args.bundle.read_text())
    print(json.dumps(audit(bundle['pages'], bundle['records'], scout_version=bundle.get('scout_version')), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
