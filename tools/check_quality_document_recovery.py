#!/usr/bin/env python3
"""Isolated HTTP/MCP smoke for chunked quality documents and recovery errors."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-quality-recovery-') as tmp:
        os.environ.update(MINO_NEXUS_MODE='development', MINO_NEXUS_DATA_DIR=tmp, MINO_NEXUS_DEV_DATA_DIR=tmp)
        from fastapi.testclient import TestClient
        from mino_nexus.app import create_app
        from mino_nexus.core.database import engine
        from mino_nexus.contract.retry import retry_seconds
        from mino_nexus.api.rMcp import _worker_error
        from mino_nexus.core.bounded_workers import WorkerOverloaded, WorkerDeadline
        client = TestClient(create_app())
        client.headers['X-Mino-Client'] = 'workbench'
        def request(method, path, body=None, status=200):
            response = client.request(method, path, json=body)
            assert response.status_code == status, (path, response.status_code, response.text)
            value = response.json()
            return value.get('data', value)
        owner = request('POST', '/auth/register', {'email': 'recovery@fixture.example.test',
            'password': 'Fixture-Recovery-123!', 'name': 'Recovery'})
        client.headers['Authorization'] = 'Bearer ' + owner['token']
        project = request('POST', '/project/create', {'name': 'Recovery fixture'})['id']
        app = request('POST', '/project/app/create', {'project_id': project, 'name': 'Web', 'platforms': 'web'})['id']
        req = request('POST', f'/project/{project}/requirements', {'title': 'Promotion',
            'requirement_id': 'promo', 'app_ids': [app]})['requirement']
        q = f'/project/{project}/quality'
        token = request('POST', '/assistant/mcp-tokens', {'name': 'Recovery'})['token']
        def rpc(name, args, error=False):
            response = client.post('/mcp', headers={'Authorization': 'Bearer ' + token}, json={
                'jsonrpc': '2.0', 'id': name, 'method': 'tools/call', 'params': {
                    'name': 'tool_invoke', 'arguments': {'name': name, 'arguments': args}}})
            assert response.status_code == 200, response.text
            result = response.json()['result']
            assert bool(result.get('isError')) == error, result
            return json.loads(result['content'][0]['text'])
        text = ''.join(f'## 第{i}节\n' + '促销😀抽奖\n'*1500 for i in range(7))
        hashed = hashlib.sha256(text.encode()).hexdigest()
        common = {'project_id': project, 'title': 'Promotion full PRD',
            'source_url': 'https://fixture.feishu.cn/docx/Fixture',
            'content_total_chars': len(text), 'content_sha256': hashed,
            'provenance': {'kind': 'feishu', 'source_revision': '6383'}}
        first_body = {**common, 'request_id': 'chunk-0', 'content_offset': 0,
                      'content': text[:4000], 'completeness': 'partial'}
        first = rpc('quality_document_save', first_body)['data']
        assert rpc('quality_document_save', first_body)['data']['id'] == first['id']
        link = request('POST', q+'/requirements/promo/documents', {'revision_id': first['id'], 'role': 'requirement', 'app_ids': [app]})
        baseline = {'request_id': 'design-one', 'kind': 'design', 'name': 'Promotion',
            'expected_requirement_revision': req['revision'], 'targets': [{'app_id': app, 'platform': 'web'}],
            'case_ids': [], 'analysis_summary': 'Fixture document completeness check.'}
        error = rpc('quality_baseline_publish', {**baseline, 'project_id': project, 'requirement_id': 'promo'}, True)
        detail = error['data']['detail']
        assert detail['reason_code'] == 'baseline_document_incomplete', error
        assert detail['documents'][0]['missing_ranges'] == [[4000, len(text)]]
        bad = {**common, 'document_id': first['document_id'], 'expected_revision': first['revision'],
            'request_id': 'bad-complete', 'content_offset': 4000, 'content': text[4000:8000], 'completeness': 'complete'}
        error = rpc('quality_document_save', bad, True)
        assert error['data']['detail']['reason_code'] == 'document_content_incomplete'
        request('POST', q+'/documents', {k:v for k,v in {**bad, 'request_id': 'bad-offset', 'content_offset': 4001}.items() if k != 'project_id'}, 409)
        latest, offset = first, 4000
        while offset < len(text):
            end = min(offset+4000, len(text))
            body = {**common, 'request_id': f'chunk-{offset}', 'document_id': first['document_id'],
                'expected_revision': latest['revision'], 'content_offset': offset,
                'content': text[offset:end], 'completeness': 'complete' if end == len(text) else 'partial'}
            latest = rpc('quality_document_save', body)['data']
            assert rpc('quality_document_save', body)['data']['id'] == latest['id']
            offset = end
        assert latest['completeness'] == 'complete' and latest['provenance']['content_assembly']['verified']
        stale = request('GET', q+'/requirements/promo/documents')['items'][0]
        assert stale['stale'] and stale['latest_revision_id'] == latest['id'] and stale['id'] == first['id']
        error = request('POST', q+'/requirements/promo/documents', {'revision_id': latest['id'], 'role': 'requirement', 'app_ids': [app]}, 409)
        assert error['detail']['expected_revision_id'] == first['id']
        rebound = request('POST', q+'/requirements/promo/documents', {'revision_id': latest['id'],
            'expected_revision_id': first['id'], 'role': 'requirement', 'app_ids': [app]})
        assert not rebound['stale'] and rebound['id'] == link['id']
        published = rpc('quality_baseline_publish', {**baseline, 'request_id': 'design-after-complete', 'project_id': project, 'requirement_id': 'promo'})['data']
        assert published['manifest']['documents'][0]['revision_id'] == latest['id']
        reconstructed, offset = '', 0
        while offset < len(text):
            page = request('GET', q+f'/documents/{latest["id"]}?offset={offset}&limit=1900')
            reconstructed += page['content']; offset = page['next_offset']
        assert reconstructed == text
        mismatch = {**common, 'request_id': 'wrong-hash', 'content_offset': 0, 'content': text,
                    'content_sha256': '0'*64, 'completeness': 'complete'}
        assert rpc('quality_document_save', mismatch, True)['data']['detail']['reason_code'] == 'document_content_hash_mismatch'
        missing = rpc('task_snapshot', {'task_id': 'agent-board-not-run', 'view': 'summary'}, True)
        assert 'agent_task_get' in missing['hint'] and 'agent_task_id' in missing['hint']
        with patch('mino_nexus.resources.node_plugin_call.call_plugin', return_value={'ok': False,
                'status': 429, 'retry_after': 7, 'reason_code': 'rate_limited', 'summary': 'fixture throttle'}):
            rate = rpc('cli_query', {'plugin': 'feishu', 'command': ['docs', '+fetch'], 'node_id': 'fixture'}, True)
            assert rate['status'] == 429 and rate['retry_after'] == 7 and rate['wait_hint']['seconds'] == 7, rate
            assert not rate['automatic_replay_allowed']
        assert _worker_error('fixture', WorkerOverloaded('fixture'))['error']['data']['retry_after'] == 2
        assert not _worker_error('fixture', WorkerDeadline('fixture'))['error']['data']['retryable']
        assert retry_seconds('garbage') == 2 and retry_seconds('3.4') == 4 and retry_seconds('NaN') == 2
        assert Path(engine.url.database).resolve().parent == Path(tmp).resolve()
        print(f'PASS: {len(text.encode())} UTF-8 bytes through MCP chunks; idempotent retries; incomplete/offset/hash gates; missing ranges; stale binding/CAS; complete design publication; exact reconstruction; ID hint; CLI 429 propagated; worker overload hint')
        print('Isolated synthetic HTTP/MCP evidence only; no production state or business PASS.')


if __name__ == '__main__':
    main()
