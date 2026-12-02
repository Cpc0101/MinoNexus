"""Formal Nexus dispatch to a real Scout API or Chromium worker; Feishu is simulated."""
from __future__ import annotations
from dataclasses import asdict
from copy import deepcopy
from unittest.mock import patch
import asyncio
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import uuid
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class ScoutPeer:
    def __init__(self, web=False):
        scout = Path(__file__).resolve().parents[2] / 'MinoScout'
        self.errors = tempfile.TemporaryFile(mode='w+')
        self.child = subprocess.Popen([sys.executable, str(scout / 'scripts/check_api_target.py'), '--serve',
            *(['--web'] if web else [])], cwd=scout,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.errors, text=True, bufsize=1)
        self.out_lock, self.state_lock = threading.Lock(), threading.Lock()
        self.pending, self.calls, self.callbacks = {}, [], []
        self.ready_queue = queue.Queue()
        self.allow_submit = threading.Event()
        self.allow_second_submit = threading.Event()
        self.second_submit_waiting = threading.Event()
        def read():
            for line in self.child.stdout:
                message = json.loads(line)
                if message['type'] == 'ready': self.ready_queue.put(message)
                elif message['type'] == 'callback': threading.Thread(target=self.callback, args=(message,), daemon=True).start()
                else:
                    with self.state_lock: result_queue = self.pending.get(message['id'])
                    if result_queue is not None: result_queue.put(message)
            self.ready_queue.put(None)
        threading.Thread(target=read, daemon=True).start()
        self.ready = self.ready_queue.get(timeout=30)
        if self.ready is None:
            self.errors.seek(0); raise AssertionError(self.errors.read())

    def write(self, message):
        with self.out_lock: self.child.stdin.write(json.dumps(message) + '\n'); self.child.stdin.flush()

    def callback(self, message):
        from mino_nexus.core import protocol as P
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.loop.script_callback import handle
        self.callbacks.append(message['request']['capability_id'])
        with execution_user(self.ready['owner']): result = handle('apifixture', P.Execute(**message['request']))
        self.write({'type': 'callback_reply', 'id': message['id'], 'result': asdict(result)})

    def query(self, message, timeout=30):
        ident = uuid.uuid4().hex; result_queue = queue.Queue()
        with self.state_lock: self.pending[ident] = result_queue
        try:
            self.write({**message, 'id': ident})
            return result_queue.get(timeout=timeout)
        finally:
            with self.state_lock: self.pending.pop(ident, None)

    async def send(self, kind, request, timeout):
        from mino_nexus.core import protocol as P
        with self.state_lock:
            self.calls.append((request.capability_id, dict(request.params)))
            submit_number = sum(cap == 'script.submit' for cap, _ in self.calls) if request.capability_id == 'script.submit' else 0
        if submit_number:
            assert await asyncio.to_thread(self.allow_submit.wait, 12), 'fixture worker was not released'
            if submit_number == 2:
                self.second_submit_waiting.set()
                assert await asyncio.to_thread(self.allow_second_submit.wait, 25), 'second variant was not released'
        response = self.query({'type': 'execute', 'request': asdict(request)}, timeout + 3)['result']
        response['status'] = P.EventStatus(response['status'])
        return P.Result(**response)

    def close(self):
        self.write({'type': 'stop'})
        try: assert self.child.wait(timeout=15) == 0
        finally:
            if self.child.poll() is None: self.child.kill(); self.child.wait()
            self.child.stdin.close(); self.child.stdout.close()
            self.errors.seek(0); errors = self.errors.read(); self.errors.close()
            if 'Traceback' in errors: raise AssertionError(errors)


