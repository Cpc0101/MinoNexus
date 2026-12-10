"""Two independent Scout processes, actual report RPC routing, render, download and reconnect."""
from __future__ import annotations
import argparse
from dataclasses import asdict
import hashlib
import io
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class Peer:
    def __init__(self, root, node, renderer):
        scout = Path(__file__).resolve().parents[2] / 'MinoScout'
        self.errors = tempfile.TemporaryFile(mode='w+')
        self.child = subprocess.Popen([sys.executable, str(scout / 'scripts/check_allure_node.py'),
            '--root', str(root), '--node', node, '--renderer', *renderer], cwd=scout,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.errors, text=True, bufsize=1)
        self.lines, self.lock = queue.Queue(), threading.Lock()
        self.calls, self.fault = [], ''
        def read():
            for line in self.child.stdout: self.lines.put(line)
            self.lines.put(None)
        threading.Thread(target=read, daemon=True).start()
        self.ready = self.receive(30)
        assert self.ready.get('ready') and self.ready['legacy_preserved'] and self.ready['legacy_without_identity_rejected']

    def receive(self, timeout):
        line = self.lines.get(timeout=timeout)
        if line is None:
            self.errors.seek(0)
            raise AssertionError('Scout exited: ' + self.errors.read())
        return json.loads(line)

    async def send(self, _kind, request, timeout):
        from mino_nexus.core import protocol as P
        with self.lock:
            self.calls.append((request.capability_id, dict(request.params)))
            # Serialize the real protocol shape across the process boundary.
            wire = json.loads(json.dumps(asdict(request)))
            self.child.stdin.write(json.dumps({'capability': wire['capability_id'], 'params': wire['params']}) + '\n')
            self.child.stdin.flush()
            reply = self.receive(timeout + 3)
            data = reply.get('data', {})
            if self.fault == 'stage' and request.capability_id == 'report.stage': data['complete'] = not data['complete']
            if self.fault == 'file' and request.capability_id == 'report.file': data['filename'] = 'wrong.zip'
            if self.fault == 'manifest' and request.capability_id == 'report.build': data['expected_count'] += 1
            return P.Result(run_id=request.run_id, step_idx=request.step_idx, status=P.EventStatus.PASS if reply['ok'] else P.EventStatus.FAIL,
                data=data, error=reply.get('error', ''))

    def close(self):
        if self.child.poll() is None:
            self.child.stdin.write('{"op":"stop"}\n'); self.child.stdin.flush()
            try: assert self.child.wait(timeout=10) == 0
            finally:
                if self.child.poll() is None: self.child.kill(); self.child.wait()
        self.child.stdin.close(); self.child.stdout.close()
        self.errors.seek(0); errors = self.errors.read(); self.errors.close()
        assert not errors, errors


