#!/usr/bin/env python3
"""Synthetic 116/65 resume regression in disposable SQLite; no live QA resources."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))


def rejects(call, reason):
    try:
        call()
    except ValueError as error:
        assert reason in str(error), (reason, str(error))
    else:
        raise AssertionError('Expected ' + reason)


def main():
    with tempfile.TemporaryDirectory(prefix='mino-hi3d-contracts-') as folder:
        os.environ['MINO_NEXUS_DATA_DIR'] = folder
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = folder
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        assert DB_PATH.parent.resolve() == Path(folder).resolve()
        ensure_db()
        from hardening_fixture import task, attach_plan, AT, SOURCE
        from mino_nexus.contract.quality import digest
        from mino_nexus.contract.agent_workflow import transition, coverage, summary
        from mino_nexus.contract.testing_plan import admission, sync_receipts, progress
        from mino_nexus.contract.workflow_receipts import reduce_receipts
        from mino_nexus.contract.workflow_results import business_progress, terminal_decision
        from mino_nexus.contract.workflow_paging import compact, page
        from mino_nexus.contract.workflow_delivery import seal_report
        from mino_nexus.assistant.workflow_execution_view import project, formal_writebacks
        from mino_nexus.casework.workflow_gate import register_task
        from mino_nexus.models.agent_workflow import AgentWorkflow
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.models.run_admission import RunAdmission
        ids = ['C' + str(i).zfill(3) for i in range(116)]
        target = {k: task()['cases'][0]['execution_contract']['target'][k] for k in ('app_id', 'platform', 'environment', 'surface', 'build')}
        plan = {'review_ref': 'offline', 'items': [{'id': 'E1', 'source_ref': 'E1', 'text': 'READY is displayed',
            'object': {'app_key': 'sample', 'control': '', 'field': 'text_present', 'text': 'READY'}, 'triggers': [], 'knowledge_refs': []}]}
        canonical = {'read_id': 'fixture-read', 'content_hash': 'b'*64, 'expected_units': ids,
            'source': {'kind': 'fixture', 'reference': 'offline', 'content_hash': 'b'*64},
            'source_positions': {cid: {'row': i + 2, 'sheet_id': ''} for i, cid in enumerate(ids)},
            'case_sources': {cid: {'text': {**SOURCE, 'case_id': cid}, 'text_hash': digest({**SOURCE, 'case_id': cid})} for cid in ids}}
        raw = {'version': 1, 'review_ref': 'fixture', 'ordering': 'priority',
            'scopes': [{'target': target, 'cases': [{'case_id': cid, 'status': 'applicable', 'reason': '', 'reference': ''} for cid in ids]}],
            'parts': [{'part_id': 'suite', 'title': 'Fixture 116', 'kind': 'case_suite', 'priority': 10, 'depends_on': [],
                       'target': target, 'script_commit': 'a'*40, 'dataset_ref': 'fixture',
                       'rows': [{'id': cid, 'case_id': cid, 'inputs': {}} for cid in ids], 'case_wall_budget_sec': 0}]}
        reuse = {'ok': True, 'env': 'test', 'requirement': 'REQ', 'scope': 'environment', 'case_count': 116,
            'cases': {cid: 'tests/REQ/' + cid + '.py' for cid in ids}, 'selected': ids,
            'source': {'content_sha256': 'b'*64, 'read_id': 'fixture-read', 'expected_units': ids, 'requirement_id': 'REQ'},
            'fixtures': [], 'blockers': [], 'questions': []}
        state = transition(None, 'init', 'fixture-workflow', {'scope': 'Offline 116 only', 'project_id': 'fixture-project',
            'requirement_id': 'REQ', 'source_read_id': 'fixture-read', 'source': canonical['source'], 'expected_units': ids,
            'case_sources': canonical['case_sources'], 'target_matrix': [{**target, 'case_ids': ids}], 'testing_plan': raw,
            'reuse_plan': reuse}, AT)[0]
        state['verification_plans'] = {cid: deepcopy(plan) for cid in ids}
        lock = {k: deepcopy(state[k]) for k in ('expected_units', 'source_order', 'source_read_id', 'source', 'target_matrix', 'testing_plan')}
        def make_run(tid, selected, verdicts=None, recipe=None):
            doc = task(tid, case_id=selected[0]); doc['cases'] = []
            doc['workflow_binding'].update(plan_part_id='suite', plan_hash=state['testing_plan']['plan_hash'])
            if recipe:
                doc['workflow_binding'].update({k: recipe[k] for k in ('rerun_request_id', 'rerun_base_run_id')})
            for cid in selected:
                one = attach_plan(task(tid, case_id=cid), plan)
                case = one['cases'][0]
                status = (verdicts or {}).get(cid, 'pass')
                if status == 'fail':
                    case.update(status='fail', reason_code='assertion_failed')
                    case['assertions'].update({'pass': 1, 'fail': 1})
                    case['test_report'].update(attribution='suspected_product', reason_code='assertion_failed')
                    case['test_report']['counts'].update({'pass': 0, 'fail': 1})
                    case['test_report']['items'][0].update(status='fail')
                    case['test_report']['items'][0]['obligations'][0]['status'] = 'fail'
                    case['execution_evidence']['atom_counts'].update({'pass': 0, 'fail': 1})
                    case['execution_evidence']['obligation_results'][0]['status'] = 'fail'
                elif status == 'blocked':
                    case.update(status='blocked', reason_code='fact_unavailable', execution_started='no', case_body_started=False,
                                execution_evidence={}, test_report={}, assertions={'total': 0})
                doc['cases'].append(case)
            return doc
        with session_scope() as db:
            db.add(AgentWorkflow(owner_user_id='fixture-owner', workflow_id='fixture-workflow', state=state, revision=1, updated_at=AT))
        runs = {}
        def store(doc):
            register_task('fixture-owner', doc)
            with session_scope() as db:
                db.add(AppRegressionRun(run_id=doc['run_id'], owner_user_id='fixture-owner', app_id='fixture-app', payload=doc))
            runs[doc['run_id']] = doc
        def fresh():
            with session_scope() as db:
                state = deepcopy(db.get(AgentWorkflow, ('fixture-owner', 'fixture-workflow')).state)
            sync_receipts(state, runs, 'fixture-owner')
            dispositions, receipts = reduce_receipts(state, runs, owner='fixture-owner')
            state.update(observed_dispositions=dispositions, execution_receipts=receipts)
            return state
        store(make_run('original', ids, {cid: 'pass' if i < 51 else 'fail' if i < 68 else 'blocked' for i, cid in enumerate(ids)}))
        state = fresh()
        before = business_progress(state)
        assert before['formal_case_verdicts'] == 116 and before['assertions_judged_cases'] == 68, before
        assert before['all_targets_decided'] and not coverage(state)['testing_closed']
        from mino_nexus.contract.workflow_results import conclusion
        concluded = conclusion(summary(state))
        assert concluded['counts']['verified'] == 51 and concluded['counts']['product_mismatch'] == 17, concluded['counts']
        preview = compact(summary(state), preview_limit=3)
        assert not preview['pages']['target_matrix']['complete']
        assert not preview.get('target_matrix') or len(preview['target_matrix'][0]['case_ids']) <= 3
        assert preview['scope_manifest']['targets'][0]['case_count'] == 116 and not preview['response_complete']
        full = page(summary(state), section='target_matrix', identity={'workflow_id': 'fixture-workflow', 'revision': 1})
        assert len(full['items'][0]['case_ids']) == 116
        phase_state = deepcopy(state)
        seal_report(phase_state, AT, final=False)
        phase = phase_state['reports'][-1]
        assert phase['snapshot']['coverage']['business_progress']['formal_case_verdicts'] == 116
        rejects(lambda: seal_report(deepcopy(state), AT, final=True), 'all_targets_judged')
        mixed = deepcopy(state)
        mixed['task_contexts'] = {'mixed-final': deepcopy(state['task_contexts']['original'])}
        final_doc = make_run('mixed-final', ids, {ids[-1]: 'fail'})
        sync_receipts(mixed, {'mixed-final': final_doc}, 'fixture-owner')
        dispositions, original_rows = reduce_receipts(mixed, {'mixed-final': final_doc}, owner='fixture-owner')
        mixed.update(observed_dispositions=dispositions, execution_receipts=original_rows)
        assert coverage(mixed)['testing_closed'] and not coverage(mixed)['all_verified']
        seal_report(mixed, AT, final=True)
        assert mixed['reports'][-1]['snapshot']['coverage']['testing_closed']
        requested = ids[51:]
        query = {'section': 'execution', 'rerun_case_ids': requested, 'rerun_request_id': 'fixture-nonpass-65'}
        def execution(state, query):
            with session_scope() as db, patch('mino_nexus.casework.case_sources.resolve_successful_read', return_value=canonical):
                return project(state, {**summary(state), 'revision': 2}, owner='fixture-owner', db=db, args=query)
        full_preview = execution(state, {**query, 'rerun_case_ids': ids, 'rerun_request_id': 'fixture-full-retest'})
        assert full_preview['next_action']['action'] == 'run_full_manifest'
        assert admission(state, make_run('full-retest-preview', ids))['full_manifest']
        first = execution(state, query)
        recipe = first['next_action']['run']
        assert recipe['script_targets'][0]['case_ids'] == requested and len(recipe['case_matrix']) == 65
        assert first['rerun_scope']['retained_pass_receipts'] == 51 and recipe['revision'] == 'a'*40
        assert execution(state, query)['next_action'] == first['next_action']
        retest = make_run('retest-65', requested, recipe=recipe)
        pending = deepcopy(retest); pending['workflow_binding']['rerun_base_run_id'] = 'unrelated'
        rejects(lambda: admission(state, pending), 'original_run_not_settled')
        wrong_revision = deepcopy(retest); wrong_revision['revision'] = 'c'*40
        rejects(lambda: admission(state, wrong_revision), 'revision_mismatch')
        wrong_target = deepcopy(retest); wrong_target['cases'][0]['execution_contract']['target']['environment'] = 'prod'
        rejects(lambda: admission(state, wrong_target), 'execution_target_mismatch')
        wrong_input = deepcopy(retest); wrong_input['cases'][0]['execution_contract']['inputs_hash'] = digest({'invented': True})
        rejects(lambda: admission(state, wrong_input), 'execution_manifest_mismatch')
        for field, value in [('resource_isolated', True), ('execution_started', 'unknown'), ('business_baseline_pending', True)]:
            unsafe = deepcopy(state); unsafe['testing_run_receipts']['original'][0][field] = value
            rejects(lambda: admission(unsafe, retest), 'original_write_unknown')
            assert execution(unsafe, query)['next_action']['reason_code'] == 'reconcile_original_attempt'
        budgeted = deepcopy(state); budgeted.setdefault('testing_control', {'status': 'running'}).setdefault('run_budgets', {})['suite'] = 1
        rejects(lambda: admission(budgeted, retest), 'retry_budget_exhausted')
        dependency = deepcopy(state)
        dependency['dependencies'] = [{'unit': ids[0], 'status': 'waiting'}]
        assert admission(dependency, retest)['incremental_rerun']  # Unselected dependency is not a blanket stop.
        dependency['dependencies'] = [{'unit': ids[51], 'status': 'waiting'}]
        rejects(lambda: admission(dependency, retest), 'part_not_ready')
        from mino_nexus.contract.testing_rerun import validate, current_rows
        multiple_inputs = deepcopy(state)
        part = multiple_inputs['testing_plan']['parts'][0]
        extra = deepcopy(part['rows'][51]); extra.update(id='extra-input', inputs={'variant': 2}, inputs_hash=digest({'variant': 2}))
        part['rows'].append(extra)
        extra_receipt = deepcopy(multiple_inputs['testing_run_receipts']['original'][51])
        extra_receipt.update(inputs_hash=extra['inputs_hash'], receipt_id='extra-input-receipt')
        multiple_inputs['testing_run_receipts']['original'].append(extra_receipt)
        actual = [(cid, digest({})) for cid in requested]
        rejects(lambda: validate(multiple_inputs, part, retest, actual), 'complete_case_inputs_required')
        assert validate(multiple_inputs, part, retest, [*actual, (ids[51], extra['inputs_hash'])])['incremental_rerun']
        store(retest)
        with session_scope() as db:
            db.add(RunAdmission(id='fixture-admission', owner_user_id='fixture-owner', request_id=recipe['client_request_id'], request_digest='fixture', run_id='retest-65'))
        state = fresh()
        register_task('fixture-owner', retest)  # Same admitted recipe is idempotent.
        after = progress(state)
        assert after['testing_closed'] and after['all_verified'] and after['judged'] == 116, after
        combined = after['parts'][0]['receipts']
        assert sum(r['task_id'] == 'original' for r in combined) == 51
        assert sum(r['task_id'] == 'retest-65' for r in combined) == 65
        assert business_progress(state)['decision_fingerprint'] != before['decision_fingerprint']
        done = execution(state, query)
        assert done['pending'] == 0 and done['next_action']['rerun_completed']
        assert all(state[k] == value for k, value in lock.items())
        stale_base = make_run('stale-base', [ids[51]], recipe=recipe)
        rejects(lambda: admission(state, stale_base), 'original_run_not_settled')
        # A new full run supersedes the previous incremental lineage, including its root.
        superseded = deepcopy(state)
        superseded['task_contexts']['new-full'] = {**deepcopy(superseded['task_contexts']['original']), 'sequence': 999}
        superseded['testing_run_receipts']['new-full'] = deepcopy(superseded['testing_run_receipts']['original'])
        for row in superseded['testing_run_receipts']['new-full']:
            row.update(task_id='new-full', receipt_id='new-' + row['unit'])
        latest = current_rows(superseded, superseded['testing_plan']['parts'][0])
        assert latest['run_id'] == latest['base_full_run_id'] == 'new-full'
        assert all(r['task_id'] == 'new-full' for r in latest['rows'])
        # A newer unmarked partial is diagnostic, not an overlay of a formal lineage.
        store(make_run('diagnostic-partial', [ids[-1]], {ids[-1]: 'blocked'}))
        state = fresh()
        assert progress(state)['all_verified'] and business_progress(state)['assertions_judged_cases'] == 116
        assert summary(state)['execution_receipts'][ids[-1]][0]['task_id'] == 'retest-65'
        native_source = {**canonical, 'source': {**canonical['source'], 'provider': 'lark'}}
        candidates = formal_writebacks(state, native_source)
        assert len(candidates) == 116
        interrupted = deepcopy(state)
        interrupted['testing_run_receipts']['retest-65'][-1]['record_sealed'] = False
        interrupted['testing_run_receipts']['retest-65'][-1].update(status='blocked', judged=False, reason_code='payment_unavailable')
        assert len(formal_writebacks(interrupted, native_source)) == 115
        interrupted['testing_run_receipts']['retest-65'][-1]['record_sealed'] = True
        blocked = formal_writebacks(interrupted, native_source, case_id=ids[-1])
        assert len(blocked) == 1 and blocked[0]['verdict'] == 'blocked'
        # A missing target/input must not become a complete case writeback.
        interrupted['testing_plan']['parts'].append({**deepcopy(interrupted['testing_plan']['parts'][0]), 'part_id': 'other-target',
                                                    'target': {**target, 'environment': 'prod'}})
        interrupted['testing_plan']['scopes'].append({**deepcopy(interrupted['testing_plan']['scopes'][0]), 'target': {**target, 'environment': 'prod'}})
        interrupted['target_matrix'].append({**target, 'environment': 'prod', 'case_ids': ids})
        assert not formal_writebacks(interrupted, native_source)
        candidate = candidates[-1]
        from mino_nexus.casework import native_deliveries
        receipt = {'request_id': 'fixture-write', 'provider': 'lark', 'source_ref': 'offline', 'operation': 'update',
            'workflow_id': state['workflow_id'], 'case_id': candidate['case_id'], 'receipt_set_hash': candidate['receipt_set_hash'],
            'verdict': candidate['verdict'], 'status': 'verified', 'write_reference': 'fixture-write-ref',
            'readback_reference': 'fixture-read-ref', 'expected_hash': 'c'*64, 'actual_hash': 'c'*64}
        from mino_nexus.api.rQualityExtensions import WriteReceiptBody
        receipt = WriteReceiptBody.model_validate(receipt).model_dump()
        assert WriteReceiptBody.model_validate({**receipt, 'verdict': 'blocked'}).verdict == 'blocked'
        with patch.object(native_deliveries, 'project_actor', return_value='fixture-owner'):
            saved = native_deliveries.write_receipt('fixture-project', receipt)
            assert native_deliveries.write_receipt('fixture-project', receipt) == saved
            rejects(lambda: native_deliveries.write_receipt('fixture-project', {**receipt, 'request_id': 'bad', 'actual_hash': 'd'*64}), 'readback_required')
        state = fresh()
        assert business_progress(state)['source_writeback_verified'] == 1
        state['native_writes']['fixture-write']['receipt_set_hash'] = 'old-receipt-set'
        assert business_progress(state)['source_writeback_verified'] == 0
        # Legacy source bindings can reuse real admitted recipes, not guessed empty data.
        legacy = deepcopy(state); legacy.pop('testing_plan'); legacy.pop('testing_run_receipts')
        legacy_query = execution(legacy, {'section': 'execution', 'rerun_case_ids': [ids[51]], 'rerun_request_id': 'legacy-one'})
        assert legacy_query['next_action']['run']['script_targets'][0]['case_ids'] == [ids[51]]
        unbound = deepcopy(legacy); unbound['task_contexts'] = {}; unbound['execution_receipts'] = {}
        assert execution(unbound, {'section': 'execution', 'rerun_case_ids': [ids[51]], 'rerun_request_id': 'legacy-gap'})['next_action']['reason_code'] == 'legacy_rerun_requires_original_run_recipe'
        # Independent payment-free case continues while payment-dependent case waits.
        from mino_nexus.contract.case_first import project as attention
        attentive = attention({'expected_units': ['payment', 'independent'], 'attempts': []}, {'next_actions': [
            {'unit': 'payment', 'action': 'wait_dependency', 'stage': 'preparation'},
            {'unit': 'independent', 'action': 'run_formal', 'stage': 'verification'}]})
        assert attentive['current_case_id'] == 'independent' and attentive['blocked_case_ids'] == ['payment']
        from mino_nexus.assistant.agent_tasks import _supervision
        clock = datetime.now(timezone.utc)
        started = (clock - timedelta(minutes=6)).isoformat()
        board = _supervision({'status': 'running', 'started_at': started, 'last_tool_activity_at': clock.isoformat(), 'questions': []},
            {'workflows': [{'workflow_id': 'f', 'source_status': 'locked', 'coverage': {'expected': 116, 'implemented': 116, 'formal_verified': 0, 'blocked': 0},
                            'business_progress': {'authority': 'original_admitted_formal_receipts', 'all_targets_decided': False}}]}, clock)
        assert board['verdict_stalled'] and board['automatic_action'] is None
        absent = _supervision({'status': 'running', 'started_at': started, 'last_tool_activity_at': clock.isoformat(), 'questions': []},
            {'workflows': [{'workflow_id': 'f', 'source_status': 'locked', 'coverage': {'expected': 116, 'implemented': 0, 'formal_verified': 0, 'blocked': 0}}]}, clock)
        assert not absent['verdict_stalled'] and absent['verdict_stagnant_seconds'] is None
        # REGISTER/HEARTBEAT sanitization must retain the public schema before HTTP/MCP projection.
        from mino_nexus.resources.node_registry import sanitize_plugins
        from mino_nexus.api.rRuntime import _plugin_status_row
        capability = {'id': 'plugin.gmail.fetch_otp', 'input_schema': {'type': 'object', 'additionalProperties': False,
            'properties': {'to_address': {'type': 'string', 'maxLength': 320},
                           'max_wait_ms': {'type': 'integer', 'minimum': 1, 'maximum': 90000, 'default': 90000}}},
            'permissions': ['node_owner', 'configured_imap_readonly'], 'execution_required': ['to_address', 'max_wait_ms'],
            'result_fields': ['code', 'source', 'otp_diagnostics'], 'unsupported': ['list', 'search', 'read_message', 'mail_content_assertion']}
        raw = [{'class': 'mail', 'id': 'gmail', 'installed': True, 'configured': True, 'capabilities': [capability]}]
        public = _plugin_status_row({'node_id': 'fixture-node', 'plugins': sanitize_plugins(raw)}, None, '')['plugins'][0]
        assert public['capabilities_status'] == 'reported' and public['capabilities'][0]['input_schema'] == capability['input_schema']
        old = deepcopy(raw); old[0].pop('capabilities')
        assert _plugin_status_row({'node_id': 'fixture-node', 'plugins': sanitize_plugins(old)}, None, '')['plugins'][0]['capabilities_status'] == 'not_reported'
        poisoned = deepcopy(raw); poisoned[0]['capabilities'][0]['input_schema']['properties']['to_address']['default'] = 'private@example.invalid'
        assert 'private@example.invalid' not in json.dumps(sanitize_plugins(poisoned))
        print('PASS: isolated 116 locked / 51 retained + 65 rerun; immutable scope/order/source/SHA; idempotent admissions; current formal lineage; diagnostic partial excluded; genuine BLOCKED phase report; writeback/readback independent; legacy recipe/gap; independent continuation; visible verdict stall')
        print('Synthetic fixtures only. No Hi3D task, account, device, workflow or Feishu result was changed.')


if __name__ == '__main__':
    main()
