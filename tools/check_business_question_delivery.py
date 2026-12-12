#!/usr/bin/env python3
"""Disposable HTTP/pure-contract regression; no providers, devices or shared DB.

Run with python -B tools/check_business_question_delivery.py. SQLite opens are
restricted to TemporaryDirectory; socket network operations are rejected.
Synthetic sealed receipts are reduced by the production evidence contract.
"""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import socket
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OWNER = 'fixture-owner'
PROJECT = 'fixture-project'
AT = '2026-12-04T00:00:00+00:00'
checks = []
http_checks = 0
io_counts = {'sqlite_connections': 0, 'network_attempts': 0}


def check(label, condition):
    if not condition:
        raise AssertionError(label)
    checks.append(label)


def rejects(label, action, reason):
    try:
        action()
    except ValueError as exc:
        check(label, reason in str(exc))
    else:
        raise AssertionError(label + ': expected ' + reason)


def guard_io(base):
    def audit(event, args):
        if event == 'sqlite3.connect':
            path = args[0]
            if path != ':memory:' and not Path(path).resolve().is_relative_to(base):
                raise AssertionError('Shared database access rejected: ' + str(path))
            io_counts['sqlite_connections'] += 1
        if event == 'open' and isinstance(args[0], (str, bytes, os.PathLike)):
            path = Path(os.fsdecode(args[0])).resolve()
            if path.name.startswith('mino.db') and not path.is_relative_to(base):
                raise AssertionError('Shared database file access rejected: ' + str(path))
        if event in {'socket.connect', 'socket.bind', 'socket.sendto', 'socket.getaddrinfo'}:
            if event == 'socket.getaddrinfo' or getattr(args[0], 'family', None) in {socket.AF_INET, socket.AF_INET6}:
                io_counts['network_attempts'] += 1
                raise AssertionError('Network operation rejected: ' + event)
    sys.addaudithook(audit)