def main():
    with tempfile.TemporaryDirectory(prefix='mino-api-dispatch-') as temporary:
        root = Path(temporary).resolve()
        os.environ['MINO_NEXUS_DATA_DIR'] = os.environ['MINO_NEXUS_DEV_DATA_DIR'] = str(root)
        import mino_nexus.startup
        from mino_nexus.core.database import ensure_db, session_scope, DB_PATH
        from mino_nexus.core import protocol as P
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.resources.node_registry import get_registry
        from mino_nexus.resources import project_env
        from mino_nexus.resources.application_channels import application_channels
        from mino_nexus.models.project import Project, App
        from mino_nexus.models.project_script_repo import ProjectScriptRepo
        from mino_nexus.models.project_requirement import ProjectRequirement
        from mino_nexus.models.case_source import CaseSource, CaseSourceRead, CaseSourceRow
        from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
        from mino_nexus.models.agent_workflow import AgentWorkflow
        from mino_nexus.models.knowledge_revision import KnowledgeRevision
        from mino_nexus.models.quality_context import QualityContext
        from mino_nexus.casework import run_store
        from mino_nexus.contract.agent_workflow import transition
        from mino_nexus.contract.quality import digest
        from mino_nexus.contract.workflow_results import source_index
        from mino_nexus.contract.execution_evidence import passed
        from mino_nexus.loop.case_runner import run_cases
        from mino_nexus.assistant.agent_workflow import operate
        from mino_nexus.assistant.workflow_sheet_writeback import apply, recover
        from sqlalchemy import text as sql
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from mino_nexus.api.rAssistant import SheetWritebackBody, current_session, router
        from mino_nexus.api.rMcp import _handle_owned
        from mino_nexus.assistant import agent_tasks
        from mino_nexus.resources.node_plugin_call import PluginCallError
        ensure_db(); assert DB_PATH.resolve().is_relative_to(root)
        web = '--web' in sys.argv
        platform = 'web' if web else 'api'
        executor_id = 'playwright' if web else 'api'
        peer = ScoutPeer(web=web)
        task_id = ''
        try:
            actual = peer.ready; owner = actual['owner']; now = '2026-11-29T00:00:00+00:00'
            sn = actual['devices'][0]['sn']
            http_app = FastAPI()
            http_app.include_router(router)
            http_app.dependency_overrides[current_session] = lambda: {'user_id': owner}
            client = TestClient(http_app)
            workflow_url = '/assistant/workflows/fixture-workflow'
            def call_mcp(name, args, *, request_id):
                with patch('mino_nexus.assistant.assistant_tools._APP', http_app):
                    envelope = _handle_owned(owner, {'jsonrpc': '2.0', 'id': request_id, 'method': 'tools/call',
                        'params': {'name': name, 'arguments': args}}, 'fixture')
                result = envelope['result']
                assert not result['isError'], result
                return json.loads(result['content'][0]['text'])['data']

            with execution_user(owner), patch('mino_nexus.assistant.assistant_reports.configuration',
                    return_value={'effective_url': 'https://fixture.invalid', 'source': 'fixture'}):
                app = {'id': 'api-app', 'name': 'API fixture', 'platforms': platform, 'project_id': 'api-project'}
                env = application_channels(project_env.default_project_env(), [app])
                channel = next(row for row in env['channels'] if row.get('app_id') == 'api-app')
                env['profiles']['test'][channel['id']]['base_url'] = actual['url']
                source = actual['source']; source_hash = 'b' * 64
                top_source = {**source, 'case_id': 'C0'}
                sources = {item['case_id']: {'text': item, 'text_hash': P.execution_digest(item)}
                           for item in (source, top_source)}
                locked = ['C0', 'C1']
                configuration = {'node_id': 'fake-feishu', 'spreadsheet_token': 'workbook', 'sheet_id': 'tab',
                                 'range': 'A1:D3', 'header_rows': 1,
                                 'columns': {'external_case_no': 0, 'precondition': 1, 'steps_raw': 2, 'expected_raw': 3},
                                 'result_column': 'I', 'result_header': '自测结果'}
                source_identity = {'kind': 'sheets', 'source_id': 'fixture-source', 'reference': 'workbook#tab!A1:D3',
                                   'requirement_id': 'API', 'revision': '1', 'content_hash': source_hash,
                                   **{k: configuration[k] for k in ('spreadsheet_token', 'sheet_id', 'range')}}
                reuse_plan = {'ok': True, 'env': 'test', 'requirement': 'API', 'scope': 'full',
                              'selected': locked, 'case_count': 2, 'cases': {c: f'tests/API/{c}.py' for c in locked},
                              'script_revision': actual['revision'],
                              'source': {'content_sha256': source_hash, 'read_id': 'fixture-read',
                                         'expected_units': locked, 'content_sha256_source': 'receipt',
                                         'requirement_id': 'API', 'sheet_id': 'tab', 'range': 'A1:D3', 'range_rows': 3},
                              'identity': [], 'fixtures': [], 'questions': [], 'blockers': [], 'next_action': 'run'}
                state = transition(None, 'init', 'fixture-workflow', {'scope': 'isolated API HTTP', 'project_id': 'api-project',
                    'source_read_id': 'fixture-read', 'source': source_identity, 'requirement_id': 'API',
                    'expected_units': locked, 'target_matrix': [{'case_ids': locked, 'app_id': 'api-app', 'platform': platform,
                        'environment': 'test', 'surface': channel['id'], 'build': ''}], 'reuse_plan': [reuse_plan]}, now)[0]
                state['reuse_plan']['envs']['test']['scope'] = 'environment'
                from mino_nexus.contract.testing_plan import normalize
                from mino_nexus.models.case import ProjectCase
                from mino_nexus.models.case_revision import capture_case_revision
                from mino_nexus.models.quality_baseline import QualityBaseline
                from mino_nexus.models.baseline_case import BaselineCase
                matrix = {'C1': [{'id': 'first', 'inputs': {'number': 3}}, {'id': 'second', 'inputs': {'number': 9}}]}
                target = {k: v for k, v in state['target_matrix'][0].items() if k != 'case_ids'}
                state['testing_plan'] = normalize({'version': 1, 'review_ref': 'fixture-review', 'ordering': 'priority',
                    'scopes': [{'target': target, 'cases': [{'case_id': c, 'status': 'applicable', 'reason': '', 'reference': ''} for c in locked]}],
                    'parts': [{'part_id': 'http-suite', 'title': 'HTTP fixture', 'kind': 'data_sweep', 'priority': 10,
                        'depends_on': [], 'target': target, 'script_commit': actual['revision'], 'dataset_ref': 'fixture',
                        'rows': [{**row, 'case_id': 'C1'} for row in matrix['C1']], 'case_wall_budget_sec': 0,
                        'quality_baseline_id': 'fixture-quality'},
                        {'part_id': 'top-later', 'title': 'Top case after tail', 'kind': 'data_sweep', 'priority': 1,
                         'depends_on': ['http-suite'], 'target': target, 'script_commit': actual['revision'],
                         'dataset_ref': 'fixture', 'rows': [{'id': 'later', 'case_id': 'C0', 'inputs': {}}],
                         'case_wall_budget_sec': 0}]}, state)
                state['obligation_index'] = source_index(sources)
                state['verification_plans'] = {'C1': actual['verification_plan']}
                with session_scope() as db:
                    from mino_nexus.models.auth import User
                    db.add(User(user_id=owner, username=owner))
                    db.add(Project(id='api-project', name='API fixture', env=env, created_by=owner))
                    db.add(App(id='api-app', project_id='api-project', name='API fixture', platforms=platform, created_by=owner))
                    # Local Git repository belongs to the temporary Scout fixture, not a Nexus checkout.
                    db.add(ProjectScriptRepo(project_id='api-project', url=actual['repo'], branch='', updated_at=now))
                    db.add(ProjectRequirement(uid='fixture-req', project_id='api-project', requirement_id='API', title='HTTP fixture',
                        app_ids=['api-app'], created_by=owner, created_at=now, updated_at=now))
                    db.add(CaseSource(source_id='fixture-source', project_id='api-project', owner_user_id=owner, generation=1,
                        kind='sheets', configuration=configuration, requirement_id='API', content_digest=source_hash))
                    db.add(CaseSourceRead(read_id='fixture-read', source_id='fixture-source', generation=1, status='succeeded', created_at=now,
                        receipt={'source_id': 'fixture-source', 'read_id': 'fixture-read', 'generation': 1, 'complete': True, 'content_hash': source_hash, 'units': locked}))
                    for cid in locked:
                        db.add(CaseSourceRow(source_id='fixture-source', external_case_no=cid, case_id=cid, content_digest=source_hash))
                    db.add(CaseSourceSnapshot(read_id='fixture-read', project_id='api-project', source_id='fixture-source', generation=1,
                        content_hash=source_hash, configuration=configuration, created_at=now, rows=[
                            {'number': cid, 'position': {'row': pos, 'sheet_id': 'tab'}, 'fields': {
                            'precondition': source['preconditions'], 'steps_raw': source['steps'], 'expected_raw': source['expectations']}}
                            for pos, cid in enumerate(locked, start=2)]))
                    catalog_case = ProjectCase(project_id='api-project', case_id='C1', requirement_id='API', name='HTTP fixture')
                    db.add(catalog_case)
                    db.flush()
                    pinned = capture_case_revision(db, catalog_case)
                    pinned_id = pinned.id
                    db.add(QualityBaseline(id='fixture-quality', project_id='api-project', requirement_uid='fixture-req',
                        name='HTTP baseline', request_id='fixture-quality', request_hash='fixture', content_hash='c'*64,
                        manifest={'targets': [target], 'script_commit': actual['revision'], 'rules': []}, created_by=owner, created_at=now))
                    db.add(BaselineCase(baseline_id='fixture-quality', case_id='C1', revision_id=pinned.id))
                    memory_refs = [{'kind': 'decision', 'reference': 'fixture review'}]
                    for rid, until in [('fixture-approved', '2030-01-01T00:00:00+00:00'),
                                       ('fixture-stale', '2020-01-01T00:00:00+00:00')]:
                        memory = {'kind': 'fixture', 'status': 'approved', 'project_id': 'api-project',
                                  'title': rid, 'content': 'Use the fixture dataset', 'source_refs': memory_refs,
                                  'environments': ['test'], 'valid_until': until}
                        db.add(KnowledgeRevision(id=rid, knowledge_id=rid, project_id='api-project', revision=1,
                            kind='fixture', status='approved', requirement_uid='fixture-req',
                            content_hash=digest(memory), snapshot=memory,
                            created_by=owner, created_at=now))
                    db.add(QualityContext(id='fixture-context', project_id='api-project', baseline_id='fixture-quality',
                        requirement_uid='fixture-req', request_id='ctx', request_hash='ctx', content_hash='c' * 64,
                        manifest={'target': target, 'mode': 'convert_existing'}, sections={'memories': [
                            {'revision_id': cid} for cid in ('fixture-approved', 'fixture-stale')]},
                        created_by=owner, created_at=now))
                    db.add(AgentWorkflow(owner_user_id=owner, workflow_id='fixture-workflow', state=state, revision=0, updated_at=now))
                get_registry().register(P.Register(node_id='apifixture', token='fixture', platform='', scout_version='fixture', host={'os': 'mac'},
                    platform_contract_version=1, record_api_version=1, runtime_capabilities=actual['capabilities'],
                    executors=[P.ExecutorManifest(id=executor_id, available=True, provides=[])], devices=[P.DeviceManifest(
                        sn=row['sn'], platform=row['platform'], channels=row['channels'], model=row['model']) for row in actual['devices']]),
                    send=peer.send, owner_user_id=owner)
                def view(section='execution', **updates):
                    return operate(owner, 'fixture-workflow', 'get', {
                        'section': section, 'limit': 1, 'case_order': 'source_desc',
                        'environment': 'test', 'app_id': 'api-app', 'surface': channel['id'],
                        'expected_sheet_id': 'tab', 'expected_spreadsheet_token': 'workbook', **updates})

                def change_scripts(cases):
                    with session_scope() as db:
                        row = db.get(AgentWorkflow, (owner, 'fixture-workflow'))
                        altered = deepcopy(row.state)
                        altered['reuse_plan']['envs']['test']['cases'] = cases
                        row.state = altered

                first_started = time.monotonic()
                change_scripts({'C0': 'tests/API/C0.py'})
                with session_scope() as concurrent_writer:
                    concurrent_writer.execute(sql('BEGIN IMMEDIATE'))
                    blocked = view('work_package')
                blocked_ms = round((time.monotonic() - first_started) * 1000)
                assert blocked['case_id'] == 'C1' and blocked['next_action']['reason_code'] == 'script_binding_missing', blocked
                assert blocked['source_case']['position']['row'] == 3 and blocked['source_case']['text'] == source
                assert blocked['resources']['script_binding'] == 'missing'
                assert blocked['required_action']['action'] == 'inspect_existing_repo'
                assert blocked['resources']['script_existence'] == 'unknown_not_inspected'
                assert blocked['resources']['repository']['url'] == actual['repo']
                assert blocked['recovery']['branches']['exists']['workflow_id'] == 'fixture-workflow'
                assert blocked['recovery']['branches']['missing']['mode_change']['tool'] == 'agent_task_reconfigure'
                assert blocked['resources']['partial_reuse_available']
                assert blocked['resources']['declared_datasets'][0]['dataset_ref'] == 'fixture'
                packet_response = client.get(workflow_url, params={'section': 'work_package', 'quality_context_id': 'fixture-context',
                    'case_order': 'source_desc', 'environment': 'test', 'app_id': 'api-app', 'surface': channel['id']})
                assert packet_response.status_code == 200, packet_response.text
                packet = packet_response.json()['data']
                assert packet['resources']['account_pool']['classification'] == 'availability_only_role_and_login_not_verified'
                assert packet['required_action'] == blocked['required_action']
                assert packet['recovery']['locked_scope'] == blocked['recovery']['locked_scope']
                assert 'rerun_case_ids' not in packet['recovery']['resume']['arguments']
                assert 'rerun_request_id' not in packet['recovery']['resume']['arguments']
                assert {x['revision_id']: x['classification'] for x in packet['facts']} == {
                    'fixture-approved': 'approved_scoped_memory', 'fixture-stale': 'stale_or_out_of_scope'}, packet
                assert packet['resources']['reusable_memory_refs'] == ['fixture-approved'], packet
                with session_scope() as read_only_probe:
                    read_only_probe.execute(sql('BEGIN IMMEDIATE'))
                    for _ in range(10):
                        reread = view('work_package', quality_context_id='fixture-context')
                        assert reread['case_id'] == packet['case_id'] and reread['facts'] == packet['facts'], reread
                change_scripts({'C1': 'tests/API/C1.py'})
                incomplete = view()['next_action']
                assert incomplete['reason_code'] == 'workflow_environment_reuse_scope_mismatch', incomplete
                assert incomplete['missing_script_bindings'] == ['C0']
                change_scripts(reuse_plan['cases'])
                scoped_args = {'workflow_id': 'fixture-workflow', 'case_order': 'source_desc', 'limit': 1,
                               'environment': 'test', 'app_id': 'api-app', 'surface': channel['id'],
                               'expected_sheet_id': 'tab', 'expected_spreadsheet_token': 'workbook'}
                admission_started = time.monotonic()
                ready = call_mcp('agent_workflow_get', {**scoped_args, 'section': 'execution'}, request_id='fresh-admission')
                action = ready['next_action']
                assert action['case_id'] == 'C1' and action['part_id'] == 'http-suite'
                assert action['revision'] == actual['revision'] and action['client_request_id']
                assert action['client_request_id'] == view()['next_action']['client_request_id']

                def dispatch(step=None):
                    step = step or action
                    return run_cases(app, sn=sn, platform=platform,
                        script_targets=[{'requirement_id': 'API', 'case_ids': ['C1']}], case_matrix=matrix,
                        revision=step['revision'], env_profile='test', env_surface=channel['id'],
                        workflow_id='fixture-workflow', plan_part_id=step['part_id'],
                        quality_baseline_id='fixture-quality', plugin_user_id=owner,
                        client_request_id=step['client_request_id'], async_exec=True)
                receipt = dispatch()
                task_id = receipt.get('run_id') or receipt['task_id']
                dispatch_ms = round((time.monotonic() - admission_started) * 1000)
                waiting = call_mcp('agent_workflow_get', {**scoped_args, 'section': 'execution'}, request_id='fresh-wait')
                assert waiting['next_action']['action'] == 'wait_formal' and waiting['next_action']['task_id'] == task_id
                assert waiting['writeback_candidates'] == []
                rerun_args = {**scoped_args, 'section': 'execution', 'rerun_case_ids': ['C1'],
                              'rerun_request_id': 'operator-api-retest'}
                rerun_wait = call_mcp('agent_workflow_get', rerun_args, request_id='rerun-in-flight')
                assert rerun_wait['next_action']['action'] == 'wait_formal'
                assert rerun_wait['next_action']['task_id'] == task_id
                retry = dispatch()
                assert (retry.get('run_id') or retry['task_id']) == task_id
                peer.allow_submit.set()
                assert peer.second_submit_waiting.wait(12), 'second matrix variant was not submitted'
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    partial = run_store.get(task_id)
                    if sum(passed(case, partial) for case in partial['cases']) == 1:
                        break
                    if any(case.get('finished_at') for case in partial['cases']):
                        raise AssertionError('first received case was not formally passed: ' + json.dumps([
                            {key: case.get(key) for key in ('status', 'summary', 'error', 'reason_code')} for case in partial['cases']]))
                    time.sleep(.1)
                else:
                    raise AssertionError('did not receive first formal matrix verdict while second was paused')
                partial_view = view()
                assert partial_view['writeback_candidates'] == [] and partial_view['next_action']['task_id'] == task_id
                peer.allow_second_submit.set()
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    doc = run_store.get(task_id)
                    get_registry().get_node('apifixture').last_seen = time.time()
                    if doc and not run_store.task_is_live(doc): break
                    time.sleep(.1)
                else: raise AssertionError('formal API task did not complete: ' + json.dumps(doc))
                assert doc['quality_binding']['baseline_id'] == 'fixture-quality'
                assert all(case['quality_case_revision']['revision_id'] == pinned_id for case in doc['cases'])
                assert [case['status'] for case in doc['cases']] == ['pass', 'pass'], doc
                assert all(passed(case, doc) for case in doc['cases']), doc['cases']
                assert {case['matrix_variant_id'] for case in doc['cases']} == {'first', 'second'}
                assert len({case['attempt_id'] for case in doc['cases']}) == 2
                assert 'script.submit' in [cap for cap, _ in peer.calls] and 'record.sync' in peer.callbacks and 'script.lease' in peer.callbacks
                counts = peer.query({'type': 'counts'})
                if web:
                    assert counts['counts']['web_open'] == 2, counts
                    assert {'current_login_unverified', 'current_role_unverified', 'current_entry_unverified',
                            'current_test_data_unverified'} <= set(packet['gaps'])
                    assert packet['resources']['login_configuration']['classification'] == 'configuration_only_not_current_session'
                else:
                    assert counts['counts']['submit'] == counts['counts']['auth'] == 2, counts
                before = len([cap for cap, _ in peer.calls if cap == 'script.submit'])
                again = dispatch()
                assert (again.get('run_id') or again['task_id']) == task_id
                assert len([cap for cap, _ in peer.calls if cap == 'script.submit']) == before
                with session_scope() as db:
                    original_workflow = db.get(AgentWorkflow, (owner, 'fixture-workflow'))
                    frozen_state, frozen_revision = deepcopy(original_workflow.state), original_workflow.revision
                retest = call_mcp('agent_workflow_get', rerun_args, request_id='rerun-after-settlement')['next_action']
                assert retest['action'] == 'run_full_manifest' and retest['run']['case_matrix'] == matrix
                assert retest['run']['quality_baseline_id'] == 'fixture-quality'
                assert retest['run']['client_request_id'] == retest['client_request_id']
                assert retest['client_request_id'] != action['client_request_id']
                repeated = call_mcp('agent_workflow_get', rerun_args, request_id='rerun-repeat')['next_action']
                assert repeated == retest
                assert len([cap for cap, _ in peer.calls if cap == 'script.submit']) == before
                with session_scope() as db:
                    after_query = db.get(AgentWorkflow, (owner, 'fixture-workflow'))
                    assert after_query.state == frozen_state and after_query.revision == frozen_revision

                rerun_receipt = dispatch(retest)
                task_id = rerun_receipt.get('run_id') or rerun_receipt['task_id']
                rerun_live = call_mcp('agent_workflow_get', rerun_args, request_id='rerun-admitted')
                assert rerun_live['next_action']['action'] in {'wait_formal', 'review_formal', 'writeback'}
                assert rerun_live['pending'] == 1
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    rerun_doc = run_store.get(task_id)
                    get_registry().get_node('apifixture').last_seen = time.time()
                    if rerun_doc and not run_store.task_is_live(rerun_doc):
                        break
                    time.sleep(.1)
                else:
                    raise AssertionError('authorized rerun did not complete')
                assert all(passed(case, rerun_doc) for case in rerun_doc['cases'])
                rerun_reviewed = call_mcp('agent_workflow_get', rerun_args, request_id='rerun-reviewed')
                assert rerun_reviewed['next_action']['action'] == 'writeback' and rerun_reviewed['pending'] == 1
                assert rerun_reviewed['writeback_candidates'][0]['task_ids'] == [task_id]
                rerun_submit_count = len([cap for cap, _ in peer.calls if cap == 'script.submit'])
                rerun_again = dispatch(retest)
                assert (rerun_again.get('run_id') or rerun_again['task_id']) == task_id
                assert len([cap for cap, _ in peer.calls if cap == 'script.submit']) == rerun_submit_count
                assert call_mcp('agent_workflow_get', rerun_args, request_id='rerun-reviewed-repeat') == rerun_reviewed

                class SheetFixture:
                    def __init__(self):
                        self.calls = []
                        self.delayed = None
                        self.cells = {'A3': {'value': 'C1'}, 'I3': {'value': None}, 'I1': {'value': '自测结果'}}

                    def call(self, **req):
                        assert req['node_id'] == 'fake-feishu'
                        command, options = req['params']['command'], req['params']['options']
                        assert options['spreadsheet-token'] == 'workbook'
                        self.calls.append(command[-1])
                        if command[-1] == '+cells-get':
                            return {'ok': True, 'data': {'data': {'ranges': [
                                {'range': f'tab!{ref}', 'cells': [[deepcopy(self.cells[ref.split(':')[0]])]]}
                                for ref in options['range'].split(',')]}}}
                        assert command[-1] == '+batch-update' and options['yes'] is True
                        value, color = options['operations']
                        assert value['input']['range'] == 'I3' and color['input']['range'] == 'A3'
                        self.delayed = (value['input']['cells'][0][0], color['input']['font_color'])
                        raise PluginCallError('simulated timeout before remote update becomes observable')

                    def complete_delayed_write(self):
                        note, color = self.delayed
                        self.cells['I3'] = note
                        self.cells['A3']['cell_styles'] = {'font_color': color}

                sheet = SheetFixture()
                body = SheetWritebackBody(app_id='api-app', environment='test', surface=channel['id'],
                    sheet_id='tab', spreadsheet_token='workbook', result_column='I', result_header='自测结果')
                write_started = time.monotonic()
                candidate = call_mcp('agent_workflow_get', {**scoped_args, 'section': 'execution',
                                     'writeback_case_id': 'C1'}, request_id='fresh-result')['writeback_candidates'][0]
                job = agent_tasks.create(owner, 'fixture-agent-task', 'Isolated writeback', project_id='api-project',
                                         intent='execute_only', activity_plan=['verification', 'report'])
                agent_tasks.mutate(owner, 'fixture-agent-task', 'event', {'event_id': 'announce',
                    'summary': 'Published ' + job['board_url'], 'startup_delivered': True, 'phase': 'verification'})
                agent_tasks.link(owner, 'fixture-agent-task', 'workflow', 'fixture-workflow')

                assert candidate['row'] == 3 and candidate['verdict'] == 'passed'
                assert candidate['result_binding'] == {'result_column': 'I', 'result_header': '自测结果'}
                with patch('mino_nexus.resources.node_plugin_call.call_plugin', sheet.call):
                    try:
                        apply(owner, 'fixture-workflow', 'C0', body)
                    except ValueError as e:
                        assert str(e) == 'sheet_writeback_formal_verdict_required'
                    else:
                        raise AssertionError('unjudged case was allowed to write')
                    sheet.cells['A3']['value'] = 'MOVED'
                    moved = apply(owner, 'fixture-workflow', 'C1', body)
                    assert moved['reason_code'] == 'sheet_row_or_header_changed' and '+batch-update' not in sheet.calls
                    sheet.cells['A3']['value'] = 'C1'
                    sheet.cells['I3']['value'] = 'human result'
                    filled = apply(owner, 'fixture-workflow', 'C1', body)
                    assert filled['reason_code'] == 'sheet_result_cell_contains_unmanaged_value'
                    sheet.cells['I3']['value'] = None
                    write_url = workflow_url + '/sheet-writeback/C1'
                    unknown = call_mcp('case_sheet_writeback', {**body.model_dump(), 'workflow_id': 'fixture-workflow',
                                       'case_id': 'C1', 'agent_task_id': 'fixture-agent-task'}, request_id='write-lost')
                    assert unknown['status'] == 'unknown', unknown
                    observed = view(writeback_case_id='C1')['writeback_candidates'][0]['writeback']
                    assert observed['writeback_id'] == unknown['writeback_id'] and observed['status'] == 'unknown'
                    rerun_unknown = call_mcp('agent_workflow_get', rerun_args, request_id='rerun-write-unknown')
                    assert rerun_unknown['pending'] == 1 and rerun_unknown['next_action']['action'] == 'reconcile_writeback'
                    assert rerun_unknown['required_action']['arguments']['writeback_id'] == unknown['writeback_id']
                    stored = call_mcp('case_sheet_reconcile', {'workflow_id': 'fixture-workflow', 'case_id': 'C1'},
                                      request_id='fresh-reconcile')['items']
                    assert len(stored) == 1 and stored[0]['writeback_id'] == unknown['writeback_id']
                    unresolved = recover(owner, 'fixture-workflow', 'C1', stored[0]['writeback_id'])
                    assert unresolved['status'] == 'unknown' and sheet.calls.count('+batch-update') == 1
                    assert apply(owner, 'fixture-workflow', 'C1', body)['status'] == 'unknown'
                    sheet.complete_delayed_write()
                    confirmed_response = client.get(write_url, params={'writeback_id': stored[0]['writeback_id']})
                    assert confirmed_response.status_code == 200, confirmed_response.text
                    confirmed = confirmed_response.json()['data']
                    assert confirmed['status'] == 'confirmed', confirmed
                    assert view(writeback_case_id='C1')['writeback_candidates'][0]['writeback']['status'] == 'confirmed'
                    assert sheet.cells['A3']['cell_styles']['font_color'] == '#008000'
                    assert apply(owner, 'fixture-workflow', 'C1', body)['status'] == 'confirmed'
                    assert sheet.calls.count('+batch-update') == 1
                    completed_rerun = call_mcp('agent_workflow_get', rerun_args, request_id='rerun-durable-completion')
                    assert completed_rerun['pending'] == 0 and completed_rerun['next_action']['action'] == 'report'
                    assert completed_rerun['writeback_candidates'][0]['writeback']['status'] == 'confirmed'
                    assert call_mcp('agent_workflow_get', rerun_args, request_id='rerun-completed-repeat') == completed_rerun
                    assert len([cap for cap, _ in peer.calls if cap == 'script.submit']) == rerun_submit_count
                write_ms = round((time.monotonic() - write_started) * 1000)
                assert not list(root.rglob('.git')) and not list(root.rglob('source.zip'))
                result = {'ok': True, 'platform': platform, 'target_requests': 2, 'matrix_instances': 2, 'fixture_metrics_ms': {
                    'accurate_missing_binding': blocked_ms, 'first_admission': dispatch_ms,
                    'writeback_including_reconciliation': write_ms}, 'checks': ['formal_run_cases_entry',
                    'actual_target_admission_and_resource', 'frozen_source_plan_environment', 'persistent_dispatch', 'scout_submit_spawn_git_target',
                    'production_transport_summary_sync', 'authenticated_callback_lease', 'formal_matrix_pass_projection', 'plan_bound_quality_baseline',
                    'request_id_no_reexecution', 'tail_first_via_locked_sheet', 'fresh_work_package_missing_script',
                    'partial_reuse_and_expired_memory', 'partial_matrix_not_writeable', 'assistant_http_and_mcp_routes',
                    'live_projection_does_not_reserve_sqlite_writer',
                    'explicit_rerun_mcp_array_roundtrip_no_dispatch_stable_request',
                    'rerun_review_writeback_reconcile_durable_non_looping_completion',
                    'simulated_sheet_timeout_recovered_no_resend', 'unjudged_no_write', 'moved_row_no_write',
                    'manual_cell_preserved', 'durable_receipt_visible_to_fresh_reader',
                    'nexus_no_script_checkout_or_report_bytes']}
        finally:
            peer.allow_submit.set()
            peer.allow_second_submit.set()
            controller = next((t for t in threading.enumerate() if t.name == f'case-run-{task_id}'), None)
            if controller is not None:
                controller.join(timeout=20)
            peer.close()
            assert controller is None or not controller.is_alive(), 'Nexus did not finish run cleanup'
        print(json.dumps(result))


if __name__ == '__main__': main()
