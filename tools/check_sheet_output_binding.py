#!/usr/bin/env python3
"""Disposable-DB output binding, HTTP, projection and immutable-state checks."""
from copy import deepcopy
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def expect(fn, code):
    try:
        fn()
    except ValueError as exc:
        assert str(exc) == code, (code, str(exc))
        return
    raise AssertionError('missing rejection: ' + code)


def main():
    with tempfile.TemporaryDirectory(prefix='mino-sheet-output-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup  # noqa: F401
        from mino_nexus.core.database import engine, ensure_db, session_scope
        ensure_db()
        assert Path(engine.url.database).resolve().parent == Path(root).resolve()
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from mino_nexus.api.deps import current_session
        from mino_nexus.api.rAssistant import router, SheetWritebackBody
        from mino_nexus.assistant.agent_workflow import operate as workflow
        from mino_nexus.assistant.agent_task_runtime import current
        from mino_nexus.assistant.workflow_sheet_binding import operate, resolve_output, get_binding
        from mino_nexus.assistant.workflow_sheet_writeback import _candidate_row, receipt_identity
        from mino_nexus.casework.case_sources import resolve_successful_read
        from mino_nexus.contract.agent_task_policy import requires_task
        from mino_nexus.contract.quality import digest
        from mino_nexus.models.agent_task import AgentTask
        from mino_nexus.models.agent_workflow import AgentWorkflow
        from mino_nexus.models.case_source import CaseSource, CaseSourceRead, CaseSourceRow
        from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
        from mino_nexus.models.project import Project
        from mino_nexus.models.auth import User
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.models.workflow_sheet_writeback import WorkflowSheetWriteback
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.platform.llm.repo import list_assistant_tools

        AT = '2026-12-02T00:00:00Z'
        units = [f'TEAM-SPACE-{i:03}' for i in range(233)]
        cfg = {'node_id': 'node', 'spreadsheet_token': 'book', 'sheet_id': 'HawW12',
               'range': 'A1:I234', 'header_rows': 1, 'columns': {
                   'external_case_no': 0, 'precondition': 1, 'steps_raw': 2, 'expected_raw': 3},
               'result_column': 'I', 'result_header': '自测结果'}
        with session_scope() as db:
            db.add(User(user_id='owner', username='fixture-owner', password_hash='fixture'))
            db.add(Project(id='p', name='offline', created_by='owner'))
            for sid, kind, config in [('input', 'file', {'node_id': 'node', 'path': '/fixture.csv'}),
                                      ('output', 'sheets', cfg)]:
                hash_ = digest(sid)
                read_id = sid + '-read'
                db.add(CaseSource(source_id=sid, project_id='p', owner_user_id='owner',
                                  requirement_id='REQ-' + sid, kind=kind, generation=1,
                                  configuration=config, content_digest=hash_))
                db.add(CaseSourceRead(read_id=read_id, source_id=sid, generation=1, status='succeeded', created_at=AT,
                       receipt={'source_id': sid, 'read_id': read_id, 'complete': True, 'generation': 1,
                                'content_hash': hash_, 'units': units}))
                db.add(CaseSourceSnapshot(read_id=read_id, source_id=sid, project_id='p', generation=1,
                    content_hash=hash_, created_at=AT, configuration=config,
                    rows=[{'number': u, 'position': {'row': i + 2, 'sheet_id': 'HawW12' if kind == 'sheets' else ''},
                           'fields': {'precondition': 'P', 'steps_raw': 'S-' + u, 'expected_raw': 'E'}}
                          for i, u in enumerate(units)]))
                for u in units:
                    db.add(CaseSourceRow(source_id=sid, external_case_no=u, case_id=sid + u, content_digest=hash_))
        with execution_user('owner'):
            workflow('owner', 'w', 'init', {'source_read_id': 'input-read', 'project_id': 'p', 'scope': 'REQ-input',
                'target_matrix': [{'app_id': 'app', 'platform': 'web', 'environment': 'cn',
                                   'surface': 'web', 'build': '', 'case_ids': units}]})
            with session_scope() as db:
                row = db.get(AgentWorkflow, ('owner', 'w'))
                before = deepcopy(row.state)
                original_revision = row.revision
                db.add(AgentTask(owner_user_id='owner', task_id='t', project_id='p', updated_at=AT,
                    state={'source': 'external_agent', 'status': 'running', 'links': [
                        {'kind': 'workflow', 'id': 'w', 'project_id': 'p', 'relation': 'scope'}]}))
            args = {'task_id': 't', 'output_read_id': 'output-read'}
            preview = lambda: operate('owner', 'w', args)
            proof = preview()
            assert proof['case_count'] == 233 and proof['read_only'] is True
            assert proof['input_read_id'] == 'input-read' and proof['output_read_id'] == 'output-read'
            with session_scope() as db:
                assert db.get(AgentWorkflow, ('owner', 'w')).state == before
                assert db.get(AgentWorkflow, ('owner', 'w')).revision == original_revision
                assert db.query(WorkflowSheetWriteback).count() == 0
            assert preview()['proof_hash'] == proof['proof_hash']
            assert requires_task('agent_workflow_sheet_output_bind')
            assert not requires_task('agent_workflow_sheet_output_preview')
            specs = {s['id']: s for s in list_assistant_tools()}
            assert specs['agent.workflow.sheet.output.bind']['risk'] == 'write'
            assert specs['agent.workflow.sheet.output.preview']['risk'] == 'read'
            token = current.set(('owner', 'wrong-task'))
            try:
                expect(preview, 'sheet_output_task_binding_mismatch')
            finally:
                current.reset(token)

            def edit(model, key, field, value):
                with session_scope() as db:
                    row = db.get(model, key)
                    old = deepcopy(getattr(row, field))
                    setattr(row, field, deepcopy(value))
                    return old

            def bad_rows(change, code):
                with session_scope() as db:
                    old = deepcopy(db.get(CaseSourceSnapshot, 'output-read').rows)
                changed = deepcopy(old)
                change(changed)
                edit(CaseSourceSnapshot, 'output-read', 'rows', changed)
                expect(preview, code)
                edit(CaseSourceSnapshot, 'output-read', 'rows', old)

            bad_rows(lambda r: r[0]['fields'].update(expected_raw='different'), 'sheet_output_case_text_mismatch')
            bad_rows(lambda r: r.append(deepcopy(r[0])), 'sheet_output_snapshot_invalid')
            bad_rows(lambda r: r[0]['position'].update(row=r[1]['position']['row']), 'sheet_output_positions_invalid')
            def swap(r):
                r[0]['position']['row'], r[1]['position']['row'] = r[1]['position']['row'], r[0]['position']['row']
            bad_rows(swap, 'sheet_output_case_order_mismatch')
            bad_rows(lambda r: r[-1]['position'].update(sheet_id='different'), 'sheet_output_positions_invalid')
            def bad_config(change, code):
                with session_scope() as db:
                    original_cfg = deepcopy(db.get(CaseSource, 'output').configuration)
                altered = deepcopy(original_cfg)
                change(altered)
                edit(CaseSource, 'output', 'configuration', altered)
                edit(CaseSourceSnapshot, 'output-read', 'configuration', altered)
                expect(preview, code)
                edit(CaseSource, 'output', 'configuration', original_cfg)
                edit(CaseSourceSnapshot, 'output-read', 'configuration', original_cfg)
            bad_config(lambda c: c.pop('result_header'), 'sheet_output_configuration_unpinned')
            bad_config(lambda c: c.update(result_column='A'), 'sheet_output_result_column_invalid')
            bad_config(lambda c: c.update(header_rows=0), 'sheet_output_configuration_invalid')
            bad_config(lambda c: c.update(range='A1:I233'), 'sheet_output_positions_invalid')
            old = edit(CaseSourceRead, 'output-read', 'status', 'failed')
            expect(preview, 'source_read_not_current_success')
            edit(CaseSourceRead, 'output-read', 'status', old)
            old = edit(CaseSource, 'output', 'generation', 2)
            expect(preview, 'source_read_not_current_success')
            edit(CaseSource, 'output', 'generation', old)
            old = edit(CaseSource, 'output', 'owner_user_id', 'other')
            expect(preview, 'source_read_scope_mismatch')
            edit(CaseSource, 'output', 'owner_user_id', old)
            old = edit(CaseSource, 'output', 'project_id', 'other')
            expect(preview, 'project_missing')
            edit(CaseSource, 'output', 'project_id', old)
            old = edit(AgentTask, ('owner', 't'), 'state', {'source': 'external_agent', 'status': 'running',
                       'links': [{'kind': 'workflow', 'id': 'w', 'relation': 'reference'}]})
            expect(preview, 'sheet_output_workflow_scope_required')
            edit(AgentTask, ('owner', 't'), 'state', old)
            for attempt, code in [({'attempt_id': 'a', 'unit': units[0]}, 'sheet_output_attempt_in_progress'),
                                  ({'attempt_id': 'a', 'unit': units[0], 'outcome': 'blocked',
                                    'write_outcome': 'unknown'}, 'sheet_output_unknown_write')]:
                old = edit(AgentWorkflow, ('owner', 'w'), 'state', {**before, 'attempts': [attempt]})
                expect(preview, code)
                edit(AgentWorkflow, ('owner', 'w'), 'state', old)
            old = edit(AgentWorkflow, ('owner', 'w'), 'state', {**before, 'task_contexts': {'run': {}}})
            expect(preview, 'sheet_output_execution_state_unavailable')
            with session_scope() as db:
                db.add(AppRegressionRun(run_id='run', owner_user_id='owner', status='running',
                    payload={'run_id': 'run', 'project_id': 'p', 'status': 'running', 'cases': []}))
            expect(preview, 'sheet_output_execution_in_progress')
            edit(AppRegressionRun, 'run', 'payload', {'run_id': 'run', 'project_id': 'p', 'status': 'cancelled',
                                                    'resource_isolated': True, 'cases': []})
            expect(preview, 'sheet_output_unknown_write')
            edit(AgentWorkflow, ('owner', 'w'), 'state', old)
            with session_scope() as db:
                db.add(WorkflowSheetWriteback(id='unknown', owner_user_id='owner', workflow_id='w',
                           case_id=units[0], slot='s', status='unknown', binding={}, updated_at=AT))
            expect(preview, 'sheet_output_unknown_writeback')
            with session_scope() as db:
                db.delete(db.get(WorkflowSheetWriteback, 'unknown'))
            request = {**args, 'event_id': 'bind-output', 'expected_revision': proof['expected_revision'],
                       'proof_hash': proof['proof_hash'], 'confirm_equivalent_output': True}
            expect(lambda: operate('owner', 'w', {**request, 'confirm_equivalent_output': False}, commit=True),
                   'sheet_output_confirmation_required')
            expect(lambda: operate('owner', 'w', {**request, 'expected_revision': original_revision + 1}, commit=True),
                   'sheet_output_revision_conflict')
            expect(lambda: operate('owner', 'w', {**request, 'proof_hash': 'f' * 64}, commit=True),
                   'sheet_output_proof_conflict')
            with session_scope() as db:
                assert db.get(AgentWorkflow, ('owner', 'w')).state == before
            # A snapshot changed after preview but with identical canonical content invalidates the proof.
            with session_scope() as db:
                original_rows = deepcopy(db.get(CaseSourceSnapshot, 'output-read').rows)
            changed = deepcopy(original_rows)
            changed[0]['fields']['title'] = 'changed version'
            edit(CaseSourceSnapshot, 'output-read', 'rows', changed)
            expect(lambda: operate('owner', 'w', request, commit=True), 'sheet_output_proof_conflict')
            edit(CaseSourceSnapshot, 'output-read', 'rows', original_rows)

            app = FastAPI()
            app.include_router(router)
            app.dependency_overrides[current_session] = lambda: {'user_id': 'owner'}
            client = TestClient(app)
            url = '/assistant/workflows/w/sheet-output/'
            assert client.post(url + 'preview', json=args).status_code == 200
            assert client.post(url + 'bind', json={**request, 'expected_revision': True}).status_code == 422
            rejected = client.post(url + 'bind', json={**request, 'proof_hash': 'f' * 64})
            assert rejected.status_code == 409, rejected.text
            reply = client.post(url + 'bind', json=request)
            assert reply.status_code == 200, reply.text
            bound = reply.json()['data']
            assert not bound['idempotent'] and bound['revision'] == original_revision + 1
            repeat = operate('owner', 'w', request, commit=True)
            assert repeat['idempotent'] and repeat['revision'] == bound['revision']
            expect(lambda: operate('owner', 'w', {**request, 'proof_hash': 'f' * 64}, commit=True),
                   'sheet_output_event_conflict')
            expect(lambda: operate('owner', 'w', {**request, 'event_id': 'replacement'}, commit=True),
                   'sheet_output_binding_immutable')
            with session_scope() as db:
                state = deepcopy(db.get(AgentWorkflow, ('owner', 'w')).state)
                assert {k: v for k, v in state.items() if k != 'sheet_output_binding'} == before
                assert db.query(WorkflowSheetWriteback).count() == 0
                original = resolve_successful_read('input-read', 'owner', db=db)
                output = resolve_output(db, 'owner', state, original)
                assert output['read_id'] == 'output-read'
            # Exercise real projection and candidate building; no send/CLI/device action.
            workflow('owner', 'legacy', 'init', {'source_read_id': 'output-read', 'project_id': 'p',
                'scope': 'REQ-output', 'target_matrix': before['target_matrix']})
            legacy = workflow('owner', 'legacy', 'get', {'section': 'execution', 'case_order': 'source_desc',
                'expected_sheet_id': 'HawW12', 'expected_spreadsheet_token': 'book', 'limit': 1})
            assert legacy['source_read_id'] == legacy['output_source_read_id'] == 'output-read'
            assert legacy['items'][0]['case_id'] == units[-1]
            assert client.get('/assistant/workflows/w/sheet-output').json()['data']['binding']['event_id'] == 'bind-output'
            old = edit(AgentWorkflow, ('owner', 'w'), 'state', {**state, 'attempts': [{'attempt_id': 'active'}]})
            assert get_binding('owner', 'w')['binding']['proof_hash'] == request['proof_hash']
            expect(preview, 'sheet_output_attempt_in_progress')
            edit(AgentWorkflow, ('owner', 'w'), 'state', old)
            view = workflow('owner', 'w', 'get', {'section': 'execution', 'case_order': 'source_desc',
                            'expected_sheet_id': 'HawW12', 'expected_spreadsheet_token': 'book', 'limit': 1})
            assert view['source_read_id'] == 'input-read' and view['output_source_read_id'] == 'output-read'
            assert view['items'][0]['case_id'] == units[-1]
            assert view['items'][0]['source_position']['row'] == 234
            receipt = {'task_id': 'formal', 'receipt_id': 'sealed-receipt', 'finished_at': AT,
                       'status': 'passed', 'disposition': 'verified', 'judged': True,
                       'executed': True, 'evidence_bound': True}
            # Projection consumes sealed receipt output in production; this isolated adapter fixture
            # substitutes only the existing receipt reducer, never a business assertion or cloud result.
            from mino_nexus.assistant.workflow_execution_view import project
            from mino_nexus.contract.agent_workflow import summary
            closed_summary = summary(state)
            closed_summary['revision'] = bound['revision']
            closed_summary['coverage']['verification_missing'] = units[:-1]
            closed_summary['coverage']['next_actions'] = []
            with session_scope() as db, patch('mino_nexus.contract.workflow_results.receipt_index',
                                              return_value={units[-1]: [receipt]}):
                projected = project(state, closed_summary, owner='owner', db=db, args={
                    'section': 'execution', 'case_order': 'source_desc', 'writeback_case_id': units[-1], 'limit': 1})
            candidate = projected['writeback_candidates'][0]
            assert candidate['row'] == 234 and candidate['sheet_id'] == 'HawW12'
            assert candidate['result_binding'] == {'result_column': 'I', 'result_header': '自测结果'}
            body = SheetWritebackBody(app_id='app', environment='cn', surface='web', sheet_id='HawW12',
                                     spreadsheet_token='book', result_column='I', result_header='自测结果')
            with patch('mino_nexus.assistant.agent_workflow.operate', return_value=projected):
                candidate_row = _candidate_row('owner', 'w', units[-1], body)
            assert candidate_row['source_read_id'] == 'output-read'
            assert candidate_row['input_source_read_id'] == 'input-read'
            assert candidate_row['result_cell'] == 'I234'
            identity = receipt_identity('owner', 'w', units[-1], candidate_row['source_read_id'], candidate['receipt_set_hash'])
            assert identity != receipt_identity('owner', 'w', units[-1], 'input-read', candidate['receipt_set_hash'])
            edit(CaseSourceSnapshot, 'output-read', 'rows', changed)
            with session_scope() as db:
                expect(lambda: resolve_output(db, 'owner', state, original), 'sheet_output_binding_proof_changed')
            blocked = workflow('owner', 'w', 'get', {'section': 'execution', 'limit': 1})
            assert blocked['next_action']['reason_code'] == 'workflow_sheet_output_unverified'
            edit(CaseSourceSnapshot, 'output-read', 'rows', original_rows)
        print('PASS: 233-case equivalence, ownership/scope, immutable input/history, preview, transaction proof/revision,')
        print('      idempotence/conflicts, unknown/active guards, HTTP/schema/catalog, output projection and durable identity; no dispatch/write.')


if __name__ == '__main__':
    main()