def main(renderer, html_output=None):
    peers = []
    with tempfile.TemporaryDirectory(prefix='mino-allure-multinode-') as temporary:
        root = Path(temporary).resolve()
        os.environ['MINO_NEXUS_DATA_DIR'] = os.environ['MINO_NEXUS_DEV_DATA_DIR'] = str(root / 'nexus')
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.resources.node_registry import get_registry, NodeSession
        from mino_nexus.models.scout_record import ScoutRecord
        from mino_nexus.casework import run_store
        from mino_nexus.loop import allure_reports as reports
        from mino_nexus.loop.scout_record_proxy import RecordReadError
        ensure_db(); assert DB_PATH.resolve().is_relative_to(root / 'nexus')
        try:
            for node in ('one', 'two'): peers.append(Peer(root / node, node, renderer))
            registry = get_registry()
            with execution_user('report-owner'):
                cases = []
                with session_scope() as db:
                    for node, peer in zip(('one', 'two'), peers):
                        summary, meta = peer.ready['summary'], peer.ready['metadata']
                        cases.append({'case_id': 'C1', 'execution_unit_id': 'u-' + node, 'attempt_id': 'a-' + node,
                            'session_id': 's-' + node, 'matrix_variant_id': node, 'status': 'fail'})
                        db.add(ScoutRecord(session_id=summary['session_id'], attempt_id=summary['attempt_id'],
                            task_id='multi-report', owner_user_id='report-owner', node_id=node, case_id='C1', sn=summary['sn'],
                            status=summary['status'], summary_version=summary['summary_version'], payload=meta,
                            summary={key: summary[key] for key in ('sealed', 'status')}, updated_at='2026-11-29'))
                        registry._nodes[node] = NodeSession(node_id=node, owner_user_id='report-owner', send=peer.send)
                    db.add(run_store._run_row({'run_id': 'multi-report', 'owner_user_id': 'report-owner', 'app_id': 'fixture',
                        'status': 'done', 'platform': 'web', 'cases': cases}))
                # Original source node unavailable: represent that instance as broken, not server-side PASS.
                registry._nodes['two'].send = None
                partial = reports.generate('multi-report')
                assert partial['source_count'] == 1 and partial['missing_units'] == ['u-two']
                assert partial['unavailable_attempts'] == ['a-two']
                registry._nodes['two'].send = peers[1].send
                dispatcher = reports.ReportWorker().start()
                try:
                    reports.recover_for_node('two', 'report-owner')
                    deadline = time.monotonic() + 45
                    while time.monotonic() < deadline:
                        complete = run_store.get('multi-report').get('allure_report', {})
                        if complete.get('source_count') == 2 and not complete.get('missing_units'): break
                        for node in ('one', 'two'): registry._nodes[node].last_seen = time.time()
                        time.sleep(.05)
                    else: raise AssertionError('reconnect did not rebuild complete report')
                finally:
                    assert dispatcher.close()
                assert complete['report_id'] != partial['report_id'] and not complete['unavailable_attempts']
                index, chunks = reports.read('multi-report', 'report.zip', complete['report_id'])
                archive = b''.join(chunks)
                assert hashlib.sha256(archive).hexdigest() == index['archive_sha256']
                with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
                    results = [json.loads(bundle.read(name)) for name in bundle.namelist() if name.endswith('-result.json')]
                    assert len(results) == 2 and all(result['status'] == 'failed' for result in results)
                    assert {next(label['value'] for label in result['labels'] if label['name'] == 'executionUnitId') for result in results} == {'u-one', 'u-two'}
                    assert b'never-store-response-secret' not in b''.join(bundle.read(name) for name in bundle.namelist() if name.endswith('.json'))
                    assert len(bundle.read('index.html')) > 100000
                # Full report remains immutable while the original evidence node disconnects again.
                registry._nodes['two'].send = None
                assert reports.generate('multi-report')['report_id'] == complete['report_id']
                registry._nodes['one'].send = None
                try: reports.read('multi-report', 'index.html')[1].__next__()
                except RecordReadError as exc: assert exc.reason_code == 'evidence_temporarily_unavailable'
                else: raise AssertionError('offline report fabricated')
                registry._nodes['one'].send = peers[0].send
                registry._nodes['two'].send = peers[1].send
                try: reports.read('multi-report', 'report.zip', partial['report_id'])
                except ValueError as exc: assert str(exc) == 'report_generation_changed'
                else: raise AssertionError('stale generation download allowed')
                peers[0].fault = 'file'
                try: b''.join(reports.read('multi-report', 'report.zip')[1])
                except ValueError as exc: assert str(exc) == 'report_chunk_invalid'
                else: raise AssertionError('wrong file receipt accepted')
                peers[0].fault = ''
                for fault, code in [('file', 'report_source_contract_invalid'), ('stage', 'report_stage_contract_invalid'), ('manifest', 'report_manifest_invalid')]:
                    # A source outage changes report binding and exercises the full generation path.
                    registry._nodes['two'].send = None
                    peers[0].fault = fault
                    try: reports.generate('multi-report')
                    except ValueError as exc: assert str(exc) == code, str(exc)
                    else: raise AssertionError('invalid ' + fault + ' receipt accepted')
                peers[0].fault = ''; registry._nodes['two'].send = peers[1].send
                # Durability check: clear in-memory task cache, then download via the persisted anchor.
                run_store._LIVE.clear()
                assert run_store.get('multi-report')['allure_report'] == complete
                rendered_html = b''.join(reports.read('multi-report', 'index.html')[1])
                assert len(rendered_html) == complete['html_size_bytes']
                if html_output is not None:
                    html_output.resolve().parent.mkdir(parents=True, exist_ok=True)
                    html_output.write_bytes(rendered_html)
                assert sum(cap == 'report.stage' for cap, _ in peers[0].calls) >= 4
                assert all(params['owner_user_id'] == 'report-owner' for peer in peers for _, params in peer.calls)
                assert not list((root / 'nexus').rglob('*.zip')) and not list((root / 'nexus').rglob('*.html'))
            with execution_user('foreign'):
                try: reports.read('multi-report', 'index.html')
                except KeyError: pass
                else: raise AssertionError('cross-owner report read accepted')
            print(json.dumps({'ok': True, 'scout_processes': 2, 'html_bytes': complete['html_size_bytes'], 'checks': [
                'real_http_failure_records', 'actual_scout_record_rpc', 'multi_chunk_sha_transfer', 'real_allure_renderer',
                'missing_instance_broken', 'reconnect_rebuild', 'no_coverage_downgrade', 'persisted_anchor_download',
                'offline_evidence_unavailable', 'stale_generation_rejected', 'bad_chunk_stage_manifest_rejected',
                'immutable_legacy_source_rebuild', 'legacy_missing_identity_rejected', 'owner_isolation', 'nexus_no_report_bytes']}))
        finally:
            for peer in peers: peer.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(); parser.add_argument('--renderer', nargs='+', required=True)
    parser.add_argument('--html-output', type=Path)
    args = parser.parse_args(); main(args.renderer, args.html_output)
