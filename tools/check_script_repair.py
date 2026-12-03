#!/usr/bin/env python3
"""Offline workflow repair contracts and synthetic receipts; no business QA."""
from copy import deepcopy
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hardening_fixture import receipt_state, task


def check_http_repair(root, original, repair, check):
    """Exercise real HTTP gates and SQL projections over disposable synthetic runs."""
    from unittest.mock import patch
    import mino_nexus.startup
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from mino_nexus.api.deps import current_session
    from mino_nexus.api.rAgentTasks import router as task_router
    from mino_nexus.api.rAssistant import router as workflow_router
    from mino_nexus.assistant import agent_tasks
    from mino_nexus.casework.run_store import _run_row
    from mino_nexus.contract.agent_workflow import coverage
    from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
    from mino_nexus.models.agent_task import AgentTask
    from mino_nexus.models.agent_workflow import AgentWorkflow, WorkflowReport
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.project import Project
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.assistant.workflow_work_package import build
    from mino_nexus.contract.quality import digest
    from mino_nexus.contract.workflow_results import conclusion

    owner, wid, tid = 'fixture-owner', original['workflow_id'], 'repair-http-task'
    check('HTTP fixture database is disposable', DB_PATH.resolve().parent == Path(root).resolve())
    ensure_db()
    app = FastAPI()
    app.include_router(task_router, prefix='/assistant')
    app.include_router(workflow_router)
    app.dependency_overrides[current_session] = lambda: {'user_id': owner}
    # Only presentation configuration is stubbed; auth uses a fixture session.
    with patch('mino_nexus.assistant.assistant_reports.configuration',
               return_value={'effective_url': 'https://fixture.invalid', 'source': 'fixture'}):
        agent_tasks.create(owner, tid, 'Disposable repair integration', scope=original['scope'],
                           environment='test', intent='execute_only',
                           activity_plan=['preparation', 'verification', 'report'])
        with session_scope() as db:
            db.add(Project(id=original['project_id'], name='Disposable repair project', created_by=owner))
            db.add(AgentWorkflow(owner_user_id=owner, workflow_id=wid, state=deepcopy(original),
                                 revision=0, updated_at=agent_tasks.now()))
            row = db.get(AgentTask, (owner, tid))
            row.state = {**row.state, 'links': [{'kind': 'workflow', 'id': wid, 'relation': 'scope'}]}
            for unit in original['expected_units']:
                run = task('receipt-' + unit, case_id=unit)
                # Exact admitted fixture IDs/contracts, not patched reducer results.
                check('HTTP fixture admission matches ' + unit,
                      run['cases'][0]['contract_hash'] ==
                      original['task_contexts'][run['run_id']]['executions'][0]['contract_hash'])
                db.add(_run_row(run))
        with TestClient(app) as client:
            def post(path, body, status=200):
                response = client.post(path, json=body)
                check('HTTP ' + path + ' status ' + str(status), response.status_code == status)
                return response.json().get('data', {})

            path = '/assistant/workflows/' + wid
            old = client.get(path)
            check('HTTP production reducer recognizes persisted synthetic old PASS',
                  old.status_code == 200 and old.json()['data']['coverage']['all_verified'])
            post('/assistant/agent-tasks/' + tid + '/event',
                 {'event_id': 'before-correction', 'phase': 'authoring', 'summary': 'Inspect original script'}, 409)
            before = agent_tasks.get(owner, tid)
            correction = {'event_id': 'repair-mode', 'expected_revision': before['revision'],
                          'intent': 'full', 'activity_plan': ['authoring', 'preparation', 'verification', 'report'],
                          'summary': 'Restore original missing script without changing manual source'}
            corrected = post('/assistant/agent-tasks/' + tid + '/reconfigure', correction)
            check('HTTP task corrected to full authoring', corrected['intent'] == 'full'
                  and corrected['activity_plan'][0] == 'authoring')
            with session_scope() as db:
                state = db.get(AgentTask, (owner, tid)).state
                check('HTTP correction stores same-source recovery permission',
                      state['authoring_recovery'] == {wid: original['source_read_id']})
            authored = post('/assistant/agent-tasks/' + tid + '/event',
                            {'event_id': 'repair-authoring', 'phase': 'authoring', 'summary': 'Restore original C1'})
            check('HTTP same-source authoring phase allowed', authored['presentation']['phase'] == 'authoring')
            for value in (None, 'true', 1):
                post(path + '/start', {**repair, 'repair_script': value}, 422)
            for evidence in ([], [' ']):
                post(path + '/start', {**repair, 'evidence': evidence}, 422)
            post(path + '/start', {**repair, 'stage': 'analysis'}, 422)
            started = post(path + '/start', repair)
            check('HTTP completed workflow admits explicit repair', started['allowed'])
            retry = post(path + '/start', repair)
            check('HTTP repair start retry is idempotent', retry['reason'] == 'attempt_exists'
                  and retry['revision'] == started['revision'])
            post(path + '/start', {**repair, 'repair_script': False}, 422)
            finish = {'attempt_id': repair['attempt_id'], 'outcome': 'complete',
                      'evidence': ['fixture-script-restored']}
            completed = post(path + '/finish', finish)
            check('HTTP repair completion invalidates old formal coverage',
                  not completed['coverage']['all_verified'] and not completed['coverage']['testing_closed']
                  and completed['coverage']['script_rerun'] == ['C1'])
            retry = post(path + '/finish', finish)
            check('HTTP repair finish retry is idempotent', retry['revision'] == completed['revision'])
            live = client.get(path).json()['data']
            check('HTTP live receipt projection marks old PASS stale',
                  not live['coverage']['all_verified']
                  and all(not r['judged'] and r['script_repair_stale'] for r in live['execution_receipts']['C1']))
            check('HTTP current conclusion excludes repaired old PASS',
                  'C1' not in conclusion(live)['units']['verified'])
            post(path + '/report', {'final': True}, 422)
            with session_scope() as db:
                stored = db.get(AgentWorkflow, (owner, wid)).state
                for key in ('source', 'source_read_id', 'expected_units', 'task_contexts'):
                    check('HTTP repair preserves locked ' + key, stored[key] == original[key])
                check('HTTP repair invents no requirement impact', not stored.get('testing_impacts'))
                check('HTTP SQL projection still requires formal rerun', not coverage(stored)['all_verified'])
                source = {'read_id': stored['source_read_id'], 'case_sources': {}}
                for cid in stored['expected_units']:
                    text = task('receipt-' + cid, case_id=cid)['cases'][0]['execution_contract']['source_text']
                    source['case_sources'][cid] = {'text': text, 'text_hash': digest(text)}
                view = {'workflow_id': wid, 'case_order': 'locked', 'revision': completed['revision'],
                        'source_read_id': stored['source_read_id'],
                        'next_action': {'case_id': 'C1', 'target': stored['target_matrix'][0],
                                        'reason_code': 'script_rerun'}}
                snapshot = deepcopy(stored)
                with execution_user(owner):
                    for label, canonical in (('explicit canonical summary', live), ('fallback canonical summary', None)):
                        packet = build(stored, view, source=source, db=db, args={}, workflow_summary=canonical)
                        evidence = packet['evidence']
                        check('work package ' + label + ' exposes repair-stale judgment', bool(evidence)
                              and all(row['script_repair_stale'] and row['judged'] is False for row in evidence))
                        check('work package ' + label + ' retains historical receipt identity',
                              {row['receipt_id'] for row in evidence} ==
                              {row['receipt_id'] for row in stored['execution_receipts']['C1']})
                check('work package repair projection leaves stored PASS evidence untouched', stored == snapshot
                      and all(row['judged'] for row in stored['execution_receipts']['C1']))
                for report in original['reports']:
                    archived = db.get(WorkflowReport, (owner, wid, report['report_id']))
                    check('HTTP repair preserves historical report ' + report['report_id'],
                          archived is not None and archived.snapshot == report['snapshot'])
                for unit in original['expected_units']:
                    stored_run = db.get(AppRegressionRun, 'receipt-' + unit)
                    check('HTTP repair preserves original run evidence ' + unit,
                          stored_run.payload == task('receipt-' + unit, case_id=unit))
            app.dependency_overrides[current_session] = lambda: {'user_id': 'other-fixture-owner'}
            post(path + '/start', {**repair, 'attempt_id': 'foreign-repair'}, 404)
    print('PASS: disposable HTTP/SQL correction -> authoring permission -> repair start/finish -> stale formal coverage')


