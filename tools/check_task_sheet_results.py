#!/usr/bin/env python3
"""Retired task-column IO, retained receipts and evidence-backed display checks."""
from copy import deepcopy
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def expect(action, reason):
    try:
        action()
    except ValueError as exc:
        assert str(exc) == reason, (str(exc), reason)
    else:
        raise AssertionError(reason)


def main():
    with tempfile.TemporaryDirectory(prefix='mino-task-sheet-native-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup  # noqa: F401
        from mino_nexus.core.database import engine, ensure_db, session_scope
        ensure_db()
        assert Path(engine.url.database).resolve().parent == Path(root).resolve()
        from mino_nexus.models.auth import User
        from mino_nexus.models.project import Project
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.models.task_sheet_result import TaskSheetResult as Journal
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.assistant import task_sheet_results as writer
        from mino_nexus.casework.task_sheet_outbox import register
        from mino_nexus.contract.task_sheet_results import debug, formal
        from mino_nexus.loop.task_sheet_results import tick as recovery_tick
        from tools.check_agent_quality_contracts import frozen_task
        at = '2026-12-04T00:00:00Z'
        binding = {'workflow_id': 'original', 'case_id': 'C1', 'request_id': 'original-write',
                   'column': 'F', 'header_cell': 'F1', 'result_cell': 'F2', 'sheet_id': 'sheet',
                   'verdict': 'failed', 'text': '失败\nOriginal multiline feedback', 'header_text': 'legacy',
                   'spreadsheet_token': 'book', 'execution_kind': 'formal'}
        with session_scope() as db:
            db.add_all([User(user_id='owner'), User(user_id='other'),
                        Project(id='project', name='Fixture', created_by='owner')])
            for task, kind in [('legacy', 'formal'), ('debug-task', 'debug'), ('empty', 'formal')]:
                db.add(AppRegressionRun(run_id=task, owner_user_id='owner', status='done',
                    payload={'run_id': task, 'project_id': 'project', 'execution_kind': kind}))
            for index, status in enumerate(('pending', 'writing', 'unknown', 'confirmed')):
                db.add(Journal(id='retained-'+status, owner_user_id='owner', task_id='legacy', kind='result',
                    sequence=index, status=status, binding={**binding, 'request_id': status},
                    reason_code='original-'+status, updated_at=at))
            db.add(Journal(id='other-row', owner_user_id='other', task_id='legacy', kind='result',
                status='unknown', binding=deepcopy(binding), updated_at=at))

        def original_rows():
            with session_scope() as db:
                return [(r.id, r.owner_user_id, r.task_id, r.kind, r.status, deepcopy(r.binding), r.reason_code, r.updated_at)
                        for r in db.query(Journal).order_by(Journal.id).all()]

        before = original_rows()
        with execution_user('owner'), patch('mino_nexus.resources.node_plugin_call.call_plugin',
                side_effect=AssertionError('Retired provider IO')), patch('mino_nexus.loop.debug_cases.control',
                side_effect=AssertionError('Retired task-column recovery must not query Scout')):
            for reconcile in (False, True, True):
                value = writer.get_status('owner', 'legacy', reconcile=reconcile)
                assert value['read_only'] and value['remote_reconciled'] is False
                assert value['execution'] == 'agent_native' and value['status'] == 'recorded'
                assert value['column_header'] == 'legacy' and len(value['items']) == 4
                assert {r['status'] for r in value['items']} == {'pending', 'writing', 'unknown', 'confirmed'}
                assert all(r['text'] == binding['text'] and r['result_cell'] == 'F2' for r in value['items'])
                assert writer.tick() == recovery_tick() == 0
            assert writer.get_status('owner', 'debug-task')['column_header'] == 'debug-task（调试）'
            assert writer.get_status('owner', 'empty')['status'] == 'unbound'
            expect(lambda: writer.get_status('other', 'legacy'), 'sheet_task_not_found')
            expect(lambda: writer.get_status('owner', 'missing'), 'sheet_task_not_found')
            doc = {'run_id': 'new', 'owner_user_id': 'owner', 'project_id': 'project'}
            writer.prepare_formal('owner', doc)
            assert doc['sheet_result_binding'] == {'status': 'agent_native', 'reason_code': 'integration_agent_native'}
            with session_scope() as db:
                register(db, doc)
                assert db.get(Journal, writer._key('owner', 'new', 'column')) is None
            args = {'workflow_id': 'original', 'case_id': 'C1', 'client_request_id': 'debug-new'}
            assert writer.bind_debug('owner', 'debug-task', 'debug-task::debug', args)['status'] == 'agent_native'
            assert writer.capture_debug('owner', 'debug-task', {'command': args}) is None
            assert original_rows() == before

            from fastapi import FastAPI
            from fastapi.testclient import TestClient
            from mino_nexus.api.rCaseRunner import router, DebugControlRequest
            from mino_nexus.api.deps import current_session
            app = FastAPI(); app.include_router(router)
            app.dependency_overrides[current_session] = lambda: {'user_id': 'owner'}
            with TestClient(app) as client:
                for method, suffix in [('get', ''), ('post', '/reconcile')]:
                    response = getattr(client, method)('/case-runner/tasks/legacy/sheet-results'+suffix)
                    assert response.status_code == 200, response.text
                    assert response.json()['data']['read_only'] and not response.json()['data']['remote_reconciled']
                assert client.get('/case-runner/tasks/missing/sheet-results').status_code == 404
            assert DebugControlRequest(workflow_id='original', case_id='C1', client_request_id='r1', code='pass').case_id == 'C1'
            assert original_rows() == before

        good = frozen_task('formal')
        assert formal(good, 'C1')['verdict'] == 'passed'
        assert formal(good, 'C1')['color'] == '#C6EFCE'
        assert formal(frozen_task('formal-fail', status='fail'), 'C1')['verdict'] == 'failed'
        assert formal({'cases': [{'case_id': 'C1', 'status': 'pass'}]}, 'C1')['verdict'] == 'unverified'
        assert formal({'cases': [{'case_id': 'C1', 'status': 'pending'}]}, 'C1') is None
        assert formal({'cases': [{'case_id': 'C1', 'status': 'blocked', 'summary': 'No data'}]}, 'C1')['verdict'] == 'blocked'
        passed = {'status': 'completed', 'validation_status': 'assertions_passed', 'assertions': 1}
        outcome = debug({'request_id': 'safe', 'state': 'completed', 'result': passed})
        assert outcome['verdict'] == 'passed' and '调试' not in outcome['text']
        for change in ({'assertions': 0}, {'inconclusive_steps': 1}, {'write_stopped': True}, {'execution_started': 'unknown'}):
            assert debug({'request_id': 'safe', 'state': 'completed', 'result': {**passed, **change}})['verdict'] == 'unverified'
        failed = debug({'request_id': 'safe', 'state': 'completed', 'result': {
            'status': 'failed', 'summary': 'First\npassword=hidden\nLast', 'reason_code': 'locator_missing'}})
        assert failed['verdict'] == 'failed' and failed['color'] == '#FFC7CE'
        assert 'First\npassword=[hidden]\nLast' in failed['text'] and 'password=hidden' not in failed['text']
        assert debug({'request_id': 'safe', 'state': 'completed', 'result': {'status': 'skipped'}})['color'] == '#FFEB9C'
    print('PASS: native formal admission creates no automatic outbox; retained task columns and unknown receipts remain read-only;')
    print('      retired processors perform no provider/Scout IO; ownership/HTTP and original formal/debug evidence display gates preserved.')
    print('Disposable SQLite and synthetic sealed receipts only; no provider, target UI, or business execution.')


if __name__ == '__main__':
    main()
