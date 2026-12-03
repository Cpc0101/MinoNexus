#!/usr/bin/env python3
"""Disposable SQLite and authenticated-plugin fixtures; no business sheet writes."""
from copy import deepcopy
import importlib
import os
from pathlib import Path
import re
import sys
import tempfile
from threading import RLock, Thread
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class FakeSheet:
    def __init__(self):
        self.cells = {f'{col}{row}': {'value': value} for row, values in enumerate([
            ['Case ID', 'Steps', 'Expected', '', 'History'],
            ['C1', 'Open\nCheck', 'Correct', '', 'keep C1'],
            ['C2', 'Click', 'Visible', '', 'keep C2'],
            ['C3', 'Submit', 'Saved', '', 'keep C3'],
        ], 1) for col, value in zip('ABCDE', values)}
        self.right = 5
        self.writes = []
        self.insertions = 0
        self.lock = RLock()
        self.truncated = False
        self.wrong_sheet = False
        self.shape = 'new'
        self.lose_header = False
        self.lose_result = False
        self.fail_style = False
        self.fail_read = False

    def call(self, *, kind, plugin_id, capability_id, node_id, timeout, params):
        from mino_nexus.resources.node_plugin_call import PluginCallError
        from mino_nexus.assistant.workflow_sheet_writeback import _col, _letters
        assert (kind, plugin_id, capability_id, node_id) == ('cli', 'feishu', 'plugin.cli.feishu', 'node')
        action, options = params['command'][1], params['options']
        assert options['spreadsheet-token'] == 'book'
        with self.lock:
            if params['mode'] == 'read' and self.fail_read:
                raise PluginCallError('fixture_read_unavailable')
            if action == '+table-get':
                assert options['no-header'] is True and 'range' not in options
                columns = [_letters(i) for i in range(1, self.right + 1)]
                values = [[self.cells.get(f'{c}{r}', {}).get('value') for c in columns] for r in range(1, 5)]
                sheet = {'sheet_id': 'wrong' if self.wrong_sheet else 'sheet', 'range': f'A1:{columns[-1]}4', 'truncated': self.truncated}
                if self.shape == 'new':
                    sheet.update(columns=[{'name': f'col{i}'} for i in range(len(columns))], rows=values)
                else:
                    sheet.update(columns=columns, data=values)
                return {'ok': True, 'data': {'sheets': [sheet], 'complete': not self.truncated}}
            if action == '+cells-get':
                blocks = []
                for area in options['range'].split(','):
                    coordinate = area.split(':')[0]
                    blocks.append({'actual_range': 'sheet!' + area, 'cells': [[deepcopy(self.cells.get(coordinate, {'value': None}))]]})
                return {'ok': True, 'data': {'ranges': blocks}}
            assert params['mode'] == 'write'
            self.writes.append(deepcopy(params))
            if action == '+dim-insert':
                column = _col(options['position'])
                assert column == self.right + 1, (column, self.right)
                self.right += 1
                self.insertions += 1
            elif action == '+cells-set':
                self.cells.setdefault(options['range'], {})['value'] = options['cells'][0][0]['value']
                if self.lose_header:
                    self.lose_header = False
                    raise PluginCallError('fixture_header_ack_lost')
            elif action == '+batch-update':
                for operation in options['operations']:
                    args = operation['input']
                    cell = self.cells.setdefault(args['range'], {})
                    if operation['shortcut'] == '+cells-set':
                        cell['value'] = args['cells'][0][0]['value']
                        if self.fail_style:
                            self.fail_style = False
                            raise PluginCallError('fixture_partial_batch')
                    else:
                        cell['style'] = {k: v for k, v in args.items() if k not in {'sheet_id', 'range'}}
                if self.lose_result:
                    self.lose_result = False
                    raise PluginCallError('fixture_result_ack_lost')
            else:
                raise AssertionError(action)
            return {'ok': True, 'data': {'written': True}}


def expect(fn, code):
    try:
        fn()
    except ValueError as exc:
        assert str(exc) == code, (str(exc), code)
        return
    raise AssertionError(code)