def pure_contracts():
    from hardening_fixture import receipt_state
    from mino_nexus.contract.agent_workflow import coverage, summary, transition, _business_attention
    from mino_nexus.contract.workflow_delivery import seal_report
    from mino_nexus.core.protocol import execution_digest as digest

    target = {'app_id': 'fixture-app', 'platform': 'android', 'environment': 'test', 'surface': '', 'build': ''}
    state = transition(None, 'init', 'pure', {'scope': 'Synthetic source', 'project_id': PROJECT,
        'source_read_id': 'fixture-read', 'source': {'kind': 'file', 'reference': 'offline'},
        'expected_units': ['C1', 'C2'], 'target_matrix': [{**target, 'case_ids': ['C1', 'C2']}]}, AT)[0]
    state['standards'] = {'case': {'profile_id': 'fixture-case', 'revision': 1},
                          'defect': {'profile_id': 'fixture-defect', 'revision': 1}}
    state['obligation_index'] = {u: [{'id': 'E1', 'source_ref': 'E1', 'text': 'READY is displayed'}] for u in state['expected_units']}
    complete = receipt_state(state, {'C1': 'pass', 'C2': 'pass'})
    check('positive sealed receipts close source', coverage(complete)['all_verified'])
    gap = {'question_id': 'q', 'agent_task_id': 't', 'status': 'open', 'affected_units': [], 'category': 'expectation'}
    for status in ('open', 'answered', 'acknowledged'):
        candidate = deepcopy(complete)
        candidate['business_gaps'] = {'t:q': {**gap, 'status': status}}
        before = deepcopy(candidate)
        cov, view = coverage(candidate), summary(candidate)
        check(status + ': real formal/atom counts survive', cov['formal_verified'] == cov['fully_judged'] == 2
              and cov['obligations']['counts']['pass'] == 2)
        check(status + ': business gap independently gates closure', cov['unresolved_business_gaps'] == 1
              and not cov['all_verified'] and not cov['testing_closed'] and view['delivery_blocked'])
        check(status + ': whole-source scope has no independent action', view['independent_units'] == []
              and view['attention']['preparation_units'] == [])
        action = (view['attention'].get('next_action') or {}).get('action')
        check(status + ': attention cannot dispatch', action == ('waiting_business_answer' if status == 'open' else 'verify_business_answer'))
        if status == 'open':
            check('global unanswered continuation really waits', view['attention']['all_waiting']
                  and view['continuation']['blocked'] and not view['continuation']['required'])
        check(status + ': projections never change canonical evidence', candidate == before)
        rejects(status + ': final rejected', lambda: seal_report(candidate, AT, final=True),
                'workflow_business_answer_verification_required')
        check(status + ': rejected seal is atomic', candidate == before)
        seal_report(candidate, AT)
        snapshot = candidate['reports'][-1]['snapshot']
        check(status + ': checkpoint archives business truth', snapshot['standards'] == before['standards']
              and snapshot['business_gaps'] == before['business_gaps'] and snapshot['native_writes'] == {})

    independent = deepcopy(state)
    independent['business_gaps'] = {'t:q': {**gap, 'affected_units': ['C1'], 'blocks_task': False}}
    view = summary(independent)
    check('scoped unanswered advances independent C2', view['attention']['current_case_id'] == 'C2'
          and view['independent_units'] == ['C2'] and view['continuation']['required']
          and view['continuation']['next_units'] == ['C2'])
    before = deepcopy(independent)
    reverse = {**independent, 'source_order': ['C2', 'C1']}
    check('attention honors caller ordering', _business_attention(reverse, coverage(reverse))['source_order'] == ['C2', 'C1'])
    check('shared attention helper is read-only', independent == before)
    independent['business_gaps']['t:q']['blocks_task'] = True
    check('blocks_task expands an explicit subset to whole task', summary(independent)['attention']['all_waiting'])
    strict = deepcopy(independent)
    strict['execution_policy']['blocked_policy'] = 'strict_wait'
    strict_view = summary(strict)
    check('strict whole-task gap cannot spin continuation', strict_view['attention']['all_waiting']
          and strict_view['continuation']['blocked'] and not strict_view['continuation']['required'])

    safety = deepcopy(independent)
    safety['attempts'] = [{'attempt_id': 'uncertain', 'unit': 'C1', 'stage': 'preparation', 'action': 'fixture write',
        'writes': True, 'task_id': 'original-task', 'outcome': 'blocked', 'write_outcome': 'unknown',
        'disposition': '', 'blocker': '', 'note': '', 'evidence': [], 'started_at': AT, 'finished_at': AT}]
    safety_view = summary(safety)
    check('unknown original write has attention priority', safety_view['attention']['current_case_id'] == 'C1'
          and safety_view['attention']['next_action']['action'] == 'reconcile_original_attempt')
    check('unknown write and task identity retained', safety_view['unresolved_writes'][0]['task_id'] == 'original-task'
          and safety['attempts'][0]['write_outcome'] == 'unknown')
    draft = deepcopy(state)
    draft.update(expected_units=[], units=[], source_read_id='', business_gaps={'t:q': gap})
    check('unscoped source question waits with zero cases', summary(draft)['attention']['all_waiting'])

    plan_state = deepcopy(complete)
    part = {'part_id': 'suite', 'title': 'Synthetic suite', 'kind': 'case_suite', 'priority': 1,
            'target': target, 'depends_on': [], 'manifest_hash': 'm', 'script_commit': 'a' * 40,
            'dataset_ref': 'fixture', 'rows': [{'id': u, 'case_id': u, 'inputs': {}, 'inputs_hash': digest({})} for u in ('C1', 'C2')]}
    plan_state['testing_plan'] = {'plan_hash': 'plan', 'source_read_id': 'fixture-read', 'ordering': 'strict',
        'parts': [part], 'scopes': [{'target': target, 'cases': [{'case_id': u, 'status': 'applicable'} for u in ('C1', 'C2')]}]}
    plan_state['task_contexts']['full'] = {'sequence': 3, 'plan_part_id': 'suite', 'plan_hash': 'plan',
                                         'full_manifest': True, 'manifest_hash': 'm', 'admitted_at': AT}
    plan_state['testing_run_receipts'] = {'full': [{**deepcopy(r), 'inputs_hash': digest({})}
        for rows in plan_state['execution_receipts'].values() for r in rows]}
    check('positive frozen suite closes', coverage(plan_state)['testing_closed'])
    for status in ('open', 'answered', 'acknowledged'):
        candidate = deepcopy(plan_state)
        candidate['business_gaps'] = {'t:q': {**gap, 'status': status}}
        cov = coverage(candidate)
        check(status + ': frozen suite counts stay real', cov['formal_verified'] == 2
              and cov['testing_plan']['passed'] == cov['testing_plan']['judged'] == 2
              and cov['testing_plan']['parts'][0]['passed'] == 2)
        check(status + ': frozen suite completion booleans gated', not cov['testing_closed']
              and not cov['all_verified'] and not cov['requirement_all_verified']
              and not cov['cumulative_all_verified'] and not cov['testing_plan']['all_verified'])

    finished, allowed = transition(state, 'start', 'pure', {'attempt_id': 'formal', 'unit': 'C1',
        'stage': 'verification', 'action': 'Inspect original fixture receipt', 'evidence': ['fixture:admission']}, AT)
    check('fixture verification attempt admitted', allowed['allowed'])
    finished = receipt_state(finished, {'C1': 'pass', 'C2': 'pass'})
    finished['business_gaps'] = {'t:q': gap}
    finished, result = transition(finished, 'finish', 'pure', {'attempt_id': 'formal', 'outcome': 'complete',
        'task_id': 'receipt-C1', 'disposition': 'verified', 'evidence': ['fixture:sealed-receipt']}, AT)
    check('in-flight finish with new gap only creates checkpoint', result['coverage']['formal_verified'] == 2
          and not result['requires_report_delivery'] and not finished['reports'][-1]['final'])
    finished['business_gaps']['t:q']['status'] = 'resolved'
    seal_report(finished, AT, final=True)
    frozen = deepcopy(finished['reports'][-1])
    finished['business_gaps']['t:q'] = gap
    check('new gap reopens continuation after old final', not summary(finished)['continuation']['terminal'])
    check('old final remains immutable', finished['reports'][-1] == frozen)

    native = deepcopy(complete)
    native['native_writes'] = {'original': {'request_id': 'original', 'status': 'unknown', 'case_id': 'C1'}}
    rejects('native unknown rejects final', lambda: seal_report(native, AT, final=True), 'native_write_original_reconciliation_required')
    check('native unknown never falsifies formal counts', coverage(native)['formal_verified'] == 2)
    native['native_writes']['readback'] = {'request_id': 'readback', 'status': 'verified', 'case_id': 'C1', 'reconciles_request_id': 'original'}
    seal_report(native, AT, final=True)
    check('native reconciliation archives history not replay', native['reports'][-1]['snapshot']['native_writes'] == native['native_writes']
          and native['native_writes']['original']['status'] == 'unknown')


