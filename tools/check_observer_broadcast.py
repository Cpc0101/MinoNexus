#!/usr/bin/env python3
"""Bounded thread ingress, account fencing and socket lifecycle without network."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

from fastapi import FastAPI
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

CHECKS = []


class Socket:
    def __init__(self, slow=False):
        self.frames = []
        self.entered = asyncio.Event()
        self.closed = asyncio.Event()
        self.release = asyncio.Event()
        if not slow:
            self.release.set()
        self.active = 0
        self.peak = 0
        self.close_code = None

    async def send_text(self, text):
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            self.entered.set()
            await self.release.wait()
            self.frames.append(json.loads(text))
        finally:
            self.active -= 1

    async def close(self, *, code, reason):
        assert not self.active, 'Socket closed during a frame write'
        self.close_code = code
        self.closed.set()


async def until(condition):
    async with asyncio.timeout(4):
        while not condition():
            await asyncio.sleep(0.002)


def frame(run='owner-a', *, terminal=False, seq=0):
    return {'type': 'testing_task' if terminal else 'agent_step',
            'data': {'run_id': run, 'app_id': 'fixture-app', 'event': 'case_finished' if terminal else 'step', 'seq': seq}}


async def main():
    from sqlalchemy import event
    from mino_nexus.api import rAuth
    from mino_nexus.api.ws import observer_dispatch as dispatch, observers
    from mino_nexus.casework import run_store
    from mino_nexus.core import browser_origins, database
    from mino_nexus.core.schema_contract import initialize_current_schema
    from mino_nexus.models.auth import AuthSession
    from mino_nexus.platform import auth_store
    from mino_nexus.platform.identity import current_user_id, execution_user
    from mino_nexus.resources import access_scope

    initialize_current_schema(database.engine, database.Base.metadata)
    database._ready = True
    now = auth_store._now()
    tokens = {'token-a': 'a', 'other-a': 'a', 'token-b': 'b', 'token-star': '*'}
    with database.session_scope() as db:
        for token, uid in tokens.items():
            db.add(AuthSession(token=token, user_id=uid, expires_at=now + 3600, extra={'user_id': uid}))
        db.add(AuthSession(token='expired', user_id='a', expires_at=now - 1, extra={'user_id': 'a'}))
        db.add(AuthSession(token='mismatched', user_id='a', expires_at=now + 60, extra={'user_id': 'b'}))

    def owner_of(run):
        assert not current_user_id(), 'Producer context leaked into batch resolution'
        if run == 'missing':
            return None
        uid = 'b' if run.startswith('owner-b') else '*' if run == 'literal-star' else 'a'
        return {'owner_user_id': uid}

    queries = []
    route_checks = []
    real_owner = observers._event_owner

    def query(conn, cursor, statement, parameters, context, executemany):
        if 'SELECT sessions.token, sessions.user_id, sessions.extra' in statement:
            queries.append(tuple(p for p in parameters if isinstance(p, str)))

    def traced_owner(route):
        route_checks.append(route)
        return real_owner(route)

    event.listen(database.auth_reader, 'before_cursor_execute', query)
    assert auth_store.observer_session_owners(('token-a', 'expired', 'mismatched')) == {'token-a': 'a'}
    queries.clear()
    CHECKS.append('batch_auth_rejects_expired_and_owner_mismatch')

    with (patch.object(run_store, 'get', side_effect=owner_of),
          patch.object(observers, '_event_owner', side_effect=traced_owner),
          patch.object(dispatch, 'MAX_INGRESS', 12),
          patch.object(dispatch, 'MAX_PER_SOCKET', 4),
          patch.object(dispatch, 'COALESCE_SEC', 0.010),
          patch.object(dispatch, 'AUTH_SWEEP_SEC', 0.5)):
        loop = asyncio.get_running_loop()
        observers.set_loop(loop)
        hub = observers._DISPATCHER
        try:
            tabs = [Socket() for _ in range(6)]
            a_clients = [hub.attach(tab, 'token-a', 'a') for tab in tabs]
            b, star = Socket(), Socket()
            b_client = hub.attach(b, 'token-b', 'b')
            star_client = hub.attach(star, 'token-star', '*')
            await until(lambda: not any(client.unverified for client in [*a_clients, b_client, star_client]))
            assert len(queries) == 1 and set(queries.pop()) == {'token-a', 'token-b', 'token-star'}

            wakes = []
            orig_wake = loop.call_soon_threadsafe

            def count_wake(callback, *args, **kwargs):
                if getattr(callback, '__self__', None) is hub._wake and callback.__name__ == 'set':
                    wakes.append(None)
                return orig_wake(callback, *args, **kwargs)

            def produce():
                with execution_user('a'):
                    for seq in range(1500):
                        observers.broadcast_sync(frame(seq=seq))

            with patch.object(loop, 'call_soon_threadsafe', side_effect=count_wake):
                threads = [threading.Thread(target=produce) for _ in range(4)]
                for thread in threads:
                    thread.start()
                # Keep the consumer unscheduled until producer calls are queued.
                for thread in threads:
                    thread.join(4)
                    assert not thread.is_alive()
                with execution_user('a'):
                    observers.broadcast_sync(frame(seq=9999))
                assert len(hub._ingress) == 1 and len(wakes) == 1
            await until(lambda: all(tab.frames for tab in tabs))
            assert all(len(tab.frames) == 1 and tab.frames[0]['data']['seq'] == 9999 for tab in tabs)
            assert not b.frames and not star.frames and len(route_checks) == 1
            assert [batch for batch in queries if set(batch) == {'token-a'}] == [('token-a',)]
            queries.clear()
            CHECKS.append('event_storm_coalesces_and_deduplicates_tab_auth')

            with execution_user('b'):
                observers.broadcast_sync(frame(run='owner-a', seq=700))
                observers.broadcast_sync(frame(run='owner-b', seq=701))
            with execution_user('a'):
                observers.broadcast_sync(frame(run='missing', seq=702))
            with execution_user('*'):
                observers.broadcast_sync(frame(run='literal-star', seq=703))
            await until(lambda: bool(star.frames) and bool(b.frames))
            assert [m['data']['seq'] for m in b.frames] == [701]
            assert [m['data']['seq'] for m in star.frames] == [703]
            assert all([m['data']['seq'] for m in t.frames] == [9999] for t in tabs)
            CHECKS.append('authoritative_owner_and_literal_owner_not_wildcard')

            with patch.object(access_scope, 'is_physical_device', return_value=True):
                with execution_user('a'):
                    observers.broadcast_sync({'type': 'agent_step', 'data': {'sn': 'shared-device'}})
                await until(lambda: all(len(tab.frames) > 1 for tab in tabs))
                assert len(b.frames) == len(star.frames) == 1
                observers.broadcast_sync({'type': 'device_notice', 'data': {'sn': 'shared-device'}})
                await until(lambda: all(tab.frames[-1]['type'] == 'device_notice' for tab in [*tabs, b, star]))
            CHECKS.append('physical_device_shares_genuine_device_notice_only')

            progress_start = len(tabs[0].frames)
            with execution_user('a'):
                for i in range(70):
                    observers.broadcast_sync(frame(run=f'owner-a-{i}'))
            assert len(hub._ingress) == 12
            await until(lambda: all(len(tab.frames) == progress_start + 4 for tab in tabs)
                        and not any(t.pending or t.sending for t in a_clients))
            assert all(hub.contains(client) for client in a_clients)
            assert b.frames[-1]['type'] == 'device_notice'
            CHECKS.append('distinct_progress_storm_caps_ingress_without_closing_healthy_tabs')

            slow = Socket(slow=True)
            slow_client = hub.attach(slow, 'token-a', 'a')
            fast_count = len(tabs[0].frames)
            for seq in range(7):
                with execution_user('a'):
                    observers.broadcast_sync(frame(run=f'owner-a-finish-{seq}', terminal=True, seq=seq))
                await until(lambda: len(tabs[0].frames) == fast_count + seq + 1)
                assert len(slow_client.pending) <= 4 and slow.peak <= 1
            await until(slow.closed.is_set)
            assert slow.close_code == 1013 and not hub.contains(slow_client)
            assert not slow.frames and not slow_client.writer._pending and not slow_client.pending
            assert [m['data']['seq'] for m in tabs[0].frames[-7:]] == list(range(7))
            CHECKS.append('slow_consumer_closes_without_delaying_peers')

            # A terminal notification lost before routing forces only affected tabs to reread.
            with execution_user('a'):
                for seq in range(13):
                    observers.broadcast_sync(frame(run=f'owner-a-overflow-{seq}', terminal=True))
            await until(lambda: all(tab.closed.is_set() for tab in tabs))
            assert all(tab.close_code == 1013 for tab in tabs)
            assert hub.contains(b_client) and hub.contains(star_client)
            CHECKS.append('ingress_overflow_reconciles_only_affected_owner')

            idle, blocked, replacement = Socket(), Socket(slow=True), Socket()
            idle_client = hub.attach(idle, 'token-a', 'a')
            blocked_client = hub.attach(blocked, 'token-a', 'a')
            replacement_client = hub.attach(replacement, 'other-a', 'a')
            await until(lambda: not any(client.unverified for client in (idle_client, blocked_client, replacement_client)))
            with execution_user('a'):
                observers.broadcast_sync(frame(terminal=True, seq=800))
            await asyncio.wait_for(blocked.entered.wait(), 2)

            app = FastAPI()
            app.include_router(rAuth.router)
            observers.register_routes(app)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture.test') as http:
                response = await http.post('/auth/logout', headers={'Authorization': 'Bearer token-a'})
            assert response.status_code == 200 and response.json()['msg'] == '已退出'
            assert idle.close_code == blocked.close_code == 1008 and not blocked.frames
            assert blocked_client.sending is None and not blocked_client.writer._pending
            assert auth_store.session_of('token-a') is None
            assert hub.contains(replacement_client) and hub.contains(b_client)
            CHECKS.append('logout_revokes_idle_and_active_same_token_only')

            auth_store.logout('token-b')  # A revocation not delivered by the HTTP handler.
            await until(b.closed.is_set)
            assert b.close_code == 1008 and not hub.contains(b_client)
            CHECKS.append('idle_bulk_sweep_detects_revocation_without_push')

            gone = Socket(slow=True)
            gone_client = hub.attach(gone, 'other-a', 'a')
            with execution_user('a'):
                observers.broadcast_sync(frame(terminal=True, seq=801))
            await asyncio.wait_for(gone.entered.wait(), 2)
            assert hub.detach(gone_client)
            await until(lambda: gone_client.sending is None and not gone_client.writer._pending)
            assert not gone.active and not gone.frames
            CHECKS.append('client_disconnect_releases_inflight_frame')

            incoming, outgoing = asyncio.Queue(), asyncio.Queue()
            scope = dict(type='websocket', asgi=dict(version='3.0', spec_version='2.4'), http_version='1.1',
                         scheme='ws', path='/ws', raw_path=b'/ws', root_path='', query_string=b'token=other-a',
                         headers=[], client=('fixture', 1), server=('fixture', 80), subprotocols=[])
            incoming.put_nowait(dict(type='websocket.connect'))
            previous_clients = set(hub._clients)
            with patch.object(browser_origins, 'browser_origin_allowed', return_value=True):
                request = asyncio.create_task(app(scope, incoming.get, outgoing.put))
                try:
                    accepted = await asyncio.wait_for(outgoing.get(), 2)
                    assert accepted['type'] == 'websocket.accept'
                    await until(lambda: set(hub._clients) != previous_clients)
                    with execution_user('a'):
                        observers.broadcast_sync(frame(terminal=True, seq=802))
                    sent = await asyncio.wait_for(outgoing.get(), 2)
                    assert sent['type'] == 'websocket.send' and json.loads(sent['text'])['data']['seq'] == 802
                finally:
                    incoming.put_nowait(dict(type='websocket.disconnect', code=1000))
                    await asyncio.wait_for(request, 2)
            assert set(hub._clients) == previous_clients and outgoing.empty()
            CHECKS.append('asgi_websocket_disconnect_removes_subscriber')
        finally:
            await observers.stop()
            event.remove(database.auth_reader, 'before_cursor_execute', query)
        assert hub._pump.done() and not hub._closing and not hub._clients and not hub._ingress
        CHECKS.append('shutdown_closes_dispatcher_and_connections')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='nexus-observer-fanout-') as temp:
        os.environ['MINO_NEXUS_DATA_DIR'] = os.environ['MINO_NEXUS_DEV_DATA_DIR'] = temp
        asyncio.run(main())
    print(json.dumps({'ok': True, 'checks': CHECKS}))