def main():
    with tempfile.TemporaryDirectory(prefix='mino-task-sheet-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup  # noqa: F401
        from mino_nexus.core.database import engine, ensure_db, session_scope
        ensure_db()
        assert Path(engine.url.database).resolve().is_relative_to(Path(root).resolve()), engine.url.database
        from mino_nexus.models.task_sheet_result import TaskSheetResult as Journal
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.models.project import Project
        from mino_nexus.models.auth import User
        from mino_nexus.models.case_source import CaseSource, CaseSourceRead, CaseSourceRow
        from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
        from mino_nexus.models.agent_workflow import AgentWorkflow
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.contract.quality import digest, now
        from mino_nexus.contract.task_sheet_results import debug, formal
        from mino_nexus.assistant import task_sheet_results as writer
        from mino_nexus.casework.task_sheet_outbox import register
        from mino_nexus.casework.case_sources import resolve_successful_read
        from mino_nexus.assistant.workflow_sheet_writeback import _current_source
        sheet = FakeSheet()
        cfg = {'node_id': 'node', 'spreadsheet_token': 'book', 'sheet_id': 'sheet', 'range': 'A1:C4',
               'header_rows': 1, 'columns': {'external_case_no': 0, 'steps_raw': 1, 'expected_raw': 2}}
        rows = [{'number': 'C' + str(i), 'fields': {'steps_raw': steps, 'expected_raw': expected},
                 'position': {'row': i + 1, 'sheet_id': 'sheet'}} for i, (steps, expected) in enumerate([
                    ('Open\nCheck', 'Correct'), ('Click', 'Visible'), ('Submit', 'Saved')], 1)]
        content = digest(sorted((item['number'], digest(item['fields'])) for item in rows))
        with execution_user('owner'), session_scope() as db:
            db.add(User(user_id='owner', email='fixture@example.invalid'))
            db.add(Project(id='project', name='Fixture', created_by='owner'))
            db.add(CaseSource(source_id='source', project_id='project', owner_user_id='owner', kind='sheets',
                              configuration=cfg, content_digest=content, generation=1))
            db.add(CaseSourceRead(read_id='read', source_id='source', generation=1, status='succeeded', created_at=now(),
                                  receipt={'source_id': 'source', 'read_id': 'read', 'generation': 1, 'content_hash': content, 'complete': True, 'units': ['C1', 'C2', 'C3']}))
            db.add(CaseSourceSnapshot(read_id='read', project_id='project', source_id='source', generation=1,
                                      content_hash=content, configuration=cfg, rows=rows, created_at=now()))
            for item in rows:
                db.add(CaseSourceRow(source_id='source', external_case_no=item['number'], case_id=item['number'],
                                     content_digest=digest(item['fields']), source_position=item['position']))
        with execution_user('owner'), session_scope() as db:
            canonical = resolve_successful_read('read', 'owner', db=db)
            db.add(AgentWorkflow(owner_user_id='owner', workflow_id='workflow', revision=1, updated_at=now(),
                                 state={'workflow_id': 'workflow', 'project_id': 'project', 'source_read_id': 'read',
                                        'source': canonical['source'], 'expected_units': ['C1', 'C2', 'C3']}))
        original = deepcopy(sheet.cells)

        def task(task_id, kind='formal', cases=None):
            doc = {'run_id': task_id, 'task_id': task_id, 'owner_user_id': 'owner', 'project_id': 'project',
                   'workflow_binding': {'workflow_id': 'workflow'}, 'cases': cases or [], 'status': 'running'}
            if kind == 'debug':
                doc.update(execution_kind='debug', cases=[{'case_id': 'debug', 'report_run_id': task_id + '::debug'}])
            else:
                writer.prepare_formal('owner', doc)
            with session_scope() as db:
                db.add(AppRegressionRun(run_id=task_id, owner_user_id='owner', status='running', payload=doc))
                register(db, doc)
            return doc

        def process(task_id):
            writer.process(writer._key('owner', task_id, 'column'))

        def command(task_id, case_id, request, outcome):
            args = {'workflow_id': 'workflow', 'case_id': case_id, 'client_request_id': request, 'code': 'case.assert_true(True)'}
            writer.bind_debug('owner', task_id, task_id + '::debug', args)
            writer.capture_debug('owner', task_id, {'command': {'request_id': request, 'state': 'completed', 'result': outcome}})
            return args

        with execution_user('owner'), patch('mino_nexus.resources.node_plugin_call.call_plugin', side_effect=sheet.call):
            task('formal', cases=[{'case_id': 'C1', 'status': 'pass', 'run_purpose': 'verification'},
                                 {'case_id': 'C2', 'status': 'fail', 'summary': 'Expected Visible\nActual Hidden', 'reason_code': 'assertion_failed'},
                                 {'case_id': 'C3', 'status': 'skipped', 'summary': 'Not in this release\nFeature disabled'}])
            process('formal')
            assert sheet.cells['F1']['value'] == 'formal'
            assert sheet.cells['F2']['style']['background_color'] == '#FFEB9C'  # Evidence-free pass is unverified.
            assert sheet.cells['F3']['style']['background_color'] == '#FFC7CE'
            assert 'Expected Visible\nActual Hidden' in sheet.cells['F3']['value']
            assert sheet.cells['F4']['style']['background_color'] == '#FFEB9C'
            assert 'Feature disabled' in sheet.cells['F4']['value']
            assert all(sheet.cells[k] == v for k, v in original.items())
            assert sheet.cells['F3']['style']['word_wrap'] == 'auto-wrap'
            count = len(sheet.writes)
            process('formal')
            assert len(sheet.writes) == count and sheet.insertions == 1

            # Original formal evidence gates, not a mocked PASS predicate.
            from tools.check_agent_quality_contracts import frozen_task
            complete = frozen_task('formal')
            assert formal(complete, 'C1')['verdict'] == 'passed'
            writer._result('owner', 'formal', writer._load(writer._key('owner', 'formal', 'column'))[0],
                           'C1', formal(complete, 'C1'), 'complete-scout-evidence')
            assert sheet.cells['F2']['style']['background_color'] == '#C6EFCE'
            complete['cases'][0]['source_coverage']['missing'] = ['E1']
            assert formal(complete, 'C1')['verdict'] == 'unverified'
            multi = frozen_task('multi')
            second = deepcopy(multi['cases'][0])
            second['status'] = 'pending'
            multi['cases'].append(second)
            assert formal(multi, 'C1') is None
            second['status'] = 'blocked'
            second['summary'] = 'Second target has no account'
            assert formal(multi, 'C1')['verdict'] == 'blocked'

            task('debug-task', 'debug')
            passed = {'status': 'completed', 'validation_status': 'assertions_passed', 'assertions': 1}
            args = command('debug-task', 'C1', 'r1', passed)
            process('debug-task')
            assert sheet.cells['G1']['value'] == 'debug-task（调试）'
            assert sheet.cells['G2']['style']['background_color'] == '#C6EFCE'
            assert sheet.cells['G2']['value'].startswith('通过\n')
            assert '调试' not in sheet.cells['G2']['value'] and '非正式结果' not in sheet.cells['G2']['value']
            writer.bind_debug('owner', 'debug-task', 'debug-task::debug', args)
            writer.capture_debug('owner', 'debug-task', {'command': {'request_id': 'r1', 'state': 'completed', 'result': passed}})
            process('debug-task')
            assert sheet.insertions == 2
            expect(lambda: writer.bind_debug('owner', 'debug-task', 'debug-task::debug', {**args, 'case_id': 'C2'}), 'debug_sheet_request_binding_conflict')
            expect(lambda: writer.bind_debug('other', 'debug-task', 'debug-task::debug', args), 'debug_sheet_task_scope_mismatch')
            failed = {'status': 'failed', 'validation_status': 'failed', 'summary': 'Button missing\nExpected Submit\nActual none', 'reason_code': 'locator_missing'}
            command('debug-task', 'C1', 'r2', failed)
            process('debug-task')
            assert sheet.insertions == 2 and sheet.cells['G2']['style']['background_color'] == '#FFC7CE'
            assert 'Button missing\nExpected Submit\nActual none' in sheet.cells['G2']['value']
            command('debug-task', 'C2', 'r3', {'status': 'completed', 'validation_status': 'observed', 'assertions': 0})
            process('debug-task')
            assert sheet.cells['G3']['style']['background_color'] == '#FFEB9C'
            assert '不能记为通过' in sheet.cells['G3']['value']
            assert sheet.cells['F3']['value'].startswith('失败\n')  # Formal history remains intact.

            # ACK lost after a committed header: restart reads, never inserts again.
            task('lost-header', 'debug')
            command('lost-header', 'C1', 'r1', passed)
            sheet.lose_header = True
            process('lost-header')
            with session_scope() as db:
                assert db.get(Journal, writer._key('owner', 'lost-header', 'column')).status == 'unknown'
            count = sheet.insertions
            writer = importlib.reload(writer)
            process('lost-header')
            assert sheet.insertions == count and sheet.cells['H2']['style']['background_color'] == '#C6EFCE'

            # Partially committed value/style: read-only recovery; newer results cannot leapfrog.
            sheet.fail_style = True
            command('lost-header', 'C1', 'r2', failed)
            process('lost-header')
            count = len(sheet.writes)
            command('lost-header', 'C1', 'r3', passed)
            process('lost-header')
            assert len(sheet.writes) == count
            assert sheet.cells['H2']['value'].startswith('失败\n')
            sheet.cells['H2']['style'].update(background_color='#FFC7CE', word_wrap='auto-wrap')
            writer.get_status('owner', 'lost-header', reconcile=True)
            process('lost-header')
            assert sheet.cells['H2']['value'].startswith('通过\n') and sheet.insertions == 3

            sheet.lose_result = True
            command('lost-header', 'C1', 'r4', failed)
            process('lost-header')
            count = len(sheet.writes)
            process('lost-header')
            assert len(sheet.writes) == count and sheet.cells['H2']['style']['background_color'] == '#FFC7CE'

            # Repeated debug run on a new task creates one new column; malformed reads never write.
            task('truncated', 'debug')
            command('truncated', 'C1', 'r1', passed)
            sheet.truncated = True
            count = len(sheet.writes)
            process('truncated')
            assert len(sheet.writes) == count
            sheet.truncated = False
            sheet.wrong_sheet = True
            process('truncated')
            assert len(sheet.writes) == count
            sheet.wrong_sheet = False
            sheet.shape = 'old'
            sheet.cells['B2']['value'] = 'human edit'
            process('truncated')
            assert len(sheet.writes) == count
            sheet.cells['B2']['value'] = 'Open\nCheck'
            process('truncated')
            assert sheet.cells['I1']['value'] == 'truncated（调试）' and sheet.insertions == 4
            assert all(sheet.cells[k] == v for k, v in original.items())

            # New results cannot overwrite human feedback.
            sheet.cells['I2']['value'] = 'human feedback'
            command('truncated', 'C1', 'r2', failed)
            count = len(sheet.writes)
            process('truncated')
            assert sheet.cells['I2']['value'] == 'human feedback' and len(sheet.writes) == count

            # Raw newline feedback survives secret redaction.
            display = debug({'request_id': 'safe', 'state': 'completed', 'result': {**failed, 'summary': 'First\npassword=hidden\nLast'}})
            assert 'First\npassword=[hidden]\nLast' in display['text']
            assert 'password=hidden' not in display['text']
            assert formal({'cases': [{'case_id': 'C1', 'status': 'blocked', 'summary': 'No data'}]}, 'C1')['verdict'] == 'blocked'
            assert formal({'cases': [{'case_id': 'C1', 'status': 'pending'}]}, 'C1') is None
            assert debug({'request_id': 'safe', 'state': 'completed', 'result': {**passed, 'write_stopped': True}})['verdict'] == 'unverified'
            expect(lambda: writer.get_status('other', 'formal'), 'sheet_task_not_found')
            # Both processors race the same durable claim; only one remote column is inserted.
            task('concurrent', 'debug')
            command('concurrent', 'C1', 'r1', passed)
            count = sheet.insertions
            errors = []
            def concurrent_process():
                try:
                    process('concurrent')
                except Exception as exc:
                    errors.append(exc)
            threads = [Thread(target=concurrent_process) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            assert not errors, errors
            process('concurrent')
            assert sheet.insertions == count + 1
            assert sheet.cells['J1']['value'] == 'concurrent（调试）'

            # No callback was seen: recover the exact older command, not the latest request.
            from mino_nexus.loop.task_sheet_results import tick as recovery_tick
            args = {'workflow_id': 'workflow', 'case_id': 'C2', 'client_request_id': 'older', 'code': 'pass'}
            writer.bind_debug('owner', 'concurrent', 'concurrent::debug', args)
            calls = []
            def recovered_control(session, operation, body):
                calls.append((session, operation, body))
                return {'command': {'request_id': body['client_request_id'], 'state': 'completed', 'result': failed}}
            with patch('mino_nexus.loop.debug_cases.control', side_effect=recovered_control):
                recovery_tick(limit=20)
            assert ('concurrent::debug', 'status', {'client_request_id': 'older'}) in calls
            assert sheet.cells['J3']['style']['background_color'] == '#FFC7CE'
            assert sheet.insertions == count + 1

            # Production debug control removes Nexus-only identity fields from Scout requests.
            from mino_nexus.loop.debug_cases import control
            record = {'session_id': 'concurrent::debug', 'task_id': 'concurrent', 'owner_user_id': 'owner',
                      'attempt_id': 'attempt', 'sn': 'device', 'status': 'running', 'node_id': 'node',
                      'payload': {'execution_kind': 'debug', 'platform': 'web'}}
            sent = []
            def scout_call(node, action, body, **options):
                sent.append(body)
                return {'command': {'request_id': 'wire', 'state': 'completed', 'result': passed}}
            with patch('mino_nexus.resources.scout_record_store.get', return_value=record), \
                 patch('mino_nexus.loop.debug_cases._wait_control_node', return_value=(object(), record)), \
                 patch('mino_nexus.loop.debug_cases.wire_owner', return_value='owner'), \
                 patch('mino_nexus.loop.debug_cases.normalize_incoming', side_effect=lambda record, data, node: data), \
                 patch('mino_nexus.loop.debug_cases._call', side_effect=scout_call):
                response = control('concurrent::debug', 'execute', {'workflow_id': 'workflow', 'case_id': 'C3',
                                   'client_request_id': 'wire', 'code': 'pass'})
                assert response['sheet_result_binding']['status'] == 'pending'
            assert sent and all('workflow_id' not in body and 'case_id' not in body for body in sent)
            process('concurrent')
            assert sheet.cells['J4']['style']['background_color'] == '#C6EFCE'

            # Admission and outbox roll back together on a failed transaction.
            rolled = {'run_id': 'rolled', 'owner_user_id': 'owner', 'project_id': 'project',
                      'workflow_binding': {'workflow_id': 'workflow'}}
            writer.prepare_formal('owner', rolled)
            try:
                with session_scope() as db:
                    db.add(AppRegressionRun(run_id='rolled', owner_user_id='owner', payload=rolled))
                    register(db, rolled)
                    raise RuntimeError('fixture rollback')
            except RuntimeError:
                pass
            with session_scope() as db:
                assert db.get(AppRegressionRun, 'rolled') is None
                assert db.get(Journal, writer._key('owner', 'rolled', 'column')) is None

            with session_scope() as db:
                assert _current_source(db, 'owner', 'read')[1] == cfg
                assert db.get(CaseSourceSnapshot, 'read').rows == rows
                assert db.get(AgentWorkflow, ('owner', 'workflow')).state['source'] == canonical['source']
                assert db.query(Journal).filter_by(kind='column').count() == 5

        # Real HTTP/schema surface with a disposable identity; no socket or server.
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from mino_nexus.api.rCaseRunner import router, DebugControlRequest
        from mino_nexus.api.deps import current_session
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[current_session] = lambda: {'user_id': 'owner'}
        with execution_user('owner'), TestClient(app) as client:
            response = client.get('/case-runner/tasks/debug-task/sheet-results')
            assert response.status_code == 200, response.text
            assert response.json()['data']['column_header'] == 'debug-task（调试）'
        body = DebugControlRequest(workflow_id='workflow', case_id='C1', client_request_id='r1', code='pass')
        assert body.case_id == 'C1'
        print('PASS: atomic admission outbox; formal/debug task columns; header-only debug marker; green/red/yellow; multiline feedback; idempotency; history/source protection; restart/unknown-write reconciliation; truncated/wrong-sheet rejection; HTTP/ownership contracts.')
        print('Disposable database and fake authenticated Feishu plugin only; no business cases, sheets, or devices executed.')


if __name__ == '__main__':
    main()