def http_contracts(base):
    global http_checks
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import mino_nexus.models
    from mino_nexus.api import rAgentTasks, rAssistant, rQuality
    from mino_nexus.api.deps import current_session, project_maintainer
    from mino_nexus.assistant import agent_tasks
    from mino_nexus.core import database as db
    from mino_nexus.core.protocol import execution_digest as digest
    from mino_nexus.models.auth import User
    from mino_nexus.models.project import Project, App
    from mino_nexus.models.agent_workflow import AgentWorkflow, WorkflowReport
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.workflow_sheet_writeback import WorkflowSheetWriteback
    from mino_nexus.platform.identity import execution_user
    from hardening_fixture import task as sealed_task

    check('database root is disposable before schema creation', db.DB_PATH.resolve().is_relative_to(base))
    db.register_bootstrap(lambda: None)
    db.ensure_db()
    with db.session_scope() as session:
        session.add_all([User(user_id=OWNER, username='Fixture'), Project(id=PROJECT, name='Fixture', created_by=OWNER),
                        App(id='fixture-app', name='Fixture App', project_id=PROJECT, platforms='android')])
    app = FastAPI()
    app.include_router(rAgentTasks.router, prefix='/assistant')
    app.include_router(rAssistant.router)
    app.include_router(rQuality.router)
    app.dependency_overrides[current_session] = lambda: {'user_id': OWNER}
    app.dependency_overrides[project_maintainer] = lambda: {'user_id': OWNER}

    with TestClient(app) as client:
        def call(method, path, body=None, status=200):
            global http_checks
            with execution_user(OWNER):
                response = client.request(method, path, json=body) if body is not None else client.request(method, path)
            if response.status_code != status:
                raise AssertionError((method, path, response.status_code, response.text))
            http_checks += 1
            value = response.json()
            return value.get('data', value)

        quality = '/project/' + PROJECT + '/quality'
        table = [['id', 'title', 'pre', 'steps', 'expected'], *[[u, u, 'P1: Application is ready',
                  'S1: Open the application', 'E1: READY is displayed'] for u in ('C1', 'C2')]]
        read = call('POST', quality + '/external/sources', {'request_id': 'source', 'provider': 'lark',
            'source_ref': 'https://example.invalid/sheet', 'source_revision': 'fixture-r1', 'content_hash': digest(table),
            'completeness': 'complete', 'expected_units': ['C1', 'C2'], 'table': table, 'header_rows': 1,
            'columns': {'external_case_no': 0, 'name': 1, 'precondition': 2, 'steps_raw': 3, 'expected_raw': 4},
            'app_id': 'fixture-app', 'platform': 'android'})['receipt']['read_id']
        wf = '/assistant/workflows/http'
        call('POST', wf + '/init', {'scope': 'Synthetic source', 'source_read_id': read,
            'target_matrix': [{'app_id': 'fixture-app', 'platform': 'android', 'environment': 'test',
                               'surface': '', 'build': '', 'case_ids': ['C1', 'C2']}]})
        task_path = '/assistant/agent-tasks/http'
        call('POST', task_path + '/start', {'title': 'Synthetic task', 'project_id': PROJECT})
        call('POST', task_path + '/link', {'kind': 'workflow', 'reference': 'http', 'event_id': 'link'})

        def load_state():
            with db.session_scope() as session:
                return deepcopy(session.get(AgentWorkflow, (OWNER, 'http')).state)

        def tool_result(tag, expected, ok=True):
            agent_tasks.tool_begin(OWNER, 'http', tag, 'fixture.read', 'Read fixture')
            agent_tasks.tool_end(OWNER, 'http', tag, 'fixture.read', ok, 1)
            value = call('GET', task_path)
            check(tag + ': tool return preserves question scope', value['reported_status'] == expected)
            before = value['revision']
            agent_tasks.tool_end(OWNER, 'http', tag, 'fixture.read', ok, 1)
            check(tag + ': repeated receipt is idempotent', call('GET', task_path)['revision'] == before)
            return value

        question = {'question_id': 'scoped', 'event_id': 'scoped', 'question': 'Which expected state applies?',
            'missing': 'Expected product state', 'category': 'expectation', 'workflow_id': 'http',
            'affected_units': ['C1'], 'blocks_task': False, 'independent_actions': ['Continue C2']}
        call('POST', task_path + '/question', question)
        tool_result('open', 'running')
        check('HTTP attention skips only scoped case', call('GET', wf)['attention']['current_case_id'] == 'C2')
        call('POST', task_path + '/answer', {'event_id': 'answer', 'question_id': 'scoped', 'answer': 'READY'})
        tool_result('answered', 'running', ok=False)
        call('POST', task_path + '/acknowledge', {'event_id': 'ack', 'question_id': 'scoped'})
        tool_result('acknowledged', 'running')
        call('POST', task_path + '/verify_answer', {'event_id': 'reject', 'question_id': 'scoped', 'accepted': False,
            'summary': 'Synthetic rejection', 'evidence': ['fixture:negative-readback']})
        tool_result('rejected', 'running')
        call('POST', task_path + '/answer', {'event_id': 'answer-corrected', 'question_id': 'scoped', 'answer': 'READY'})
        call('POST', task_path + '/acknowledge', {'event_id': 'ack-corrected', 'question_id': 'scoped'})
        call('POST', task_path + '/verify_answer', {'event_id': 'verified', 'question_id': 'scoped', 'accepted': True,
            'summary': 'Synthetic positive readback', 'evidence': ['fixture:positive-readback']})
        tool_result('resolved', 'running')
        whole = {**question, 'question_id': 'whole', 'event_id': 'whole', 'question': 'Which whole-task state applies?',
                 'affected_units': [], 'blocks_task': True}
        call('POST', task_path + '/question', whole)
        tool_result('whole-open', 'waiting_user')
        call('POST', task_path + '/answer', {'event_id': 'whole-answer', 'question_id': 'whole', 'answer': 'READY'})
        tool_result('whole-answered', 'waiting_user')
        call('POST', task_path + '/acknowledge', {'event_id': 'whole-ack', 'question_id': 'whole'})
        tool_result('whole-acknowledged', 'waiting_user')
        paused_task = call('POST', task_path + '/event', {'event_id': 'pause', 'status': 'paused', 'summary': 'Pause fixture'})
        agent_tasks.tool_begin(OWNER, 'http', 'paused-read', 'fixture.read', 'Read fixture', allow_paused=True)
        agent_tasks.tool_end(OWNER, 'http', 'paused-read', 'fixture.read', True, 1)
        check('paused task stays paused across receipt', call('GET', task_path)['reported_status'] == 'paused')
        call('POST', task_path + '/event', {'event_id': 'late-progress', 'status': 'running', 'summary': 'Late progress fixture'})
        check('late progress without expected_revision keeps pause', call('GET', task_path)['reported_status'] == 'paused')
        current_rev = call('GET', task_path)['revision']
        call('POST', task_path + '/resume', {'event_id': 'resume', 'status': 'running', 'expected_revision': current_rev, 'summary': 'Resume fixture'})
        agent_tasks.tool_begin(OWNER, 'http', 'one', 'fixture.read', 'One')
        agent_tasks.tool_begin(OWNER, 'http', 'two', 'fixture.read', 'Two')
        agent_tasks.tool_end(OWNER, 'http', 'one', 'fixture.read', True, 1)
        check('other in-flight tool keeps waiting_tool', call('GET', task_path)['reported_status'] == 'waiting_tool')
        agent_tasks.tool_end(OWNER, 'http', 'two', 'fixture.read', True, 1)
        check('last tool returns to real whole-task blocker', call('GET', task_path)['reported_status'] == 'waiting_user')
        call('POST', task_path + '/verify_answer', {'event_id': 'whole-verified', 'question_id': 'whole', 'accepted': True,
            'summary': 'Synthetic global readback', 'evidence': ['fixture:global-readback']})

        state = load_state()
        documents = []
        for unit in ('C1', 'C2'):
            doc = sealed_task('http-' + unit, case_id=unit)
            doc.update(owner_user_id=OWNER, project_id=PROJECT)
            doc['workflow_binding'] = {'workflow_id': 'http', 'source_read_id': read, 'source_content_hash': state['source']['content_hash']}
            case = doc['cases'][0]
            contract = case['execution_contract']
            contract.update(doc['workflow_binding'])
            case['contract_hash'] = case['execution_evidence']['contract_hash'] = digest(contract)
            case['test_report']['context']['contract_hash'] = digest(contract)
            documents.append(doc)
        with db.session_scope() as session:
            row = session.get(AgentWorkflow, (OWNER, 'http'))
            current = deepcopy(row.state)
            for index, doc in enumerate(documents, 1):
                case = doc['cases'][0]
                contract = case['execution_contract']
                current.setdefault('task_contexts', {})[doc['run_id']] = {'sequence': index, 'admitted_at': AT,
                    'executions': [{'unit': case['case_id'], 'sn': case['sn'], 'target_id': case['execution_target_id'],
                                    'target': contract['target'], 'contract_hash': digest(contract), 'script_commit': 'a' * 40}]}
                running = deepcopy(doc)
                running['status'] = 'running'
                running['cases'][0].update(status='running', sealed=False, finished_at='')
                session.add(AppRegressionRun(run_id=doc['run_id'], owner_user_id=OWNER, payload=running, status='running'))
            row.state = current
        late = {**question, 'question_id': 'late', 'event_id': 'late', 'question': 'New gap while formally running?'}
        call('POST', task_path + '/question', late)
        tool_result('late-open', 'running')
        with db.session_scope() as session:
            for doc in documents:
                row = session.get(AppRegressionRun, doc['run_id'])
                row.payload, row.status = deepcopy(doc), 'done'
        view = call('GET', wf)
        check('HTTP sealed completion preserves formal count despite late gap', view['coverage']['formal_verified'] == 2
              and not view['coverage']['all_verified'] and not view['coverage']['testing_closed'])
        validation = call('GET', task_path)['supervision']['validation'][0]
        check('HTTP supervision preserves real passed count: ' + str(validation), validation['passed'] == 2)
        check('HTTP supervision business_gaps is unresolved integer count', type(validation['business_gaps']) is int and validation['business_gaps'] == 1)
        check('HTTP supervision delivery_blocked is explicit boolean', type(validation['delivery_blocked']) is bool and validation['delivery_blocked'])
        error = call('POST', wf + '/report', {'final': True}, status=422)
        check('HTTP final explicitly rejects late business gap', error['detail'] == 'workflow_business_answer_verification_required')
        stage = call('POST', wf + '/report', {'final': False})
        with db.session_scope() as session:
            report = session.get(WorkflowReport, (OWNER, 'http', stage['report_id']))
            checkpoint = deepcopy(report.snapshot)
        check('HTTP checkpoint freezes standards and gaps and native ledger', checkpoint['standards'] == load_state()['standards']
              and checkpoint['business_gaps']['http:late']['status'] == 'open' and checkpoint['native_writes'] == {})
        for operation, args in [('answer', {'answer': 'READY'}), ('acknowledge', {})]:
            call('POST', task_path + '/' + operation, {'event_id': 'late-' + operation, 'question_id': 'late', **args})
            view = call('GET', wf)
            check('late ' + operation + ': neither answering nor reading clears gap', view['coverage']['formal_verified'] == 2
                  and view['coverage']['unresolved_business_gaps'] == 1 and view['delivery_blocked'])
        call('POST', task_path + '/verify_answer', {'event_id': 'late-verified', 'question_id': 'late', 'accepted': True,
            'summary': 'Synthetic current conditions verified', 'evidence': ['fixture:late-readback']})
        final = call('POST', wf + '/report', {'final': True})
        check('HTTP verified answer allows final without rerunning', final['coverage']['formal_verified'] == 2
              and final['coverage']['all_verified'] and not final['delivery_blocked'])
        with db.session_scope() as session:
            report = session.get(WorkflowReport, (OWNER, 'http', final['report_id']))
            snapshot = deepcopy(report.snapshot)
            original = session.get(WorkflowReport, (OWNER, 'http', stage['report_id']))
            check('HTTP old checkpoint remains byte-for-byte immutable', original.snapshot == checkpoint)
        check('HTTP final archives resolved gaps and frozen standards', snapshot['business_gaps']['http:late']['status'] == 'resolved'
              and snapshot['standards'] == checkpoint['standards'] and snapshot['native_writes'] == {})
        check('HTTP final UI counters clear only gap gate', (validation := call('GET', task_path)['supervision']['validation'][0])['passed'] == 2
              and validation['business_gaps'] == 0 and not validation['delivery_blocked'])
        candidates = call('GET', wf + '?section=execution')['writeback_candidates']
        for number, status in enumerate(('unknown', 'writing'), 1):
            unit = 'C' + str(number)
            candidate = next(c for c in candidates if c['case_id'] == unit)
            original_id = 'legacy-' + status
            binding = {'project_id': PROJECT, 'case_id': unit, 'source_read_id': read, 'receipt_set_hash': candidate['receipt_set_hash'],
                       'verdict': candidate['verdict'], 'result_cell': 'F' + str(number + 1), 'text': 'PASS'}
            with db.session_scope() as session:
                session.add(WorkflowSheetWriteback(id=original_id, slot=original_id, owner_user_id=OWNER,
                    workflow_id='http', case_id=unit, status=status, binding=binding, updated_at=AT))
            # The first read is the task closeout itself, before any workflow
            # read has persisted the historical unknown sentinel.
            error = call('POST', task_path + '/event', {'event_id': original_id + '-complete', 'status': 'completed',
                'summary': 'Synthetic closeout'}, status=409)
            check(status + ': old final cannot bypass task closeout', 'Unfinished workflow' in error['detail'])
            error = call('POST', wf + '/report', {'final': True}, status=422)
            check(status + ': historical uncertainty blocks final', error['detail'] == 'native_write_original_reconciliation_required')
            validation = call('GET', task_path)['supervision']['validation'][0]
            check(status + ': historical uncertainty preserves business result', validation['passed'] == 2
                  and validation['business_gaps'] == 0 and validation['delivery_blocked'])
            legacy = call('GET', quality + '/external/receipts/' + original_id)['receipt']
            args = {key: legacy[key] for key in ('workflow_id', 'case_id', 'provider', 'source_ref', 'receipt_set_hash',
                'verdict', 'operation', 'write_reference', 'expected_hash', 'reconciles_request_id')}
            args.update(request_id=original_id + '-readback', status='verified', actual_hash=legacy['expected_hash'],
                        readback_reference='fixture:original-cell-readback')
            call('POST', quality + '/external/writes', args)
            final_native = call('POST', wf + '/report', {'final': True})
            check(status + ': verified native reconciliation removes final blocker', not final_native['delivery_blocked'])
            with db.session_scope() as session:
                report = session.get(WorkflowReport, (OWNER, 'http', final_native['report_id']))
                writes = report.snapshot['native_writes']
                check(status + ': final preserves original plus reconciliation', writes[original_id]['status'] == 'unknown'
                      and writes[original_id + '-readback']['reconciles_request_id'] == original_id
                      and session.get(WorkflowSheetWriteback, original_id).status == status)
            validation = call('GET', task_path)['supervision']['validation'][0]
            check(status + ': UI blocker clears without losing formal count', validation['passed'] == 2
                  and not validation['delivery_blocked'])
    db.engine.dispose()


def main():
    with tempfile.TemporaryDirectory(prefix='mino-business-question-delivery-') as directory:
        base = Path(directory).resolve()
        os.environ['MINO_NEXUS_DATA_DIR'] = str(base / 'prod')
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = str(base / 'dev')
        guard_io(base)
        pure_contracts()
        http_contracts(base)
        check('no network was attempted', io_counts['network_attempts'] == 0)
    print(json.dumps({'status': 'passed', 'contract_checks': len(checks), 'http_checks': http_checks,
                      'io': io_counts, 'temporary_data_removed': not base.exists(),
                      'shared_business_database': 'not_accessed', 'pytest': 'not_run', 'business_testing': 'not_run'}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
