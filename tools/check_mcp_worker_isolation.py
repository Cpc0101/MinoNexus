#!/usr/bin/env python3
"""Offline stalled-worker reproduction and isolated MCP request checks."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextvars
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def exercise():
    from fastapi import FastAPI
    import httpx
    from mino_nexus.api import rMcp
    from mino_nexus.core.bounded_workers import BoundedWorkers, WorkerOverloaded, WorkerDeadline

    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
    release = threading.Event()
    entered = [threading.Event(), threading.Event()]
    def hold(signal):
        signal.set()
        assert release.wait(5)
    blocked = [asyncio.create_task(asyncio.to_thread(hold, signal)) for signal in entered]
    for signal in entered:
        while not signal.is_set():
            await asyncio.sleep(.001)
    try:
        await asyncio.wait_for(asyncio.to_thread(lambda: True), .03)
    except asyncio.TimeoutError:
        print('REPRODUCED: shared default executor starvation blocks even trivial authentication work')
    else:
        raise AssertionError('Unpatched shared executor did not stall')

    auth = BoundedWorkers('fixture-auth', 1)
    control = BoundedWorkers('fixture-control', 1)
    tools = BoundedWorkers('fixture-tools', 2)
    tool_release = threading.Event()
    executed = []
    marker = contextvars.ContextVar('fixture-identity', default='missing')
    marker.set('preserved')
    def handle(uid, msg, scope):
        assert uid == 'fixture-owner' and marker.get() == 'preserved'
        name = (msg.get('params') or {}).get('name')
        executed.append(name)
        if name == 'device_list':
            assert tool_release.wait(5)
        return {'jsonrpc': '2.0', 'id': msg['id'], 'result': {'ok': True}}
    def budget(msg):
        pool, timeout = original_budget(msg)
        return pool, .03 if pool is tools else .5
    original_budget = rMcp._dispatch_budget
    app = FastAPI()
    app.include_router(rMcp.router)
    headers = {'Authorization': 'Bearer mino_mcp_offline-fixture'}
    try:
        with patch.object(rMcp, '_AUTH_WORKERS', auth), patch.object(rMcp, '_CONTROL_WORKERS', control), \
             patch.object(rMcp, '_TOOL_WORKERS', tools), patch.object(rMcp, '_dispatch_budget', side_effect=budget), \
             patch.object(rMcp, '_handle_owned', side_effect=handle), \
             patch.object(rMcp.assistant_store, 'resolve_probe_token', return_value=False), \
             patch.object(rMcp.assistant_store, 'resolve_mcp_token', return_value='fixture-owner'):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://offline.invalid') as client:
                async def call(name, rid=1, arguments=None):
                    msg = {'jsonrpc': '2.0', 'id': rid, 'method': 'tools/call',
                           'params': {'name': name, 'arguments': arguments or {}}}
                    response = await asyncio.wait_for(client.post('/mcp', headers=headers, json=msg), 1)
                    assert response.status_code == 200
                    return response.json()
                initialized = await asyncio.wait_for(client.post('/mcp', headers=headers,
                    json={'jsonrpc': '2.0', 'id': 0, 'method': 'initialize'}), 1)
                initialized.raise_for_status()
                headers['Mcp-Session-Id'] = initialized.headers['Mcp-Session-Id']
                assert (await call('agent_guide'))['result']['ok']
                assert (await call('task_cancel', 11, {'task_id': 'fixture'}))['result']['ok']
                print('PASS: MCP session issuance, validation and cancel dispatch survive default-executor saturation')
                for rid in (2, 3):
                    data = (await call('device_list', rid))['error']['data']
                    assert data['reason_code'] == 'mcp_outcome_unknown' and not data['retryable']
                    assert data['operation_started']
                data = (await call('device_list', 4))['error']['data']
                assert data['reason_code'] == 'mcp_overloaded' and data['retryable']
                assert not data['operation_started'] and executed.count('device_list') == 2
                assert (await call('tool_invoke', 5, {'name': 'agent_task_get', 'arguments': {'task_id': 'fixture'}}))['result']['ok']
                assert (await call('tool_search', 6))['result']['ok']
                print('PASS: timed-out tools retain capacity; excess calls never dispatch; guide/discovery/task reads stay isolated')
                async def unavailable(*args):
                    await auth.run(lambda: tool_release.wait(5), timeout=.03, label='auth-fixture')
                with patch.object(rMcp, '_authenticate_token', side_effect=unavailable):
                    response = await client.post('/mcp', headers=headers, json={'id': 7})
                    assert response.status_code == 503 and response.headers['Retry-After'] == '2'
                    assert not response.json()['operation_started']
                with patch.object(rMcp.assistant_store, 'resolve_mcp_token', return_value=None):
                    # Auth capacity is still held by the timed-out worker.
                    response = await client.post('/mcp', headers=headers, json={'id': 8})
                    assert response.status_code == 503
                assert len(executed) == 7
                print('PASS: auth timeout/overload is explicit 503, not a fabricated 401 or dispatched operation')
            assert original_budget({'method': 'tools/call', 'params': {'name': 'cli_query', 'arguments': {'timeout_sec': 1800}}})[1] == 1815
            def wait_message(name, arguments):
                return {'jsonrpc': '2.0', 'id': 9, 'method': 'tools/call',
                        'params': {'name': name, 'arguments': arguments}}
            assert rMcp._is_async_wait(wait_message('task_wait', {'timeout_sec': 10}))
            assert rMcp._is_async_wait(wait_message('tool_invoke', {'name': 'debug_case_wait', 'arguments': {}}))
            for msg in (wait_message(['invalid'], {}), wait_message('task_wait', []),
                        wait_message('tool_invoke', {'name': 'case_run'}),
                        {**wait_message('task_wait', {}), 'id': True}):
                assert not rMcp._is_async_wait(msg) and original_budget(msg)[0] is tools
            print('PASS: only recognized RPC wait reads bypass the synchronous tool pool; CLI retains its long-call budget')
    finally:
        release.set()
        tool_release.set()
        await asyncio.gather(*blocked)
        for pool in (auth, control, tools):
            pool.close()

    pool = BoundedWorkers('fixture-cancel', 1)
    release = threading.Event()
    entered = threading.Event()
    task = asyncio.create_task(pool.run(hold, entered, timeout=2, label='cancel-fixture'))
    try:
        while not entered.is_set():
            await asyncio.sleep(.001)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        try:
            await pool.run(lambda: True, timeout=.1, label='excess')
        except WorkerOverloaded:
            pass
        else:
            raise AssertionError('Client cancellation released running thread capacity')
    finally:
        release.set()
        pool.close()
    print('PASS: client cancellation never claims that a running worker stopped')

    pool = BoundedWorkers('fixture-worker-error', 1)
    def own_timeout():
        raise TimeoutError('worker-owned')
    try:
        await pool.run(own_timeout, timeout=1, label='own-timeout')
    except WorkerDeadline:
        raise AssertionError('Worker TimeoutError misclassified as admission deadline')
    except TimeoutError as exc:
        assert str(exc) == 'worker-owned'
    finally:
        pool.close()
    print('PASS: worker exceptions preserve their original classification; ContextVars preserved')


def main():
    with tempfile.TemporaryDirectory(prefix='mino-mcp-isolation-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        asyncio.run(exercise())
    print('Offline synthetic evidence only; no live MCP or business PASS claim.')


if __name__ == '__main__':
    main()
