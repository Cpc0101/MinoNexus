"""Formal Nexus API run to real Scout submit/spawn/HTTP/record.sync over private pipes."""
from __future__ import annotations
from dataclasses import asdict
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
    def __init__(self):
        scout = Path(__file__).resolve().parents[2] / 'MinoScout'
        self.errors = tempfile.TemporaryFile(mode='w+')
        self.child = subprocess.Popen([sys.executable, str(scout / 'scripts/check_api_target.py'), '--serve'], cwd=scout,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.errors, text=True, bufsize=1)
        self.out_lock, self.state_lock = threading.Lock(), threading.Lock()
        self.pending, self.calls, self.callbacks = {}, [], []
        self.ready_queue = queue.Queue()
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
        self.calls.append((request.capability_id, dict(request.params)))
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
        from mino_nexus.casework import run_store
        from mino_nexus.contract.agent_workflow import transition
        from mino_nexus.contract.workflow_results import source_index
        from mino_nexus.contract.execution_evidence import passed
        from mino_nexus.loop.case_runner import run_cases
        ensure_db(); assert DB_PATH.resolve().is_relative_to(root)
        peer = ScoutPeer()
        try:
            actual = peer.ready; owner = actual['owner']; now = '2026-11-29T00:00:00+00:00'
            with execution_user(owner):
                app = {'id': 'api-app', 'name': 'API fixture', 'platforms': 'api', 'project_id': 'api-project'}
                env = application_channels(project_env.default_project_env(), [app])
                channel = next(row for row in env['channels'] if row.get('app_id') == 'api-app')
                env['profiles']['test'][channel['id']]['base_url'] = actual['url']
                source = actual['source']; source_hash = 'b' * 64
                sources = {'C1': {'text': source, 'text_hash': P.execution_digest(source)}}
                reuse_plan = {'ok': True, 'env': 'test', 'requirement': 'API', 'scope': 'full',
                              'selected': ['C1'], 'case_count': 1, 'cases': {'C1': 'tests/API/C1.py'},
                              'source': {'content_sha256': source_hash, 'read_id': 'fixture-read',
                                         'expected_units': ['C1'], 'content_sha256_source': 'receipt',
                                         'requirement_id': 'API', 'sheet_id': '', 'range': '', 'range_rows': 1},
                              'identity': [], 'fixtures': [], 'questions': [], 'blockers': [], 'next_action': 'run'}
                state = transition(None, 'init', 'fixture-workflow', {'scope': 'isolated API HTTP', 'project_id': 'api-project',
                    'source_read_id': 'fixture-read', 'source': {'kind': 'file', 'reference': 'fixture', 'content_hash': source_hash},
                    'expected_units': ['C1'], 'target_matrix': [{'case_ids': ['C1'], 'app_id': 'api-app', 'platform': 'api',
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
                    'scopes': [{'target': target, 'cases': [{'case_id': 'C1', 'status': 'applicable', 'reason': '', 'reference': ''}]}],
                    'parts': [{'part_id': 'http-suite', 'title': 'HTTP fixture', 'kind': 'case_suite', 'priority': 10,
                        'depends_on': [], 'target': target, 'script_commit': actual['revision'], 'dataset_ref': 'fixture',
                        'rows': [{**row, 'case_id': 'C1'} for row in matrix['C1']], 'case_wall_budget_sec': 0,
                        'quality_baseline_id': 'fixture-quality'}]}, state)
                state['obligation_index'] = source_index(sources)
                state['verification_plans'] = {'C1': actual['verification_plan']}
                with session_scope() as db:
                    db.add(Project(id='api-project', name='API fixture', env=env, created_by=owner))
                    db.add(App(id='api-app', project_id='api-project', name='API fixture', platforms='api', created_by=owner))
                    # Local Git repository belongs to the temporary Scout fixture, not a Nexus checkout.
                    db.add(ProjectScriptRepo(project_id='api-project', url=actual['repo'], branch='', updated_at=now))
                    db.add(ProjectRequirement(uid='fixture-req', project_id='api-project', requirement_id='API', title='HTTP fixture',
                        app_ids=['api-app'], created_by=owner, created_at=now, updated_at=now))
                    db.add(CaseSource(source_id='fixture-source', project_id='api-project', owner_user_id=owner, generation=1,
                        kind='file', configuration={'path': 'fixture.csv'}, content_digest=source_hash))
                    db.add(CaseSourceRead(read_id='fixture-read', source_id='fixture-source', generation=1, status='succeeded', created_at=now,
                        receipt={'source_id': 'fixture-source', 'read_id': 'fixture-read', 'generation': 1, 'complete': True, 'content_hash': source_hash, 'units': ['C1']}))
                    db.add(CaseSourceRow(source_id='fixture-source', external_case_no='C1', case_id='C1', content_digest=source_hash))
                    db.add(CaseSourceSnapshot(read_id='fixture-read', project_id='api-project', source_id='fixture-source', generation=1,
                        content_hash=source_hash, configuration={}, created_at=now, rows=[{'number': 'C1', 'fields': {
                            'precondition': source['preconditions'], 'steps_raw': source['steps'], 'expected_raw': source['expectations']}}]))
                    catalog_case = ProjectCase(project_id='api-project', case_id='C1', requirement_id='API', name='HTTP fixture')
                    db.add(catalog_case)
                    db.flush()
                    pinned = capture_case_revision(db, catalog_case)
                    pinned_id = pinned.id
                    db.add(QualityBaseline(id='fixture-quality', project_id='api-project', requirement_uid='fixture-req',
                        name='HTTP baseline', request_id='fixture-quality', request_hash='fixture', content_hash='c'*64,
                        manifest={'targets': [target], 'script_commit': actual['revision'], 'rules': []}, created_by=owner, created_at=now))
                    db.add(BaselineCase(baseline_id='fixture-quality', case_id='C1', revision_id=pinned.id))
                    db.add(AgentWorkflow(owner_user_id=owner, workflow_id='fixture-workflow', state=state, revision=0, updated_at=now))
                get_registry().register(P.Register(node_id='apifixture', token='fixture', platform='', scout_version='fixture', host={'os': 'mac'},
                    platform_contract_version=1, record_api_version=1, runtime_capabilities=actual['capabilities'],
                    executors=[P.ExecutorManifest(id='api', available=True, provides=[])], devices=[P.DeviceManifest(
                        sn=row['sn'], platform=row['platform'], channels=row['channels'], model=row['model']) for row in actual['devices']]),
                    send=peer.send, owner_user_id=owner)
                receipt = run_cases(app, sn='apiapifixture', platform='api', script_targets=[{'requirement_id': 'API', 'case_ids': ['C1']}],
                    case_matrix=matrix, revision=actual['revision'], env_profile='test', env_surface=channel['id'],
                    workflow_id='fixture-workflow', plan_part_id='http-suite', quality_baseline_id='fixture-quality', plugin_user_id=owner, client_request_id='fixture-request', async_exec=True)
                task_id = receipt.get('run_id') or receipt['task_id']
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
                assert counts['counts']['submit'] == counts['counts']['auth'] == 2, counts
                before = len([cap for cap, _ in peer.calls if cap == 'script.submit'])
                again = run_cases(app, sn='apiapifixture', platform='api', script_targets=[{'requirement_id': 'API', 'case_ids': ['C1']}],
                    case_matrix=matrix, revision=actual['revision'], env_profile='test', env_surface=channel['id'],
                    workflow_id='fixture-workflow', plan_part_id='http-suite', quality_baseline_id='fixture-quality', plugin_user_id=owner, client_request_id='fixture-request', async_exec=True)
                assert (again.get('run_id') or again['task_id']) == task_id
                assert len([cap for cap, _ in peer.calls if cap == 'script.submit']) == before
                assert not list(root.rglob('.git')) and not list(root.rglob('source.zip'))
                print(json.dumps({'ok': True, 'http_submissions': 2, 'matrix_instances': 2, 'checks': ['formal_run_cases_entry',
                    'actual_api_admission_and_resource', 'frozen_source_plan_environment', 'persistent_dispatch', 'scout_submit_spawn_git_http',
                    'production_transport_summary_sync', 'authenticated_callback_lease', 'formal_matrix_pass_projection', 'plan_bound_quality_baseline',
                    'request_id_no_reexecution', 'nexus_no_script_checkout_or_report_bytes']}))
        finally: peer.close()


if __name__ == '__main__': main()
