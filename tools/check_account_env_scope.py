#!/usr/bin/env python3
"""Disposable SQLite/HTTP contract smoke; no services, target UI or shared data."""
from __future__ import annotations

import os
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def rejected(fn, code):
    try:
        fn()
    except ValueError as exc:
        assert code in str(exc), str(exc)
    else:
        raise AssertionError("expected " + code)


def check_migration(root):
    from sqlalchemy import create_engine, inspect
    from mino_nexus.core.database import Base
    from mino_nexus.core.schema_contract import initialize_current_schema
    from mino_nexus.core.schema_migrations import SCHEMA_VERSION

    path = Path(root) / "legacy.sqlite"
    engine = create_engine("sqlite:///" + str(path))
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE pool_accounts DROP COLUMN envs")
        conn.exec_driver_sql("PRAGMA user_version = 18")
        conn.exec_driver_sql("INSERT INTO pool_accounts (id, project_id, env, password, app_ids, lease) "
                             "VALUES ('legacy', 'p', 'pre', 'opaque-fixture-secret', '[\"app\"]', '{}')")
    initialize_current_schema(engine, Base.metadata)
    initialize_current_schema(engine, Base.metadata)
    with engine.connect() as conn:
        row = conn.exec_driver_sql("SELECT env, envs, password FROM pool_accounts").one()
        assert row == ('pre', '["pre"]', 'opaque-fixture-secret'), row
        assert conn.exec_driver_sql("PRAGMA user_version").scalar() == SCHEMA_VERSION
    backups = list(path.parent.glob(path.name + ".pre-schema-*.backup"))
    assert len(backups) == 1 and backups[0].stat().st_mode & 0o777 == 0o600
    old = create_engine("sqlite:///" + str(backups[0]))
    assert "envs" not in {c['name'] for c in inspect(old).get_columns("pool_accounts")}
    old.dispose()
    engine.dispose()
    print("PASS: schema 18 migration, original scope/secret retained, one 0600 backup, idempotency")


