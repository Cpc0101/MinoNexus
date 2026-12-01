#!/usr/bin/env python3
"""Authenticated Nexus -> registered owner -> separate Scout -> JSON RESULT smoke."""
import argparse
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    parser = argparse.ArgumentParser()
    sibling = Path(__file__).resolve().parents[2] / 'MinoScout'
    parser.add_argument('--scout-root', type=Path, default=sibling)
    parser.add_argument('--scout-python', type=Path, default=sibling / '.venv/bin/python')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='mino-source-wire-') as tmp:
        root = Path(tmp)
        os.environ.update(MINO_NEXUS_MODE='development', MINO_NEXUS_DATA_DIR=str(root / 'nexus'),
                          MINO_NEXUS_DEV_DATA_DIR=str(root / 'nexus'))
        from fastapi.testclient import TestClient
        from mino_nexus.app import create_app
        from mino_nexus.core import protocol as P
        from mino_nexus.core.database import engine
        from mino_nexus.resources.node_registry import get_registry
        client = TestClient(create_app())
        with (root / 'scout.log').open('w+') as log:
            client.headers['X-Mino-Client'] = 'workbench'
            def request(path, body, status=200):
                response = client.post(path, json=body)
                assert response.status_code == status, (path, response.status_code, response.text)
                return response.json().get('data', response.json())
            owner = request('/auth/register', {'email': 'wire@fixture.example.test',
                'password': 'Source-Wire-Fixture-123!', 'name': 'Wire owner'})
            client.headers['Authorization'] = 'Bearer ' + owner['token']
            project = request('/project/create', {'name': 'Source wire fixture'})['id']
            worker = subprocess.Popen([str(args.scout_python), str(args.scout_root / 'scripts/source_wire_worker.py'),
                str(root / 'scout')], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True)
            sent = []
            def send(message_type, payload, **kwargs):
                assert message_type == P.MsgType.EXECUTE
                sent.append(payload)
                wire = P.dumps(P.Envelope(type=message_type, msg_id='source-request',
                    ts='2026-12-02T00:00:00Z', payload=payload))
                worker.stdin.write(json.dumps(wire) + '\n'); worker.stdin.flush()
                with selectors.DefaultSelector() as selector:
                    selector.register(worker.stdout, selectors.EVENT_READ)
                    if not selector.select(20):
                        log.flush(); log.seek(0)
                        raise AssertionError('Scout wire timeout: ' + log.read()[-4000:])
                line = worker.stdout.readline()
                if not line:
                    log.flush(); log.seek(0)
                    raise AssertionError('Scout exited: ' + log.read()[-4000:])
                return P.loads(json.loads(line)).payload
            try:
                registry = get_registry()
                registration = P.Register(node_id='sourcewire000001', token='fixture', platform='',
                    scout_version='fixture', host={'os': 'mac'}, platform_contract_version=1,
                    runtime_capabilities=[], scout_process_generation='fixture-process', plugins_ready=True,
                    plugins=[{'class': 'mcp', 'id': 'figma', 'installed': True,
                              'configured': True, 'design_read_version': 1}])
                registry.register(registration, send, owner_user_id=owner['user_id'])
                assert registry.get_node(registration.node_id).plugins[0]['design_read_version'] == 1
                index = request('/runtime/figma/read', {'file_key': 'ABCDEF', 'node_id': registration.node_id})
                assert index['items'][0]['id'] == '1:1' and index['version'] == 'v1'
                from mino_nexus.api import rMcp
                with patch.object(rMcp.assistant_store, 'resolve_probe_token', return_value=None), \
                     patch.object(rMcp.assistant_store, 'resolve_mcp_token', return_value=owner['user_id']):
                    rpc = client.post('/mcp', headers={'Authorization': 'Bearer mino_mcp_fixture'}, json={
                        'jsonrpc': '2.0', 'id': 'source-wire', 'method': 'tools/call', 'params': {
                            'name': 'tool_invoke', 'arguments': {'name': 'figma_read',
                                'arguments': {'file_key': 'ABCDEF', 'node_id': registration.node_id}}}})
                    assert rpc.status_code == 200, rpc.text
                    value = rpc.json()['result']
                    assert not value.get('isError'), value
                    result = json.loads(value['content'][0]['text'])
                    assert 'Invitation' in json.dumps(result), result
                body = {'request_id': 'wire-import', 'title': 'Wire snapshot', 'url': 'https://www.figma.com/design/ABCDEF/Design?node-id=1-1',
                        'version': 'v1', 'node_id': registration.node_id}
                document = request(f'/project/{project}/quality/documents/figma', body)
                assert document['provenance']['file_key'] == 'ABCDEF'
                count = len(sent)
                assert request(f'/project/{project}/quality/documents/figma', body)['id'] == document['id']
                assert len(sent) == count
                rate = request('/runtime/figma/read', {'file_key': 'RATELIMIT', 'node_id': registration.node_id}, 429)
                assert rate['detail']['retry_after'] == '7'
                other = request('/auth/register', {'email': 'other-wire@fixture.example.test',
                    'password': 'Source-Wire-Fixture-123!', 'name': 'Other'})
                client.headers['Authorization'] = 'Bearer ' + other['token']
                count = len(sent)
                request('/runtime/figma/read', {'file_key': 'ABCDEF', 'node_id': registration.node_id}, 409)
                assert len(sent) == count
                assert all('isolated-fixture-pat' not in json.dumps(P.dumps(P.Envelope(
                    type=P.MsgType.EXECUTE, msg_id='check', ts='', payload=x))) for x in sent)
                assert Path(engine.url.database).parent.resolve() == (root / 'nexus').resolve()
                print(json.dumps({'ok': True, 'checks': ['registered owner routing', 'real ScoutCore dispatch',
                    'two-protocol JSON roundtrip', 'MCP tool_invoke dispatch', 'immutable import/replay', 'rate-limit preservation',
                    'cross-owner rejection', 'no credential on wire'], 'upstream': 'simulated'}))
            finally:
                worker.stdin.close()
                try:
                    worker.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    worker.kill(); worker.wait()
                worker.stdout.close()


if __name__ == '__main__':
    main()