def main():
    checks = []

    def check(name, value):
        assert value, name
        checks.append(name)

    def reject(name, fn, message):
        try:
            fn()
        except ValueError as exc:
            check(name, message in str(exc))
        else:
            raise AssertionError(name)

    with tempfile.TemporaryDirectory(prefix='mino-script-repair-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        from mino_nexus.contract.agent_workflow import transition, coverage, summary
        from mino_nexus.contract.quality import digest
        from mino_nexus.contract.testing_plan import normalize
        from mino_nexus.contract.workflow_delivery import seal_report
        from mino_nexus.contract.workflow_results import conclusion
        from mino_nexus.platform.llm.repo import list_assistant_tools
        from jsonschema import Draft202012Validator

        at = '2026-11-28T00:00:00Z'
        started = '2026-12-01T00:00:00Z'
        finished = '2026-12-01T00:00:01Z'
        after = '2026-12-01T00:00:02Z'
        doc = task()
        target = {k: doc['cases'][0]['execution_contract']['target'][k]
                  for k in ('app_id', 'platform', 'environment', 'surface', 'build')}
        base = {'scope': 'Locked manual cases', 'source_read_id': 'fixture-read',
                'source': {'kind': 'fixture', 'reference': 'offline', 'content_hash': 'b' * 64},
                'expected_units': ['C1', 'C2'], 'project_id': 'fixture-project',
                'case_sources': {cid: {'text': {**doc['cases'][0]['execution_contract']['source_text'], 'case_id': cid}}
                                 for cid in ('C1', 'C2')},
                'target_matrix': [{**target, 'case_ids': ['C1', 'C2']}]}
        initial, _ = transition(None, 'init', 'fixture-workflow', base, at)
        ordinary = {'attempt_id': 'initial-C1', 'unit': 'C1', 'stage': 'authoring',
                    'action': 'Implement original C1'}
        initial, result = transition(initial, 'start', 'fixture-workflow', ordinary, at)
        check('unimplemented authoring needs no repair flag', result['allowed'])
        legacy_retry, result = transition(initial, 'start', 'fixture-workflow',
                                         {**ordinary, 'repair_script': False}, at)
        check('omitted legacy flag equals explicit false', legacy_retry == initial and result['reason'] == 'attempt_exists')
        for unit in ('C1', 'C2'):
            if unit == 'C2':
                initial, _ = transition(initial, 'start', 'fixture-workflow',
                    {**ordinary, 'unit': unit, 'attempt_id': 'initial-' + unit}, at)
            initial, _ = transition(initial, 'finish', 'fixture-workflow',
                {'attempt_id': 'initial-' + unit, 'outcome': 'complete', 'evidence': ['fixture-script-' + unit]}, at)
        state = receipt_state(initial, {'C1': 'pass', 'C2': 'pass'})
        state, _ = transition(state, 'start', 'fixture-workflow',
            {'attempt_id': 'old-formal', 'unit': 'C1', 'stage': 'verification', 'action': 'Old formal execution'}, at)
        state, _ = transition(state, 'finish', 'fixture-workflow',
            {'attempt_id': 'old-formal', 'outcome': 'complete', 'task_id': 'receipt-C1', 'evidence': ['fixture-formal']}, at)
        check('synthetic old receipts close original scripts', coverage(state)['all_verified'])
        seal_report(state, '2026-11-30T00:00:00Z', final=True)
        original = deepcopy(state)
        repair = {'attempt_id': 'repair-C1', 'unit': 'C1', 'stage': 'authoring',
                  'action': 'Repair original C1', 'repair_script': True, 'evidence': ['fixture-inspection-missing-script']}

        def start(flow=state, args=repair):
            return transition(flow, 'start', 'fixture-workflow', args, started)

        def finish(flow, **extra):
            return transition(flow, 'finish', 'fixture-workflow',
                {'attempt_id': 'repair-C1', 'outcome': 'complete', 'evidence': ['fixture-repaired-script'], **extra}, finished)

        _, result = start(args={**repair, 'repair_script': False})
        check('implemented authoring remains gated without opt-in', result['reason'] == 'design_not_required')
        for value in (None, 0, 1, 'true', [], {}):
            reject('strict repair flag ' + repr(value), lambda value=value: start(args={**repair, 'repair_script': value}), 'repair_script')
        for stage in ('analysis', 'preparation', 'verification'):
            reject('repair cannot widen ' + stage, lambda stage=stage: start(args={**repair, 'stage': stage}), 'repair_script')
        for evidence in ([], [' '], None):
            reject('repair needs concrete evidence ' + repr(evidence), lambda evidence=evidence: start(args={**repair, 'evidence': evidence}), 'evidence')
        reject('repair outside source units rejected', lambda: start(args={**repair, 'unit': 'OTHER'}), 'Invalid unit')
        unlocked = deepcopy(state); unlocked['source_read_id'] = ''
        reject('repair cannot bypass source lock', lambda: start(unlocked), 'Source not locked')

        active, result = start()
        check('implemented script repair admitted', result['allowed'])
        check('repair flag and start evidence persisted', active['attempts'][-1]['repair_script'] is True
              and active['attempts'][-1]['evidence'] == repair['evidence'])
        check('repair start is pure', state == original)
        for key in ('source', 'source_read_id', 'expected_units', 'selection', 'target_matrix', 'obligation_index',
                    'task_contexts', 'execution_receipts', 'reports', 'stage_budget', 'total_budget'):
            check('repair preserves ' + key, active.get(key) == original.get(key))
        check('repair does not invent requirement impact', not active.get('testing_impacts'))
        retried, result = start(active)
        check('repair retry consumes no budget', retried == active and result['reason'] == 'attempt_exists')
        reject('same attempt with changed repair flag conflicts', lambda: start(active, {**repair, 'repair_script': False}), 'already belongs')
        reject('legacy attempt cannot gain repair flag', lambda: start(args={**ordinary, 'repair_script': True, 'evidence': ['fixture-inspection']}), 'already belongs')
        _, result = start(active, {**repair, 'attempt_id': 'concurrent'})
        check('active attempt still blocks repair', result['reason'] == 'attempt_in_progress')
        check('repair start withdraws current PASS', not coverage(active)['all_verified']
              and not conclusion(summary(active))['units']['verified'].count('C1')
              and summary(active)['units'][0]['status'] != 'formal_verified')

        completed, result = finish(active)
        check('completed repair requires fresh formal admission', not result['coverage']['testing_closed']
              and result['coverage']['script_rerun'] == ['C1'] and result['coverage']['formal_verified'] == 1)
        check('old receipts cannot appear as repaired PASS', 'C1' not in conclusion(summary(completed))['units']['verified'])
        check('old assertion PASS is historical, not current', coverage(completed)['obligations']['counts']['pass'] == 1
              and any(a['unit'] == 'C1' and a.get('script_repair_stale') and a['status'] == 'not_run'
                      for a in coverage(completed)['obligations']['items']))
        check('repair completion preserves old reports and receipts', completed['reports'][:len(original['reports'])] == original['reports']
              and completed['execution_receipts'] == original['execution_receipts'])
        reject('old PASS cannot finalize repaired workflow', lambda: transition(completed, 'report', 'fixture-workflow', {'final': True}, after), 'workflow_final_requires_all_targets_judged')
        again, _ = finish(completed)
        check('repair finish retry is idempotent', again == completed)
        projected = deepcopy(completed)
        coverage(completed); summary(completed)
        check('repair projections do not mutate evidence', completed == projected)
        stale = deepcopy(completed)
        stale['execution_receipts']['C1'][0]['finished_at'] = after
        check('late synchronization of old run cannot restore PASS', not coverage(stale)['all_verified'])
        fresh = deepcopy(completed)
        row = fresh['execution_receipts']['C1'][0]
        row.update(task_id='fresh-run', receipt_id='fresh-receipt', admitted_at=after, finished_at=after, script_commit='c' * 40)
        fresh['task_contexts']['fresh-run'] = {'sequence': 3, 'admitted_at': after, 'executions': []}
        check('fresh synthetic formal receipt closes repaired case', coverage(fresh)['all_verified'])
        early = deepcopy(fresh); early['task_contexts']['fresh-run']['admitted_at'] = started
        check('admission before repair completion is not fresh', not coverage(early)['all_verified'])
        missing_time = deepcopy(fresh); missing_time['task_contexts']['fresh-run'].pop('admitted_at')
        check('missing admission provenance is not fresh', not coverage(missing_time)['all_verified'])
        failed, _ = finish(active, outcome='failed', blocker='fixture script still missing')
        check('failed repair cannot reuse old PASS', not coverage(failed)['all_verified'])
        _, result = start(failed, {**repair, 'attempt_id': 'repeat'})
        check('repeated blocker without new evidence still blocked', result['reason'] == 'repeated_blocker_without_evidence')
        resumed, result = start(failed, {**repair, 'attempt_id': 'retry-existing-repair',
            'repair_script': False, 'evidence': ['fixture-new-inspection']})
        check('existing repair next_action remains usable without a new opt-in', result['allowed'])
        resumed, _ = transition(resumed, 'finish', 'fixture-workflow',
            {'attempt_id': 'retry-existing-repair', 'outcome': 'complete', 'evidence': ['fixture-script-restored']}, finished)
        check('resumed repair still requires fresh formal evidence', not coverage(resumed)['all_verified']
              and coverage(resumed)['script_rerun'] == ['C1'])
        check('resumed repair captures admission watermark', resumed['attempts'][-1]['repair_admission_sequence'] == 2)
        for flag in ({}, {'repair_script': False}):
            continuation = {**repair, 'attempt_id': 'safe-continuation', 'evidence': ['fixture-new-inspection']}
            continuation.pop('repair_script')
            continuation.update(flag)
            for store in ('execution_receipts', 'testing_run_receipts'):
                for marker, value, reason in (
                        ('status', 'pending', 'formal_execution_in_progress'),
                        ('status', 'queued', 'formal_execution_in_progress'),
                        ('status', 'running', 'formal_execution_in_progress'),
                        ('resource_isolated', True, 'write_outcome_unknown'),
                        ('business_baseline_pending', True, 'write_outcome_unknown'),
                        ('execution_started', 'unknown', 'write_outcome_unknown')):
                    unsafe = deepcopy(failed)
                    row = {**unsafe['execution_receipts']['C1'][0], marker: value}
                    if store == 'execution_receipts':
                        unsafe[store]['C1'] = [row]
                    else:
                        unsafe[store] = {'historic-unsafe-run': [row]}
                    before = deepcopy(unsafe)
                    rejected, result = start(unsafe, continuation)
                    check('repair continuation ' + repr(flag) + ' guards ' + store + ' ' + marker + '=' + str(value),
                          not result['allowed'] and result['reason'] == reason and rejected == before and unsafe == before)
            unsafe = deepcopy(failed)
            unsafe['attempts'][0].update(writes=True, write_outcome='unknown', task_id='unknown-original-write')
            _, result = start(unsafe, continuation)
            check('repair continuation ' + repr(flag) + ' guards unresolved attempt write',
                  not result['allowed'] and result['reason'] == 'write_outcome_unknown')
            _, result = start(active, continuation)
            check('repair continuation ' + repr(flag) + ' guards active attempt', result['reason'] == 'attempt_in_progress')
            exhausted = deepcopy(failed); exhausted['stage_budget'] = 2; exhausted['hard_attempt_budget_fields'] = ['stage_budget']
            _, result = start(exhausted, continuation)
            check('repair continuation ' + repr(flag) + ' preserves stage budget', result['reason'] == 'budget_exhausted')
            exhausted = deepcopy(failed); exhausted['total_budget'] = len(failed['attempts']); exhausted['hard_attempt_budget_fields'] = ['total_budget']
            _, result = start(exhausted, continuation)
            check('repair continuation ' + repr(flag) + ' preserves total budget', result['reason'] == 'budget_exhausted')

        for field, limit in (('stage_budget', 1), ('total_budget', len(state['attempts']))):
            exhausted = deepcopy(state); exhausted[field] = limit; exhausted['hard_attempt_budget_fields'] = [field]
            _, result = start(exhausted)
            check(field + ' remains enforced', result['reason'] == 'budget_exhausted')

        unknown = deepcopy(state)
        unknown['attempts'][-1].update(writes=True, write_outcome='unknown', task_id='unknown-run')
        _, result = start(unknown)
        check('unknown write blocks even read-declared repair', result['reason'] == 'write_outcome_unknown')
        for store in ('execution_receipts', 'testing_run_receipts'):
            for marker in ('resource_isolated', 'business_baseline_pending', 'execution_started'):
                unsafe = deepcopy(state)
                row = {**unsafe['execution_receipts']['C1'][0], marker: 'unknown' if marker == 'execution_started' else True}
                if store == 'execution_receipts': unsafe[store]['C1'] = [row]
                else: unsafe[store] = {'unsafe-run': [row]}
                _, result = start(unsafe)
                check(store + ' preserves ' + marker, result['reason'] == 'write_outcome_unknown')
            for status in ('pending', 'queued', 'running'):
                busy = deepcopy(state); row = {**busy['execution_receipts']['C1'][0], 'status': status}
                if store == 'execution_receipts': busy[store]['C1'] = [row]
                else: busy[store] = {'busy-run': [row]}
                _, result = start(busy)
                check(store + ' blocks ' + status, result['reason'] == 'formal_execution_in_progress')

        # Separate required targets retain independent receipt/atom judgments.
        multi = deepcopy(state)
        second_target = {**target, 'environment': 'staging'}
        multi['target_matrix'].append({**second_target, 'case_ids': ['C1', 'C2']})
        for cid in ('C1', 'C2'):
            row = deepcopy(multi['execution_receipts'][cid][0])
            row.update(target={**row['target'], 'environment': 'staging'}, target_id='staging-' + cid)
            multi['execution_receipts'][cid].append(row)
        multi_active, _ = start(multi)
        multi_done, _ = finish(multi_active)
        mixed = deepcopy(multi_done)
        mixed['task_contexts']['fresh-target'] = {'sequence': 3, 'admitted_at': after, 'executions': []}
        mixed['execution_receipts']['C1'][0].update(task_id='fresh-target', receipt_id='fresh-target-receipt',
                                                    admitted_at=after, finished_at=after)
        snapshot = deepcopy(mixed)
        progress = coverage(mixed); view = summary(mixed)
        check('mixed targets keep whole repaired unit pending', not progress['all_verified']
              and not progress['testing_closed'] and progress['script_rerun'] == ['C1'])
        fresh_row, old_row = view['execution_receipts']['C1']
        check('fresh target judgment survives another stale target', fresh_row['judged']
              and not fresh_row.get('script_repair_stale') and old_row['script_repair_stale'] and not old_row['judged'])
        atoms = [a for a in progress['obligations']['items'] if a['unit'] == 'C1']
        check('fresh target atom stays PASS while stale target becomes not_run',
              [(a['task_id'], a['status'], bool(a.get('script_repair_stale'))) for a in atoms]
              == [('fresh-target', 'pass', False), ('receipt-C1', 'not_run', True)])
        check('mixed-target canonical conclusion cannot claim whole-case PASS',
              'C1' not in conclusion(view)['units']['verified'] and progress['execution_judged'] == 3)
        check('mixed-target projections preserve original evidence and source', mixed == snapshot)
        new_failure = deepcopy(mixed)
        new_failure['execution_receipts']['C1'][0].update(status='failed', disposition='product_mismatch')
        new_failure['execution_receipts']['C1'][0]['obligation_results'][0]['status'] = 'fail'
        failure_view = summary(new_failure)
        check('fresh target failure judgment and atom are not erased by stale sibling',
              failure_view['execution_receipts']['C1'][0]['judged']
              and not failure_view['execution_receipts']['C1'][0].get('script_repair_stale')
              and failure_view['coverage']['obligations']['items'][0]['status'] == 'fail')
        all_fresh = deepcopy(mixed)
        all_fresh['task_contexts']['fresh-staging'] = {'sequence': 4, 'admitted_at': after, 'executions': []}
        all_fresh['execution_receipts']['C1'][1].update(task_id='fresh-staging', admitted_at=after, finished_at=after)
        check('all required fresh target PASS closes repaired unit', coverage(all_fresh)['all_verified']
              and not coverage(all_fresh)['script_repairs_pending'])
        missing_target = deepcopy(mixed); missing_target['execution_receipts']['C1'].pop()
        check('unadmitted target cannot invalidate valid fresh sibling judgment',
              not coverage(missing_target)['all_verified'] and summary(missing_target)['execution_receipts']['C1'][0]['judged'])

        raw = {'version': 1, 'review_ref': 'fixture-user-scope', 'ordering': 'priority',
               'scopes': [{'target': target, 'cases': [{'case_id': cid, 'status': 'applicable', 'reason': '', 'reference': ''}
                                                    for cid in ('C1', 'C2')]}],
               'parts': [{'part_id': 'suite', 'title': 'Fixture full suite', 'kind': 'case_suite', 'priority': 10,
                          'depends_on': [], 'target': target, 'script_commit': 'a' * 40, 'dataset_ref': 'fixture',
                          'rows': [{'id': cid, 'case_id': cid, 'inputs': {}} for cid in ('C1', 'C2')], 'case_wall_budget_sec': 0}]}
        sealed = deepcopy(state); sealed['testing_plan'] = normalize(raw, sealed)
        part = sealed['testing_plan']['parts'][0]
        sealed['task_contexts']['old-full'] = {'sequence': 10, 'admitted_at': at, 'plan_part_id': 'suite',
            'full_manifest': True, 'plan_hash': sealed['testing_plan']['plan_hash'], 'manifest_hash': part['manifest_hash'], 'executions': []}
        sealed['testing_run_receipts'] = {'old-full': [{**deepcopy(r), 'task_id': 'old-full', 'inputs_hash': digest({})}
            for rows in sealed['execution_receipts'].values() for r in rows]}
        check('old frozen full suite initially closed', coverage(sealed)['all_verified'])
        sealed_active, _ = start(sealed)
        check('frozen repair start does not advertise PASS', not coverage(sealed_active)['testing_plan']['all_verified'])
        sealed_done, result = finish(sealed_active)
        projected_plan = result['coverage']['testing_plan']
        check('old frozen full suite cannot close repaired scripts', not projected_plan['testing_closed']
              and not projected_plan['requirement_all_verified'] and projected_plan['passed'] == 1)
        check('old frozen conclusion excludes repaired PASS', 'C1' not in conclusion(summary(sealed_done))['units']['verified'])
        check('frozen receipt store is preserved', sealed_done['testing_run_receipts'] == sealed['testing_run_receipts'])
        partial = deepcopy(sealed_done)
        partial['task_contexts']['new-partial'] = {'sequence': 11, 'admitted_at': after, 'plan_part_id': 'suite',
            'full_manifest': False, 'plan_hash': partial['testing_plan']['plan_hash'], 'executions': []}
        partial['execution_receipts']['C1'][0].update(task_id='new-partial', admitted_at=after, finished_at=after)
        check('fresh partial receipt cannot revive old full-suite PASS', not coverage(partial)['all_verified'])
        full = deepcopy(partial)
        full['task_contexts']['new-full'] = {**full['task_contexts']['old-full'], 'sequence': 12, 'admitted_at': after}
        full['testing_run_receipts']['new-full'] = [{**r, 'task_id': 'new-full', 'admitted_at': after, 'finished_at': after}
                                                   for r in full['testing_run_receipts']['old-full']]
        full['execution_receipts'] = {cid: [r for r in full['testing_run_receipts']['new-full'] if r['unit'] == cid]
                                     for cid in ('C1', 'C2')}
        check('fresh complete frozen formal admission can pass', coverage(full)['all_verified'])
        multi_plan = deepcopy(multi)
        multi_raw = deepcopy(raw)
        multi_raw['scopes'].append({**deepcopy(raw['scopes'][0]), 'target': second_target})
        multi_raw['parts'].append({**deepcopy(raw['parts'][0]), 'part_id': 'suite-staging', 'target': second_target})
        multi_plan['testing_plan'] = normalize(multi_raw, multi_plan)
        multi_plan['testing_run_receipts'] = {}
        for sequence, part in enumerate(multi_plan['testing_plan']['parts'], 10):
            run_id = 'old-' + part['part_id']
            multi_plan['task_contexts'][run_id] = {'sequence': sequence, 'admitted_at': at,
                'plan_part_id': part['part_id'], 'full_manifest': True,
                'plan_hash': multi_plan['testing_plan']['plan_hash'], 'manifest_hash': part['manifest_hash'], 'executions': []}
            rows = []
            for cid in ('C1', 'C2'):
                r = deepcopy(multi_plan['execution_receipts'][cid][0 if part['part_id'] == 'suite' else 1])
                r.update(task_id=run_id, inputs_hash=digest({}))
                rows.append(r)
            multi_plan['testing_run_receipts'][run_id] = rows
        check('two-target frozen fixture initially verifies all targets', coverage(multi_plan)['all_verified'])
        multi_plan, _ = start(multi_plan)
        multi_plan, _ = finish(multi_plan)
        multi_plan['task_contexts']['fresh-suite'] = {**multi_plan['task_contexts']['old-suite'],
                                                    'sequence': 12, 'admitted_at': after}
        multi_plan['testing_run_receipts']['fresh-suite'] = [{**r, 'task_id': 'fresh-suite', 'admitted_at': after,
                                                            'finished_at': after} for r in multi_plan['testing_run_receipts']['old-suite']]
        multi_plan['execution_receipts']['C1'][0].update(task_id='fresh-suite', admitted_at=after, finished_at=after)
        snapshot = deepcopy(multi_plan)
        view = summary(multi_plan); progress = view['coverage']; parts = {p['part_id']: p for p in progress['testing_plan']['parts']}
        check('fresh frozen target keeps its full-suite PASS despite stale other target',
              parts['suite']['all_verified'] and parts['suite']['testing_closed'] and parts['suite']['judged'] == 2
              and all(r['judged'] and not r.get('script_repair_stale') for r in parts['suite']['receipts']))
        check('stale frozen target masks only repaired case and retains untouched case',
              not parts['suite-staging']['all_verified'] and parts['suite-staging']['judged'] == 1
              and parts['suite-staging']['receipts'][0]['script_repair_stale']
              and parts['suite-staging']['receipts'][1]['judged'])
        check('mixed frozen global coverage remains pending with accurate counters',
              not progress['all_verified'] and progress['script_repairs_pending'] == ['C1']
              and progress['testing_plan']['judged'] == 3 and progress['testing_plan']['passed'] == 3
              and 'C1' not in conclusion(view)['units']['verified'])
        check('mixed frozen plan evidence and source are immutable', multi_plan == snapshot)
        multi_plan['task_contexts']['fresh-suite-staging'] = {**multi_plan['task_contexts']['old-suite-staging'],
                                                            'sequence': 13, 'admitted_at': after}
        multi_plan['testing_run_receipts']['fresh-suite-staging'] = [{**r, 'task_id': 'fresh-suite-staging',
            'admitted_at': after, 'finished_at': after} for r in multi_plan['testing_run_receipts']['old-suite-staging']]
        multi_plan['execution_receipts']['C1'][1].update(task_id='fresh-suite-staging', admitted_at=after, finished_at=after)
        check('all fresh frozen targets close repaired unit without rewriting old runs', coverage(multi_plan)['all_verified'])


        spec = next(s for s in list_assistant_tools() if s['id'] == 'agent.workflow.start')
        schema = spec['params_schema']; Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        validator.validate({'workflow_id': 'fixture-workflow', **repair})
        check('public schema has optional strict repair flag', schema['properties']['repair_script']['type'] == 'boolean'
              and 'repair_script' not in schema['required'])
        check('public schema rejects missing repair evidence', bool(list(validator.iter_errors(
            {'workflow_id': 'fixture-workflow', **repair, 'evidence': []}))))
        check('public schema rejects analysis repair', bool(list(validator.iter_errors(
            {'workflow_id': 'fixture-workflow', **repair, 'stage': 'analysis'}))))
        validator.validate({'workflow_id': 'fixture-workflow', **ordinary})
        from mino_nexus.api.rMcp import _catalog_payload
        published = next(t['inputSchema'] for t in _catalog_payload() if t['name'] == 'agent_workflow_start')
        Draft202012Validator(published).validate({'workflow_id': 'fixture-workflow', 'agent_task_id': 'fixture-task', **repair})
        expected_catalog_conditions = deepcopy(schema['allOf'])
        expected_catalog_conditions[0]['then']['properties']['evidence'].pop('minItems')
        check('MCP catalog compacts cardinality but preserves repair conditional',
              published['allOf'] == expected_catalog_conditions)
        catalog_validator = Draft202012Validator(published)
        catalog_args = {'workflow_id': 'fixture-workflow', 'agent_task_id': 'fixture-task', **repair}
        for name, args in (
                ('missing evidence', {k: v for k, v in catalog_args.items() if k != 'evidence'}),
                ('analysis stage', {**catalog_args, 'stage': 'analysis'}),
                ('nonboolean flag', {**catalog_args, 'repair_script': 'true'})):
            check('MCP catalog retains ' + name + ' constraint', bool(list(catalog_validator.iter_errors(args))))
        catalog_validator.validate({**catalog_args, 'evidence': []})
        check('MCP empty evidence needs full server validation', bool(list(validator.iter_errors(
            {'workflow_id': 'fixture-workflow', **repair, 'evidence': []}))))
        check('catalog transformation does not mutate raw evidence constraint',
              schema['allOf'][0]['then']['properties']['evidence']['minItems'] == 1)
        from mino_nexus.api.rAssistant import WorkflowBody
        check('HTTP model transports repair flag', WorkflowBody.model_validate(repair).repair_script is True)
        check_http_repair(root, original, repair, check)
        print('PASS: ' + str(len(checks)) + ' offline script-repair contract/schema checks')
        print('No device, business database, or pytest execution.')


if __name__ == '__main__':
    main()
