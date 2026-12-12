#!/usr/bin/env python3
"""Exercise production runner, HTTP forwarding and both dispatches in an isolated DB."""
from contextlib import ExitStack
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    checks = []
    with tempfile.TemporaryDirectory(prefix='mino-dispatch-hardening-') as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        from hardening_fixture import task, SOURCE, AT
        from mino_nexus.core import protocol as P
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.models.agent_workflow import AgentWorkflow
        from mino_nexus.contract.agent_workflow import transition
        from mino_nexus.casework import run_store, quality_baselines
        from mino_nexus.loop import case_runner as runner, script_dispatch as sync, scout_record_tasks as durable
        from mino_nexus.api import rCaseRunner as http
        from mino_nexus.resources import project_store as ps, repo_apps, device_targets, app_automation as aas
        from mino_nexus.casework import case_sources, script_workspace
        from mino_nexus.loop import script_targets
        from mino_nexus.resources import node_registry

        app = {'id': 'fixture-app', 'project_id': 'fixture-project', 'name': 'Synthetic app'}
        for physical_sn in (
            'win:92865fda27dc21de:console',
            'mac:92865fda27dc21de:console',
            'desktop:92865fda27dc21de:console',
            'vdev:slot-1',
            '192.168.1.5:5555',
            'web92865fda27dc21de',
        ):
            assert device_targets.parse_web_target_sn(physical_sn) is None, physical_sn
        parsed_web = device_targets.parse_web_target_sn('web92865fda27dc21de:APP001:web.app_APP001')
        assert parsed_web is not None and parsed_web['physical_sn'] == 'web92865fda27dc21de'
        assert parsed_web['app_id'] == 'APP001' and parsed_web['env_surface'] == 'web.app_APP001'
        for malformed in ('web92865fda27dc21de:APP001', 'web92865fda27dc21de::web.app_APP001', 'web:APP001:web.app_APP001'):
            try:
                device_targets.parse_web_target_sn(malformed)
            except ValueError as exc:
                assert str(exc) == 'device_target_invalid'
            else:
                raise AssertionError(f'malformed web target was accepted: {malformed}')
        norm_sns, norm_surface = device_targets.normalize_target_sns(
            {'id': 'APP013', 'project_id': 'PRJ001'},
            ['win:92865fda27dc21de:console'],
            surface='win.app_APP013',
            profile='test',
        )
        assert norm_sns == ['win:92865fda27dc21de:console'] and norm_surface == 'win.app_APP013'
        checks.append('colon-delimited native/virtual/adb physical SNs pass target normalization while malformed web SNs fail')

        with patch.object(ps, 'require_app', return_value=app), patch.object(http, 'require_project_write'), \
             patch.object(repo_apps, 'has_app', return_value=True), patch.object(http, '_plugin_user', return_value='fixture-owner'), \
             patch.object(runner, 'run_cases', return_value={'task_id': 'accepted'}) as forward:
            body = http.RunRequest(app_id=app['id'], sn='offline-phone', expected_build='1.0', revision='main',
                                   quality_baseline_id='baseline', quality_context_id='context')
            http.run_cases(body, {'user_id': 'fixture-owner'})
            assert forward.call_args.kwargs['expected_build'] == '1.0'
            assert forward.call_args.kwargs['quality_baseline_id'] == 'baseline'
            assert forward.call_args.kwargs['quality_context_id'] == 'context'
            assert forward.call_args.kwargs['revision'] == 'main'
            from fastapi import HTTPException
            for reason, status in [('quality_script_revision_mismatch',409), ('quality_baseline_required',400)]:
                forward.side_effect = ValueError(reason)
                try:
                    http.run_cases(body, {'user_id':'fixture-owner'})
                except HTTPException as exc:
                    assert exc.status_code == status and exc.detail['reason_code'] == reason
                else:
                    raise AssertionError('quality rejection was not forwarded')
        checks.append('production HTTP forwards build and quality IDs without comparing branch to baseline SHA')

        canonical = {'read_id': 'fixture-read', 'project_id': app['project_id'], 'content_hash': 'b'*64,
                     'expected_units': ['C1'], 'case_sources': {'C1': {'text': SOURCE, 'text_hash': P.execution_digest(SOURCE)}}}
        reuse_plan = {'ok': True, 'env': 'test', 'requirement': 'REQ', 'scope': 'full',
                      'selected': ['C1'], 'case_count': 1, 'cases': {'C1': 'tests/REQ/C1.py'},
                      'source': {'content_sha256': 'b'*64, 'read_id': 'fixture-read',
                                 'expected_units': ['C1'], 'content_sha256_source': 'receipt',
                                 'requirement_id': 'REQ', 'sheet_id': '', 'range': 'A1:D2', 'range_rows': 1},
                      'identity': [], 'fixtures': [], 'questions': [], 'blockers': [], 'next_action': 'run'}
        state = transition(None, 'init', 'fixture-workflow', {'target_matrix': [{'case_ids': ['C1'], 'app_id':'fixture-app', 'platform':'android', 'environment':'test', 'surface':'', 'build':''}], 'scope': 'Synthetic scope', 'project_id': app['project_id'],
            'source_read_id': 'fixture-read', 'source': {'kind': 'file', 'reference': 'offline', 'content_hash': 'b'*64, 'requirement_id': 'REQ'},
            'expected_units': ['C1'], 'case_sources': canonical['case_sources'], 'reuse_plan': [reuse_plan]}, AT)[0]
        state['obligation_index'] = {'C1': []}
        state['verification_plans'] = {'C1': {'review_ref':'offline', 'items':[{'id':'E1','source_ref':'E1','text':'READY is displayed','object':{'app_key':'sample','control':'','field':'text_present','text':'READY'},'triggers':[],'knowledge_refs':[]}]}}
        state['target_matrix'][0]['build'] = '1.0'
        with session_scope() as db:
            db.add(AgentWorkflow(owner_user_id='fixture-owner', workflow_id='fixture-workflow', state=state, revision=0, updated_at=AT))
        from mino_nexus.resources.project_env import default_project_env
        env = default_project_env()
        target = {'platform': 'android', 'target_platform': 'android', 'target_package': 'com.example.fixture', 'target_surface': ''}
        registry = Mock()
        async def send(kind, request, **kwargs):
            assert request.capability_id == 'script.resolve'
            assert request.params['revision'] == 'main'
            return P.Result(run_id='fixture', status=P.EventStatus.PASS, data={'script_revision': 'a'*40})
        node = SimpleNamespace(node_id='fixture-node', send=send)
        registry.resolve.return_value = (node, '')
        original_case = {'case_id': 'C1', 'project_id': app['project_id'], 'requirement_id': 'REQ',
                         'script_path': 'tests/REQ/C1.py', 'name': 'C1', 'platform': 'android', 'wall_budget_sec': 600}
        expanded = [deepcopy(original_case)]
        captured = []
        def put(doc):
            captured.append(deepcopy(doc))
            return doc
        def baseline(project_id, baseline_id, context_id, **kwargs):
            assert kwargs['script_commit'] == 'a'*40 and kwargs['platform'] == 'android'
            assert kwargs['environment'] == 'test'
            return {'expected_target': {'build': '1.0'}, 'case_revisions': []}
        with ExitStack() as stack, execution_user('fixture-owner'):
            def mock(target_name, **kwargs):
                return stack.enter_context(patch(target_name, **kwargs))
            mock('mino_nexus.casework.case_sources.resolve_successful_read', return_value=canonical)
            mock('mino_nexus.resources.device_targets.normalize_target_sns', return_value=(['offline-phone'], ''))
            mock('mino_nexus.resources.access_scope.require_owned_device')
            mock('mino_nexus.resources.device_targets.select', return_value=(['offline-phone'], {'offline-phone': target}))
            mock('mino_nexus.resources.device_targets.bind_targets', side_effect=lambda app, targets, **kw: targets)
            mock('mino_nexus.resources.app_automation.get_automation_config', return_value={'env_profile': 'test'})
            mock('mino_nexus.resources.app_automation.get_playbook', return_value={})
            mock('mino_nexus.resources.project_store.project_env', return_value=env)
            mock('mino_nexus.casework.script_workspace.get_repo', return_value={'url': 'https://example.invalid/repo', 'branch': 'main'})
            mock('mino_nexus.resources.node_registry.get_registry', return_value=registry)
            mock('mino_nexus.loop.script_targets.expand_script_targets', side_effect=lambda *a, **kw: deepcopy(expanded))
            mock('mino_nexus.platform.llm.client.resolve_regression_provider', return_value=({}, {}))
            mock('mino_nexus.casework.quality_baselines.execution_binding', side_effect=baseline)
            mock('mino_nexus.casework.quality_baselines.validate_run_cases')
            persisted = mock('mino_nexus.casework.run_store.put', side_effect=put)
            wake = mock('mino_nexus.loop.run_reconciler.wake')
            mock('mino_nexus.loop.case_runner.emit_testing_task')
            mock('mino_nexus.casework.run_store.to_task_json', side_effect=lambda doc, **kw: doc)
            kwargs = dict(sn='offline-phone', platform='android', env_profile='test', revision='main', expected_build='1.0',
                          script_targets=[{'requirement_id': 'REQ', 'case_ids': ['C1']}], workflow_id='fixture-workflow',
                          quality_baseline_id='baseline', quality_context_id='context')
            doc = runner.run_cases(app, **kwargs)
            assert doc['revision'] == 'a'*40
            assert doc['cases'][0]['execution_contract']['target']['build'] == '1.0'
            wake.assert_called_once_with()
            checks.append('production runner resolves branch through Scout before quality binding and freezes build')
            expanded.append({**original_case, 'case_id': 'B', 'script_path': 'tests/REQ/B.py'})
            before = persisted.call_count
            try:
                runner.run_cases(app, **kwargs)
            except ValueError as exc:
                assert 'B' in str(exc) and ('selection' in str(exc) or 'expected_units' in str(exc))
            else:
                raise AssertionError('expanded out-of-scope B was admitted')
            assert persisted.call_count == before
            wake.assert_called_once_with()
            checks.append('production runner rejects expanded out-of-scope cases before persistence or worker start')

        doc = captured[0]
        case = {**doc['cases'][0], 'report_run_id': 'dispatch-session'}
        ctx = SimpleNamespace(env_profile='test', env_surface='', project_id=app['project_id'])
        sent = []
        async def script_send(kind, request, **kwargs):
            sent.append(request)
            return P.Result(run_id='fixture', status=P.EventStatus.PASS, summary='Synthetic dispatch result')
        node = SimpleNamespace(node_id='fixture-node', send=script_send, record_api_version=0,
                               owner_user_id='fixture-owner', runtime_capabilities=[{'id':'case.execution', 'contract_version':1}])
        registry.resolve.return_value = (node, '')
        with ExitStack() as stack, execution_user('fixture-owner'):
            for name, options in {
                'mino_nexus.casework.run_store.get': {'return_value': doc},
                'mino_nexus.runtime.run_context.build_run_context': {'return_value': ctx},
                'mino_nexus.runtime.run_context.bind_case_project': {},
                'mino_nexus.resources.accounts.lease.restore_leases_for_run': {},
                'mino_nexus.resources.node_registry.get_registry': {'return_value': registry},
                'mino_nexus.resources.project_store.project_env': {'return_value': env},
                'mino_nexus.resources.scout_transport_owner.target_owner': {'return_value': 'fixture-owner'},
                'mino_nexus.records.eventlog.writer.open_session': {'return_value': Mock()},
                'mino_nexus.loop.script_dispatch._device_hint': {'return_value': {'env':'test','app_id':app['id']}},
                'mino_nexus.loop.scout_record_tasks.project': {'return_value': True},
                'mino_nexus.loop.scout_record_tasks.wait_attempt': {'return_value': {'status':'queued'}},
                'mino_nexus.loop.script_callback.register': {},
                'mino_nexus.loop.script_callback.unregister': {},
                'mino_nexus.loop.script_dispatch.register': {},
                'mino_nexus.loop.script_dispatch.unregister': {},
                'mino_nexus.casework.run_write_safety.protected': {'return_value': False},
            }.items():
                stack.enter_context(patch(name, **options))
            arguments = dict(run_id=doc['run_id'], case=case, sn='offline-phone', app_id=app['id'],
                             package=doc['package'], platform='android', project_id=app['project_id'],
                             repo={'url': 'https://example.invalid/repo', 'branch': 'main'})
            sync.dispatch_script_case(**arguments)
            assert len(sent) == 1
            payload = P.load_script_run(sent[0].params)
            assert payload.expected_build == '1.0' and payload.execution_contract == case['execution_contract']
            assert sent[0].device_hint['package'] == doc['package']
            checks.append('production synchronous dispatch serializes build, contract and target hint')
            node.record_api_version = 1
            sync.dispatch_script_case(**arguments)
            from mino_nexus.resources import scout_record_store as records
            row = records.get('dispatch-session')
            assert row['payload']['expected_build'] == '1.0'
            assert row['payload']['execution_contract'] == case['execution_contract']
            assert row['context']['device_hint']['package'] == doc['package']
            checks.append('production durable dispatch persists build, contract and target hint in isolated SQLite')
            from mino_nexus.casework import run_store
            phase_doc = {**doc, 'execution_policy': {'phase_budgets': {'generate': 240}}}
            with patch.object(run_store, 'get', return_value=phase_doc):
                outcome = sync.dispatch_script_case(**arguments)
            assert outcome['reason_code'] == 'flow_phase_budgets_runtime_required'
            assert outcome['execution_started'] == 'no' and len(sent) == 1
            checks.append('record API v1 Scout without phase capability is rejected before business dispatch')
            node.runtime_capabilities = []
            outcome = sync.dispatch_script_case(**arguments)
            assert outcome['reason_code'] == 'case_execution_runtime_required'
            assert len(sent) == 1
            checks.append('old Scout without execution capability is rejected before dispatch')
    print(json.dumps({'scope':'production functions with mocked external boundaries, temporary database; no target UI',
                      'checks':[{'scenario':c,'status':'passed'} for c in checks]}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
