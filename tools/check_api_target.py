"""Isolated Nexus API admission and actual spawned-Scout record projection."""
from __future__ import annotations
from copy import deepcopy
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-nexus-api-') as temporary:
        root = Path(temporary).resolve()
        os.environ['MINO_NEXUS_DATA_DIR'] = str(root / 'nexus')
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = str(root / 'nexus')
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.core import protocol as P
        from mino_nexus.core.api_contract import FEATURES, runtime_error
        from mino_nexus.core.platform_contract import environment_channel, device_identity
        from mino_nexus.resources.node_registry import get_registry
        from mino_nexus.resources.application_channels import application_channels
        from mino_nexus.resources.device_targets import select, bind_targets
        from mino_nexus.resources.device_admission import resource_group
        from mino_nexus.resources.ui_devices import ui_devices
        from mino_nexus.resources import project_env, project_store, scout_record_store as records
        from mino_nexus.models.project import Project, App
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.casework import run_store
        from mino_nexus.loop.scout_record_tasks import project
        from mino_nexus.contract.execution_evidence import passed
        ensure_db()
        assert DB_PATH.resolve().is_relative_to(root)
        output = root / 'scout.json'
        scout = Path(__file__).resolve().parents[2] / 'MinoScout'
        subprocess.run([sys.executable, str(scout / 'scripts/check_api_target.py'), '--output', str(output)], cwd=scout, check=True, timeout=180)
        actual = json.loads(output.read_text())
        assert len(actual) == 2
        owner = actual[0]['summary']['owner_user_id']
        sn = 'apiapifixture'
        register = P.Register(node_id='apifixture', token='fixture', platform='', scout_version='fixture',
            host={'os': 'mac'}, platform_contract_version=1, record_api_version=1,
            runtime_capabilities=[{'id': 'api.testing', 'platform': 'api', 'executor': 'api', 'contract_version': 1, 'features': FEATURES}],
            executors=[P.ExecutorManifest(id='api', available=True, provides=[])],
            devices=[P.DeviceManifest(sn=sn, platform='api', model='API runner', channels={'api': 'connected'})])
        registry = get_registry()
        with execution_user(owner):
            registry.register(register, send=lambda *_args, **_kwargs: None, owner_user_id=owner)
            node = registry.get_node('apifixture')
            assert not runtime_error(node, sn)
            app = {'id': 'api-app', 'name': 'API fixture', 'project_id': 'api-project', 'platforms': 'api'}
            env = application_channels(project_env.default_project_env(), [app])
            channel = next(c for c in env['channels'] if c.get('app_id') == app['id'])
            assert channel['kind'] == channel['platform'] == 'api'
            base_url = actual[0]['metadata']['execution_contract']['target']['package']
            env['profiles']['test'][channel['id']]['base_url'] = base_url
            with session_scope() as db:
                db.add(Project(id='api-project', name='API fixture', env=env, created_by=owner))
                db.add(App(id='api-app', project_id='api-project', name='API fixture', platforms='api', created_by=owner))
            rows = ui_devices(include_history=False)
            assert len(rows) == 1 and rows[0]['platform'] == 'api' and rows[0]['ready'], rows
            sns, targets = select(app, [], profile='test')
            assert sns == [sn]
            bound = bind_targets(app, targets, profile='test', env_doc=env)
            assert bound[sn]['target_package'] == base_url
            assert resource_group(bound[sn]) == 'api:apifixture'
            assert environment_channel({'kind': 'api', 'platform': 'api'}) == {'kind': 'api', 'platform': 'api'}
            original = deepcopy(node.runtime_capabilities)
            node.runtime_capabilities = []
            assert runtime_error(node, sn) == 'api_testing_contract_required'
            node.runtime_capabilities = original
            node.devices[sn].channels = {'playwright': 'connected'}
            assert runtime_error(node, sn) == 'api_runtime_unavailable'
            node.devices[sn].channels = {'api': 'connected'}
            for invalid in [dict(platform='web', sn=sn), dict(platform='api', sn='apiother')]:
                try: device_identity(invalid, node_id='apifixture', host={'os': 'mac'})
                except ValueError: pass
                else: raise AssertionError('forged API identity admitted')
            cases = []
            for index, evidence in enumerate(actual):
                meta, summary = evidence['metadata'], evidence['summary']
                case = run_store.seed_case('api-run', {'case_id': 'C1', 'platform': 'api', 'script_path': summary['script_path'],
                    'steps': ['Submit input'], 'expected': ['Response number matches input'], 'inputs': meta['inputs'],
                    'matrix_variant_id': meta['matrix_variant_id']}, index, sn=sn)
                case.update(execution_unit_id=meta['execution_unit_id'], report_run_id=summary['session_id'],
                    execution_contract=meta['execution_contract'])
                cases.append(case)
            doc = {'run_id': 'api-run', 'owner_user_id': owner, 'app_id': 'api-app', 'project_id': 'api-project',
                'status': 'running', 'started_at': '2026-11-29T00:00:00+00:00', 'env_profile': 'test', 'platform': 'api',
                'revision': actual[0]['summary']['revision'], 'sn': sn, 'sns': [sn], 'cases': cases}
            with session_scope() as db: db.add(run_store._run_row(doc))
            for index, evidence in enumerate(actual):
                meta, summary = evidence['metadata'], evidence['summary']
                payload = {key: meta[key] for key in asdict(P.ScriptRun(run_id='', session_id='', case_id='', sn='', platform='', repo_url='')) if key in meta}
                records.register(node_id='apifixture', payload=payload, context={'app_id': 'api-app', 'project_id': 'api-project'})
                received = records.receive('apifixture', summary)
                assert project(received)
                updated = run_store.get('api-run')
                assert updated['cases'][index]['status'] == 'pass', updated['cases']
                if index == 0: assert updated['cases'][1]['status'] == 'pending', updated['cases']
                assert passed(updated['cases'][index], updated), updated['cases'][index]
                assert not records.receive('apifixture', summary)['summary'].get('events'), 'full evidence persisted in Nexus'
            assert [r['status'] for r in run_store.get('api-run')['cases']] == ['pass', 'pass']
        with execution_user('another-owner'):
            assert ui_devices(include_history=False) == []
            assert run_store.get('api-run') is None
            assert records.get(actual[0]['summary']['session_id']) is None
        print(json.dumps({'ok': True, 'checks': ['actual_scout_subprocess', 'api_manifest_registration', 'api_readiness',
            'owner_scoped_selection', 'application_api_channel', 'frozen_url_binding', 'independent_api_resource',
            'missing_capability_rejection', 'browser_only_rejection', 'forged_identity_rejection',
            'actual_durable_record_sync', 'independent_matrix_projection', 'formal_evidence_contract', 'nexus_index_only', 'owner_isolation']}))


if __name__ == '__main__':
    main()
