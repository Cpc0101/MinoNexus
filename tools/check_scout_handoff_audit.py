#!/usr/bin/env python3
"""Disposable exports exercise the handoff inventory's refusal boundary."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from scout_handoff_audit import audit


def main():
    index = {'session_id': 'original-session', 'attempt_id': 'original-attempt', 'record_node_id': 'old-node',
             'summary_version': 7, 'status': 'blocked', 'sealed': True}
    page = {'ok': True, 'data': {'task_id': 'original-task', 'version': 'fixed-index', 'total': 1,
            'view': 'page', 'read_only': True, 'items': [index], 'next_offset': 1, 'has_more': False,
            'execution_pending': True, 'status': 'running'}}
    record = {'requested_session_id': 'original-session', 'response': {'ok': True, 'data': {
        'task_id': 'original-task', 'session_id': 'original-session', 'attempt_id': 'original-attempt',
        'node_id': 'old-node', 'summary_version': 7, 'last_event_seq': 6, 'status': 'blocked',
        'sealed': True, 'execution_stopped': True, 'execution_started': 'no',
        'resource_isolated': False, 'sync_state': 'acked'}}}
    baseline = deepcopy((page, record))
    result = audit([page], [record])
    assert result['attempts'][0]['classification'] == 'original_terminal_index_matches'
    assert result['task_execution_pending'] is True and result['task_status'] == 'running'
    for field, value, classification in (
            ('sync_state', 'pending', 'original_receipt_needs_reconciliation'),
            ('summary_version', 8, 'original_receipt_needs_reconciliation'),
            ('attempt_id', 'late-other-attempt', 'execution_unknown'),
            ('resource_isolated', True, 'execution_unknown'),
            ('execution_started', 'unknown', 'execution_unknown'),
            ('execution_stopped', False, 'execution_unknown')):
        modified = deepcopy(record)
        modified['response']['data'][field] = value
        output = audit([page], [modified])
        assert output['attempts'][0]['classification'] == classification
        assert not output['ack_generated'] and not output['submit_or_replay'] and not output['reservation_release']
    missing = deepcopy(record)
    missing['response'] = {'ok': False, 'code': 'not_found', 'data': {}}
    assert audit([page], [missing])['attempts'][0]['classification'] == 'execution_unknown'
    assert audit([page], [])['attempts'][0]['classification'] == 'execution_unknown'
    for bad in ('incomplete', 'mixed', 'duplicate'):
        pages, records = [deepcopy(page)], [deepcopy(record)]
        if bad == 'incomplete':
            pages[0]['data']['has_more'] = True
        elif bad == 'mixed':
            pages.append(deepcopy(page)); pages[-1]['data']['version'] = 'late-version'
        else:
            records.append(deepcopy(record))
        try:
            audit(pages, records)
        except ValueError:
            pass
        else:
            raise AssertionError(bad)
    for version in ('0.1.195', '0.1.196', None):
        output = audit([page], [record], scout_version=version)
        assert output['online_bootstrap_supported'] is False
        assert output['maintenance_handoff'] == 'not_authorized_by_read_only_inventory'
    with tempfile.TemporaryDirectory(prefix='scout-handoff-export-') as directory:
        bundle = Path(directory) / 'bundle.json'
        bundle.write_text(json.dumps({'pages': [page], 'records': [record], 'scout_version': '0.1.195'}))
        output = json.loads(subprocess.check_output([sys.executable,
            str(Path(__file__).with_name('scout_handoff_audit.py')), str(bundle)], text=True))
        assert not output['online_bootstrap_supported'] and not output['ack_generated']
        assert bundle.read_text() == json.dumps({'pages': [page], 'records': [record], 'scout_version': '0.1.195'})
    assert (page, record) == baseline
    print('PASS: exact original binding; missing means unknown; pending/newer receipt preserved without ACK; late other attempt rejected; isolation blocks; parent running not synthesized terminal; no input mutation')
    print('BOUNDARY: old node.update v1 cannot establish a maintenance fence; this tool never authorizes a handoff or calls an executor')


if __name__ == '__main__':
    main()
