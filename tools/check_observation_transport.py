#!/usr/bin/env python3
"""Exercise evidence and report downloads with an in-process ASGI client and Scout socket."""
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

SESSION = '/case-runner/sessions/session'
REPORT = '/case-runner/tasks/task/allure/report.zip?report_id=report'
RECORD = dict(node_id='node', owner_user_id='owner', task_id='task', session_id='session', attempt_id='attempt',
              case_id='case', sn='fixture')
REPORT_BYTES = b'first chunk,second chunk'
ARTIFACT_BYTES = b'\x89PNG\r\n\x1a\nimage'
CHECKS = []


def digest(data):
    return hashlib.sha256(data).hexdigest()


class Client:
    def __init__(self, app, url, *, stall=False, fail_body=None, method='GET', headers=None):
        self.received = []
        self.messages = asyncio.Queue()
        self.body_attempted = asyncio.Event()
        self.active_receivers = 0
        self.stall = stall
        self.fail_body = fail_body
        self.body_count = 0
        path, _, query = url.partition('?')
        headers = headers if headers is not None else [(b'authorization', b'Bearer fixture')]
        self.scope = dict(type='http', asgi=dict(version='3.0', spec_version='2.4'), http_version='1.1',
                          method=method, scheme='http', path=path, raw_path=path.encode(), root_path='',
                          query_string=query.encode(), headers=headers, client=('test', 1), server=('test', 80))
        self.messages.put_nowait(dict(type='http.request', body=b'', more_body=False))
        self.task = asyncio.create_task(app(self.scope, self.receive, self.send))

    async def receive(self):
        self.active_receivers += 1
        try:
            assert self.active_receivers == 1, 'Concurrent ASGI receive consumers'
            return await self.messages.get()
        finally:
            self.active_receivers -= 1

    async def send(self, message):
        if message.get('body'):
            self.body_count += 1
            if self.body_count == self.fail_body:
                self.body_attempted.set()
                raise OSError('fixture disconnected during send')
            if self.stall:
                self.body_attempted.set()
                await asyncio.Future()
        self.received.append(message)

    def disconnect(self):
        self.messages.put_nowait(dict(type='http.disconnect'))

    async def finish(self):
        try:
            await asyncio.wait_for(self.task, 4)
        finally:
            assert not self.active_receivers, 'ASGI receive was not released'

    @property
    def status(self):
        return next((m['status'] for m in self.received if m['type'] == 'http.response.start'), None)

    @property
    def headers(self):
        return dict(self.received[0]['headers'])

    @property
    def body(self):
        return b''.join(m.get('body', b'') for m in self.received)

    @property
    def completed(self):
        return any(m['type'] == 'http.response.body' and not m.get('more_body') for m in self.received)


class ScoutSocket:
    def __init__(self, protocol):
        self.protocol = protocol
        self.frames = asyncio.Queue()

    async def send_text(self, raw):
        self.frames.put_nowait(self.protocol.loads(json.loads(raw)))

    async def take(self, capability, offset=None, timeout=15):
        frame = await asyncio.wait_for(self.frames.get(), 4)
        assert frame.payload.capability_id == capability, frame
        assert frame.payload.timeout_sec == timeout, frame
        assert all(frame.payload.params.get(key) == RECORD[key] for key in
                   ('task_id', 'session_id', 'attempt_id', 'owner_user_id')), frame
        if offset is not None:
            assert frame.payload.params['offset'] == offset
        return frame


def payload(start, data, total):
    return dict(offset=start, bytes_read=len(data), total_size=total, data_base64=base64.b64encode(data).decode(),
                eof=start + len(data) == total)