def check(root):
    import mino_nexus.models
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from mino_nexus.core import database
    from mino_nexus.models.auth import User
    from mino_nexus.models.project import App, Project
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources import pool_account_store as store, project_env as env, project_store as ps
    from mino_nexus.resources import resource_view, web_auth_snapshots as auth
    from mino_nexus.resources.accounts import lease
    from mino_nexus.resources.accounts.env_scope import account_matches_env, normalize_envs
    from mino_nexus.resources.execution_dependencies import account_fact, account_metadata
    from mino_nexus.resources.account_pool_import import _apply_duplicate_policy
    from mino_nexus.api import rProject, rExecutionResources
    from mino_nexus.api.deps import current_session

    assert database.DB_PATH.resolve().parent == Path(root).resolve()
    database.Base.metadata.create_all(database.engine)
    database._ready = True
    check_migration(root)
    doc = env.default_project_env()
    assert {'pre', 'prod'} <= {item['key'] for item in doc['environments']}
    with database.session_scope() as db:
        db.add(User(user_id='owner', username='fixture'))
        db.add(Project(id='p', name='Fixture', created_by='owner'))
        db.add(App(id='app', project_id='p', name='Fixture', created_by='owner'))
    app = FastAPI()
    app.include_router(rProject.router)
    app.include_router(rExecutionResources.router)
    app.dependency_overrides[current_session] = lambda: {'user_id': 'owner'}

    with execution_user('owner'), patch.object(ps, 'project_env', return_value=doc), TestClient(app) as client:
        response = client.post('/project/p/accounts', json={'app_ids': ['app'], 'envs': ['pre', 'prod', 'pre'],
            'username': 'fixture-user', 'password': 'fixture-password'})
        assert response.status_code == 200, response.text
        account = response.json()['data']['account']
        aid = account['account_id']
        assert account['envs'] == ['pre', 'prod'] and account['env'] == 'pre'
        assert 'password' not in account and account['has_password']
        for key, expected in [('pre', 1), ('prod', 1), ('dev', 0)]:
            response = client.get('/project/p/accounts', params={'app_id': 'app', 'env': key})
            assert response.status_code == 200, response.text
            assert len(response.json()['data']['accounts']) == expected
        for value in ([], None, ['missing'], ['prod', 123], ['pre prod']):
            response = client.patch('/project/p/accounts/' + aid, json={'envs': value})
            assert response.status_code in {400, 422}, response.text
        assert client.patch('/project/p/accounts/' + aid, json={'note': 'changed'}).status_code == 200
        assert store.get_account('p', aid)['envs'] == ['pre', 'prod']
        assert store.read_account_credentials('p', aid, app_id='app')['password'] == 'fixture-password'
        ranked = env.pick_test_accounts(store.list_accounts('p'), app_id='app', env='prod', env_doc=doc)
        assert ranked[0]['id'] == aid and ranked[0]['env'] == 'prod'
        assert resource_view.select_accounts('p', app_id='app', env='prod')['accounts'][0]['account_id'] == aid
        assert resource_view._public_account(store.get_account('p', aid), doc)['envs'] == ['pre', 'prod']
        assert client.put('/project/p/execution-resources/domains/new', json={
            'name': 'fixture', 'env': 'prod', 'app_id': 'app', 'account_ids': [aid]}).status_code == 200
        bulk_row = {**store.get_account('p', aid), 'note': 'bulk'}
        bulk_row.pop('envs')
        bulk_row.pop('env')
        env.save_test_accounts(doc, [bulk_row], project_id='p')
        assert store.get_account('p', aid)['envs'] == ['pre', 'prod']
        for mode in ('merge', 'overwrite_credentials'):
            merged, error = _apply_duplicate_policy({'env': 'prod'}, store.get_account('p', aid), on_duplicate=mode)
            assert not error and merged['envs'] == ['pre', 'prod']
        spec = {'field': 'password', 'account_id': aid}
        metadata = account_metadata('p', spec)
        assert account_fact(metadata, spec, profile='prod', run_id='run', sn='web')['status'] == 'ready'
        assert account_fact(metadata, spec, profile='dev', run_id='run', sn='web')['reason_code'] == 'account_environment_mismatch'
        print('PASS: HTTP create/edit/filter, invalid scope rejection, credentials retained, bulk/import and advisory/domain matching')

        holder = {'run_id': 'run', 'case_id': 'C1', 'sn': 'web', 'slot': 'default', 'app_id': 'app',
                  'platform': 'web', 'env': 'prod', 'env_surface': 'web.app',
                  'target_package': 'https://example.invalid/', 'expires_at': '2099-01-01T00:00:00Z'}
        requirements = {'env': 'prod', 'all': [{'facet': 'env', 'op': 'eq', 'value': 'prod'}]}
        assert store.try_claim_account_lease('p', aid, holder, app_id='app', requirements=requirements)
        assert not store.try_claim_account_lease('p', aid, {**holder, 'env': 'pre'}, app_id='app')
        assert not store.try_claim_account_lease('p', aid, {**holder, 'run_id': 'other', 'env': 'pre'}, app_id='app')
        assert client.patch('/project/p/accounts/' + aid, json={'envs': ['pre']}).status_code == 400
        ctx = SimpleNamespace(project_id='p', app_id='app', env_profile='prod', env_surface='web.app',
            target_package='https://example.invalid/', platform='web', sn='web', case_id='C1', run_id='run',
            session_id='', account_slot='default', leased_accounts=[], leased_account_leases=[],
            leased_account_by_slot={}, picked_account={}, resource_lease={})
        assert lease.apply_lease_to_ctx(ctx, store.get_account('p', aid), project_id='p')
        assert ctx.picked_account['env'] == 'prod' and ctx.picked_account['envs'] == ['pre', 'prod']
        restored, error = lease._restore_leases_for_run(deepcopy(ctx), 'run')
        assert not error and restored[0]['env'] == 'prod', error
        holder = store.get_account('p', aid)['lease']
        wrong = deepcopy(ctx)
        wrong.env_profile = 'pre'
        assert not lease.current_lease_is_active(wrong)
        assert not lease._restore_leases_for_run(wrong, 'run')[0]
        assert store.read_leased_account_credentials('p', aid, run_id='run', case_id='C1', sn='web', app_id='app', env='pre') is None
        print('PASS: prod atomic claim, env facet matching, active metadata, cold restore, cross-env exclusion, occupied-scope guard')

        payload = {'storage_state': {'cookies': [], 'origins': []}, 'session_storage': {},
                   'identity_field': 'username', 'identity_value': 'fixture-user'}
        prod_scope = auth.scope(ctx, {'id': aid})
        auth.save(prod_scope, payload, 3600, expected_lease=holder)
        assert auth.get(prod_scope, expected_lease=holder)['state'] == 'available'
        pre_scope = auth.scope(wrong, {'id': aid})
        rejected(lambda: auth.get(pre_scope, expected_lease=holder), 'web_auth_account_scope_mismatch')
        assert store.set_account_lease('p', aid, {}, expected_lease=holder)
        pre_holder = {**holder, 'env': 'pre'}
        assert store.try_claim_account_lease('p', aid, pre_holder, app_id='app')
        assert auth.get(pre_scope, expected_lease=pre_holder)['state'] == 'missing'
        rejected(lambda: auth.get(prod_scope, expected_lease=pre_holder), 'web_auth_account_scope_mismatch')
        assert account_matches_env({'env': 'pre'}, 'pre')
        assert not account_matches_env({'env': 'pre'}, 'prod')
        assert not account_matches_env({'env': 'pre', 'envs': []}, 'pre')
        rejected(lambda: normalize_envs([]), 'account_envs_required_or_invalid')
        print('PASS: independent pre/prod Web snapshots, wrong-env lease denial, legacy single env and no wildcard')
    print('Offline contract checks only; no business account modified, no deployment or target UI run.')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='nexus-account-env-scope-') as root:
        os.environ['MINO_NEXUS_MODE'] = 'development'
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        check(root)
