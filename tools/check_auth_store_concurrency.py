#!/usr/bin/env python3
"""Concurrent auth transactions on disposable SQLite; no server, SMTP, or existing DB."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PASSWORD = 'fixture-only-password'
NOW = 1800000000
CHECKS = []


def require_error(action, error, detail):
    try:
        action()
    except error as exc:
        assert str(exc) == detail, str(exc)
    else:
        raise AssertionError(f'Expected rejection: {detail}')


def check():
    from sqlalchemy import event, inspect, select
    from mino_nexus.core import callback_scope, database, schema_migrations
    from mino_nexus.core.schema_contract import initialize_current_schema
    from mino_nexus.models.auth import AuthSession, AuthState, User
    from mino_nexus.platform import auth_store as auth, settings_store

    initialize_current_schema(database.engine, database.Base.metadata)
    database._ready = True  # The empty, disposable database does not need business bootstrap.
    with (patch.dict(os.environ, {'MINO_BOOTSTRAP_PASSWORD': PASSWORD}), ThreadPoolExecutor(max_workers=5) as pool):
        seeds = [pool.submit(auth.ensure_seed_users) for _ in range(5)]
        for seed in seeds:
            seed.result(8)
    assert len(auth.list_accounts()) == 1 and auth.list_accounts()[0]['username'] == 'admin'
    CHECKS.append('parallel_seed_creates_one_admin')

    with database.session_scope() as db:
        db.add(User(user_id='legacy-user', username='legacy', email=None, name='Legacy', role='user',
                    password_hash=auth._hash_password(PASSWORD), extra={}))
        db.add(AuthSession(token='legacy-session', user_id='legacy-user', expires_at=NOW + 3600, extra={}))
        db.add(AuthState(id='main', payload={'codes': [], 'agent_sessions': {}, 'retained': {'legacy': True}}))
    def auth_columns():
        schema = inspect(database.engine)
        return {table: [(col['name'], str(col['type']), col['nullable'], col['primary_key'])
                        for col in schema.get_columns(table)] for table in ('users', 'sessions', 'auth_state')}

    columns_before = auth_columns()
    with database.engine.begin() as conn:
        conn.exec_driver_sql(f'PRAGMA user_version = {schema_migrations.SCHEMA_VERSION - 1}')
    initialize_current_schema(database.engine, database.Base.metadata)
    assert columns_before == auth_columns()
    assert auth.session_of('legacy-session') == {'token': 'legacy-session', 'user_id': 'legacy-user', 'expires_at': NOW + 3600}
    assert auth.api_session_for('legacy-user')['name'] == 'Legacy'
    CHECKS.append('previous_schema_and_legacy_row_fallback')

    owner = auth.create_local_user('fixtureowner', PASSWORD)
    peer = auth.create_local_user('fixturepeer', PASSWORD)
    owner_id, peer_id = owner['user_id'], peer['user_id']

    def login(user):
        return auth.login(username=user['username'], password=PASSWORD)['token']

    first, already_revoked = login(owner), login(owner)
    logout_entered, allow_logout = threading.Event(), threading.Event()

    def wait_during_targeted_logout(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith('DELETE FROM sessions WHERE sessions.token =') and parameters == (first,):
            logout_entered.set()
            assert allow_logout.wait(8)

    event.listen(database.engine, 'before_cursor_execute', wait_during_targeted_logout)
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            removal = pool.submit(auth.logout, first)
            try:
                assert logout_entered.wait(8)
                new_owner = pool.submit(login, owner)
                new_peer = pool.submit(login, peer)
                pool.submit(auth.logout, already_revoked).result(8)
                owner_token, peer_token = new_owner.result(8), new_peer.result(8)
            finally:
                allow_logout.set()
            removal.result(8)
    finally:
        event.remove(database.engine, 'before_cursor_execute', wait_during_targeted_logout)
    assert auth.session_of(first) is None and auth.session_of(already_revoked) is None
    assert auth.session_of(owner_token)['user_id'] == owner_id
    assert auth.session_of(peer_token)['user_id'] == peer_id
    CHECKS.append('pending_logout_preserves_concurrent_logins_and_revocations')

    with ThreadPoolExecutor(max_workers=2) as pool:
        registrations = [pool.submit(auth.register, email=f'fixture{i}@example.test', username='fixturepair',
                                     password=PASSWORD) for i in range(2)]
        created = [future.result(8) for future in registrations]
    assert {row['username'] for row in created} == {'fixturepair', 'fixturepair1'}
    assert all(auth.session_of(row['token'])['user_id'] == row['user_id'] for row in created)
    assert auth.session_of(owner_token) and auth.session_of(peer_token)
    CHECKS.append('parallel_registration_preserves_accounts_and_sessions')

    victim = auth.create_local_user('fixturedelete', PASSWORD)
    victim_token = login(victim)
    purging, release = threading.Event(), threading.Event()
    verify_password = auth._verify_password

    def paused_verify(password, digest):
        result = verify_password(password, digest)
        purging.set()
        assert release.wait(8)
        return result

    with patch.object(auth, '_verify_password', side_effect=paused_verify):
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending_login = pool.submit(login, victim)
            try:
                assert purging.wait(8)
                pool.submit(auth.delete_account, victim['user_id'], actor_id=owner_id).result(8)
            finally:
                release.set()
            require_error(lambda: pending_login.result(8), PermissionError, '账号或密码不对')
    assert auth.session_of(victim_token) is None and auth.api_session_for(victim['user_id']) is None
    with database.session_scope() as db:
        assert not db.scalars(select(AuthSession).where(AuthSession.user_id == victim['user_id'])).all()
    assert auth.session_of(owner_token) and auth.session_of(peer_token)
    CHECKS.append('account_delete_prevents_orphan_session_after_verified_password')

    rollback = auth.create_local_user('fixturerollback', PASSWORD)
    rollback_token = login(rollback)
    with patch.object(callback_scope, 'require_callback_current', side_effect=RuntimeError('fixture rollback')):
        require_error(lambda: auth.delete_account(rollback['user_id'], actor_id=owner_id), RuntimeError, 'fixture rollback')
    assert auth.api_session_for(rollback['user_id']) and auth.session_of(rollback_token)
    CHECKS.append('account_and_sessions_delete_rolls_back_together')

    capped = auth.create_local_user('fixturecapacity', PASSWORD)
    capped_id = capped['user_id']
    capped_first, capped_second = login(capped), login(capped)
    with database.session_scope() as db:
        db.add(AuthSession(token='expired-fixture', user_id=peer_id, expires_at=NOW - 1, extra={}))
    barrier = threading.Barrier(16)
    with ThreadPoolExecutor(max_workers=16) as pool:
        futures = [pool.submit(lambda: (barrier.wait(8), login(capped))[1]) for _ in range(16)]
        new_tokens = {future.result(12) for future in futures}
    with database.session_scope() as db:
        surviving = set(db.scalars(select(AuthSession.token).where(AuthSession.user_id == capped_id)).all())
        assert db.get(AuthSession, 'expired-fixture') is None
    assert surviving == new_tokens and len(surviving) == auth._MAX_SESSIONS_PER_USER == 16
    assert capped_first not in surviving and capped_second not in surviving
    assert auth.session_of(peer_token) and auth.session_of(owner_token)
    CHECKS.append('parallel_capacity_eviction_and_expiry')

    barrier = threading.Barrier(3)

    def attempt(fn):
        barrier.wait(8)
        return fn()

    with (patch.object(settings_store, 'mail_ready', return_value=True),
          patch.object(settings_store, 'send_mail') as sender,
          ThreadPoolExecutor(max_workers=3) as pool):
        futures = [
            pool.submit(attempt, lambda: auth.save_agent_sessions(owner_token, [{'key': 'owner'}])),
            pool.submit(attempt, lambda: auth.save_agent_sessions(peer_token, [{'key': 'peer'}])),
            pool.submit(attempt, lambda: auth.send_code('signup@example.test')),
        ]
        for future in futures:
            future.result(8)
        sender.assert_called_once()
    assert auth.list_agent_sessions(owner_token) == [{'key': 'owner'}]
    assert auth.list_agent_sessions(peer_token) == [{'key': 'peer'}]
    require_error(lambda: auth.save_agent_sessions(first, []), PermissionError, '请先登录')
    with database.session_scope() as db:
        payload = db.get(AuthState, 'main').payload
        assert payload['retained'] == {'legacy': True}
        assert len(payload['codes']) == 1 and payload['codes'][0]['email'] == 'signup@example.test'
    CHECKS.append('independent_auth_state_keys_and_revoked_writer')

    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    for engine in (database.engine, database.auth_reader):
        event.listen(engine, 'before_cursor_execute', capture)
    try:
        assert auth.api_session_for(owner_id)['token'] == ''
        assert auth.api_session_for('missing') is None
    finally:
        for engine in (database.engine, database.auth_reader):
            event.remove(engine, 'before_cursor_execute', capture)
    assert len(statements) == 2 and all('where users.user_id = ' in statement for statement in statements)
    CHECKS.append('mcp_identity_only_queries_user_primary_key')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='nexus-auth-store-') as temp:
        os.environ['MINO_NEXUS_DATA_DIR'] = os.environ['MINO_NEXUS_DEV_DATA_DIR'] = temp
        from mino_nexus.platform import auth_store
        with patch.object(auth_store, '_now', return_value=NOW):
            check()
    print(json.dumps({'ok': True, 'checks': CHECKS}))