async def main():
    import anyio.to_thread
    from fastapi import FastAPI, HTTPException
    from mino_nexus.api import client_gate, deps, middleware, rCaseRunner, rDevelopmentEvidence, rObserve
    from mino_nexus.api.ws import node as node_api
    from mino_nexus.core import protocol as P
    from mino_nexus.loop import allure_reports as reports, scout_record_proxy as proxy
    from mino_nexus.platform import session_auth
    from mino_nexus.platform.identity import execution_user, require_user_id

    app = FastAPI()
    app.add_middleware(middleware.ExecutionUserMiddleware)
    app.add_middleware(client_gate.ClientGateMiddleware)
    for router in (rCaseRunner.router, rDevelopmentEvidence.router, rObserve.router):
        app.include_router(router)

    @app.get('/unrelated')
    def unrelated():
        return {'ok': True}

    def auth():
        return {'user_id': require_user_id()}

    app.dependency_overrides[deps.current_session] = auth
    socket = ScoutSocket(P)
    connection = node_api.NodeConnection(socket)
    connection.node_id = 'node'
    node = SimpleNamespace(alive=True, send=connection.request, owner_user_id='owner')
    registry = SimpleNamespace(get_node=lambda node_id: node if node_id == 'node' else None)
    index = dict(report_id='report', anchor_session_id='session', node_id='node', sealed=True,
                 archive_size_bytes=len(REPORT_BYTES), archive_sha256=digest(REPORT_BYTES))
    streams = []
    original_read_async = reports.read_async

    def find_record(sid, owner):
        assert require_user_id() == owner
        return RECORD if (sid, owner) == ('session', 'owner') else None

    def resolve_session(authorization):
        if authorization == 'Bearer fixture':
            return {'user_id': 'owner'}
        if authorization == 'Bearer unrelated':
            return {'user_id': 'unrelated'}
        raise HTTPException(401)

    def find_task(tid):
        return dict(allure_report=index) if tid == 'task' and require_user_id() == 'owner' else None

    async def tracked_read(*args):
        result = await original_read_async(*args)
        streams.append(result[1])
        return result

    def reply(frame, *, data=None, error=''):
        result = P.Result('task', P.EventStatus.FAIL if error else P.EventStatus.PASS, data=data or {}, error=error)
        connection._waiters[frame.msg_id].set_result(result)

    def check_idle():
        assert not connection._waiters and not connection._request_identities
        assert not connection._writer._pending and socket.frames.empty()
        assert all(generator.ag_frame is None for generator in streams), 'Report iterator leak'

    def report_data(start, data):
        return dict(report_id='report', filename='report.zip', **payload(start, data, len(REPORT_BYTES)))

    # The sole AnyIO thread stays available while six real NodeConnection requests wait.
    limiter = anyio.to_thread.current_default_thread_limiter()
    previous = limiter.total_tokens
    limiter.total_tokens = 1
    try:
        with (patch.object(proxy, 'get_registry', return_value=registry),
              patch.object(node_api, 'get_registry', return_value=registry),
              patch.object(proxy.scout_record_store, 'get', side_effect=find_record),
              patch.object(reports.run_store, 'get', side_effect=find_task),
              patch.object(reports, 'read_async', side_effect=tracked_read),
              patch.object(session_auth, 'resolve_session', side_effect=resolve_session),
              patch.object(proxy, 'run_sync', side_effect=AssertionError('HTTP did not await Scout directly'))):
            clients = [Client(app, SESSION + '/record') for _ in range(6)]
            frames = [await socket.take('record.status') for _ in clients]
            assert len(connection._waiters) == 6
            client = Client(app, '/unrelated')
            await client.finish()
            assert client.status == 200
            for client in clients:
                client.disconnect()
            await asyncio.gather(*(client.finish() for client in clients))
            assert all(client.status != 200 for client in clients)
            assert all(frame.msg_id not in connection._waiters for frame in frames)
            check_idle()
            CHECKS.extend(('worker_availability', 'observation_disconnect_releases_waiters'))

            client = Client(app, SESSION + '/record')
            reply(await socket.take('record.status'), data={**RECORD, 'status': 'pass', 'state': 'completed',
                'summary_version': 1, 'last_event_seq': 0, 'sealed': True, 'detail_availability': 'available'})
            await client.finish()
            assert client.status == 200 and json.loads(client.body)['data']['record_source'] == 'scout'
            client = Client(app, SESSION + '/record', headers=[(b'authorization', b'Bearer unrelated')])
            await client.finish()
            assert client.status == 404
            check_idle()
            CHECKS.append('summary_and_owner')

            client = Client(app, SESSION + '/network', headers=[(b'authorization', b'Bearer unrelated')])
            await client.finish()
            assert client.status == 404 and json.loads(client.body) == {'detail': {'reason_code': 'record_not_found'}}
            client = Client(app, SESSION + '/network?method=OTHER')
            await client.finish()
            assert client.status == 422 and json.loads(client.body) == {'detail': 'network_query_invalid'}
            check_idle()
            CHECKS.append('network_not_found_and_query_error_shape')

            for action in ('ok', 'corrupt', 'expired'):
                client = Client(app, SESSION + '/artifacts/media')
                frame = await socket.take('record.artifact', 0)
                if action == 'expired':
                    reply(frame, error='artifact_expired')
                else:
                    content = ARTIFACT_BYTES
                    wanted = digest(content if action == 'ok' else b'different')
                    reply(frame, data=dict(artifact_id='media', mime_type='image/png', sha256=wanted,
                                          **payload(0, content, len(content))))
                await client.finish()
                if action == 'ok':
                    assert client.status == 200 and client.body == ARTIFACT_BYTES
                    assert client.headers[b'etag'] == f'"{digest(ARTIFACT_BYTES)}"'.encode()
                    assert client.headers[b'content-disposition'] == b'attachment'
                    assert client.headers[b'cache-control'] == b'private, no-store'
                else:
                    status, reason = (410, 'artifact_expired') if action == 'expired' else (502, 'record_contract_invalid')
                    assert client.status == status and json.loads(client.body)['detail']['reason_code'] == reason
            CHECKS.append('artifact_headers_status_and_digest')

            client = Client(app, SESSION + '/artifacts/media/chunk?offset=2&length=2')
            reply(await socket.take('record.artifact', 2), data=dict(artifact_id='media', mime_type='text/plain',
                  sha256=digest(b'hello'), **payload(2, b'll', 5)))
            await client.finish()
            data = json.loads(client.body)['data']
            assert client.status == 200 and data['text'] == 'll' and data['eof'] is False
            check_idle()
            CHECKS.append('bounded_public_chunk')

            async def time_out(mtype, request, *, timeout):
                assert timeout <= 0.5
                return await connection.request(mtype, request, timeout=10.0)

            with (patch.object(node, 'send', side_effect=time_out),
                  patch.object(connection, '_is_current', return_value=True),
                  execution_user('owner')):
                pending = asyncio.create_task(proxy.read_artifact_async(RECORD, 'media', timeout_sec=0.5))
                frame = await asyncio.wait_for(socket.frames.get(), 4)
                assert frame.payload.timeout_sec <= 0.5
                try:
                    await asyncio.wait_for(pending, 4)
                except proxy.RecordReadError as exc:
                    assert exc.status_code == 503 and exc.reason_code == 'evidence_temporarily_unavailable'
                else:
                    raise AssertionError('Artifact total deadline did not cancel the pending RPC')
            check_idle()
            CHECKS.append('artifact_deadline_releases_waiter')

            client = Client(app, SESSION + '/screenshot?seq=1')
            reply(await socket.take('record.events'), data=dict(items=[dict(seq=1, type='observe/screen',
                  ts='fixture', payload=dict(artifact_id='media', mime_type='image/png'))],
                  next_seq=1, high_watermark=1, has_more=False, sealed=True))
            await socket.take('record.artifact', 0)
            client.disconnect()
            await client.finish()
            assert client.status != 200
            check_idle()
            CHECKS.append('screenshot_disconnect_between_stages')

            with patch.object(node, 'alive', False):
                client = Client(app, REPORT)
                await client.finish()
            assert client.status == 503
            assert json.loads(client.body)['detail']['reason_code'] == 'evidence_temporarily_unavailable'
            check_idle()

            client = Client(app, REPORT)
            await socket.take('report.file', 0, timeout=30)
            client.disconnect()
            await client.finish()
            assert client.status != 200
            check_idle()
            CHECKS.extend(('report_first_error_before_headers', 'report_prefetch_disconnect_closes_iterator'))

            first, second = REPORT_BYTES.split(b',', 1)
            first += b','
            for action in ('stall', 'broken_socket', 'disconnect', 'corrupt', 'ok'):
                client = Client(app, REPORT, stall=action == 'stall', fail_body=2 if action == 'broken_socket' else None)
                reply(await socket.take('report.file', 0, timeout=30), data=report_data(0, first))
                if action == 'stall':
                    await asyncio.wait_for(client.body_attempted.wait(), 4)
                    assert not connection._waiters and socket.frames.empty(), 'Read ahead while ASGI send was blocked'
                    client.disconnect()
                else:
                    frame = await socket.take('report.file', len(first), timeout=30)
                    assert client.body == first
                    if action == 'disconnect':
                        client.disconnect()
                    else:
                        tail = b'x' * len(second) if action == 'corrupt' else second
                        reply(frame, data=report_data(len(first), tail))
                if action == 'corrupt':
                    try:
                        await client.finish()
                    except ValueError as exc:
                        assert str(exc) == 'report_integrity_failed'
                    else:
                        raise AssertionError('Late report integrity error was swallowed')
                    assert client.body == first and not client.completed
                else:
                    await client.finish()
                    assert client.completed is (action == 'ok')
                    if action == 'ok':
                        assert client.body == REPORT_BYTES
                    if action == 'broken_socket':
                        assert client.body_attempted.is_set() and client.body == first
                assert client.status == 200
                assert client.headers[b'content-length'] == str(len(REPORT_BYTES)).encode()
                assert client.headers[b'etag'] == f'"{digest(REPORT_BYTES)}"'.encode()
                assert client.headers[b'content-disposition'] == b'attachment; filename="report.zip"'
                check_idle()
                CHECKS.append('report_' + action)

            client = Client(app, REPORT + '-old')
            await client.finish()
            assert client.status == 409 and json.loads(client.body)['detail'] == 'report_generation_changed'
            check_idle()
            CHECKS.append('report_generation_pin')
    finally:
        limiter.total_tokens = previous

    async def allowed(scope, receive, send):
        await send(dict(type='http.response.start', status=204, headers=[]))
        await send(dict(type='http.response.body', body=b'', more_body=False))

    gate = client_gate.ClientGateMiddleware(allowed)
    matrix = [
        ('GET', '/case-runner/read', '', '', 204, ''),
        ('GET', '/case-runner/read', 'mino_probe_fixture', '', 403, '这个令牌只能访问 MCP'),
        ('GET', '/case-runner/read', 'mino_oat_fixture', '', 403, '这个令牌只能访问 MCP'),
        ('GET', '/case-runner/read', 'mino_ort_fixture', '', 403, '刷新令牌不能当作访问令牌'),
        ('POST', '/mcp', 'mino_probe_fixture', '', 204, ''),
        ('POST', '/mcp', 'mino_ort_fixture', '', 204, ''),
        ('POST', '/mcp', 'mino_mcp_fixture', '', 204, ''),
        ('GET', '/case-runner/read', 'mino_ast_fixture', '', 204, ''),
        ('GET', '/other', 'mino_ast_fixture', '', 403, '助手 / MCP 只能调用工具表里登记过的接口'),
        ('GET', '/other', 'mino_mcp_fixture', '', 403, '助手 / MCP 只能调用工具表里登记过的接口'),
        ('POST', '/case-runner/read', '', 'console', 403, '控制台不能改模型密钥或下发用例。这些在 Mino Studio。'),
        ('GET', '/case-runner/read', '', 'console', 204, ''),
        ('POST', '/settings/ai/jobs/job', '', 'studio', 403, '该写操作仅允许 Mino Console（如 Jobs 编排、Studio 侧栏策略）。'),
        ('OPTIONS', '/case-runner/read', 'mino_oat_fixture', 'console', 204, ''),
    ]
    with patch.object(client_gate, '_api_token_allowed', side_effect=lambda path, method:
                      (path, method) == ('/case-runner/read', 'GET')):
        for method, path, token, product, status, message in matrix:
            headers = [(b'authorization', f'Bearer {token}'.encode()), (b'x-mino-client', product.encode())]
            client = Client(gate, path, headers=headers, method=method)
            await client.finish()
            assert client.status == status, (method, path, token, product)
            if message:
                assert json.loads(client.body) == {'detail': message}
    CHECKS.append(f'client_gate_{len(matrix)}_request_matrix')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='nexus-observation-') as path:
        os.environ['MINO_NEXUS_DATA_DIR'] = os.environ['MINO_NEXUS_DEV_DATA_DIR'] = path
        asyncio.run(main())
    print(json.dumps({'ok': True, 'checks': CHECKS}))
