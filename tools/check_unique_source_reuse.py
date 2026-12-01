#!/usr/bin/env python3
"""Unique case source and requirement-level reuse gates, on a disposable database.

Covers the failure modes behind "pre environment rebuilt from scratch": one
canonical source per requirement, full-scope matrix, smoke selection that can
never close the requirement, reuse plans bound to source hash/scope/env, and
smoke-to-full promotion. No device dispatch and no repository test files.
"""
from copy import deepcopy
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def expect(fn, code):
    try:
        fn()
    except ValueError as exc:
        actual = getattr(exc, 'reason_code', '') or ''
        assert code in (actual, str(exc)), (code, actual, str(exc))
        return
    raise AssertionError('missing rejection: ' + code)


def main():
    results = []
    with tempfile.TemporaryDirectory(prefix='mino-unique-source-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = root
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup  # noqa: F401
        from mino_nexus.core.database import engine, ensure_db, session_scope
        ensure_db()
        assert Path(engine.url.database).resolve().parent == Path(root).resolve()
        from mino_nexus.api.rCaseSources import SourceBody
        from mino_nexus.assistant.agent_workflow import operate
        from mino_nexus.assistant.workflow_execution_view import _writeback
        from mino_nexus.casework import case_sources
        from mino_nexus.casework.workflow_gate import RunScopeRejected, require_run_scope
        from mino_nexus.contract.agent_workflow import coverage, transition
        from mino_nexus.models.agent_workflow import AgentWorkflow
        from mino_nexus.models.case_source import CaseSource, CaseSourceRead, CaseSourceRow
        from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
        from mino_nexus.models.project import Project
        from mino_nexus.models.project_requirement import ProjectRequirement
        from mino_nexus.platform.identity import execution_user

        AT = '2026-11-30T00:00:00Z'
        units = [f'C{i:02d}' for i in range(80)]
        subset31 = units[:31]
        target = {'app_id': 'app', 'platform': 'android', 'environment': 'pre', 'surface': '', 'build': ''}
        HASH = 'c' * 64

        # 1. A target matrix carrying 31 of 80 locked units is refused at init.
        expect(lambda: transition(None, 'init', 'w1', {
            'scope': 'REQ', 'source_read_id': 'read', 'expected_units': units,
            'source': {'kind': 'file', 'reference': 'offline', 'content_hash': HASH},
            'target_matrix': [{'case_ids': subset31, **target}]}, AT), 'workflow_target_matrix_incomplete')
        results.append('target matrix 31/80 rejected')

        # 2. Smoke selection is recorded but can never close the full requirement.
        smoke_state, smoke_summary = transition(None, 'init', 'w2', {
            'scope': 'REQ', 'source_read_id': 'read', 'expected_units': units,
            'selection': {'kind': 'smoke', 'case_ids': subset31, 'reason': 'pre smoke'},
            'source': {'kind': 'file', 'reference': 'offline', 'content_hash': HASH},
            'target_matrix': [{'case_ids': subset31, **target}]}, AT)
        cov = coverage(smoke_state)
        assert smoke_summary['scope_kind'] == 'smoke', smoke_summary.get('scope_kind')
        assert cov['testing_closed'] is False and cov['smoke_cannot_close_full'] is True
        assert cov['expected'] == 80 and cov['selected'] == 31
        results.append('smoke 31/80 cannot close full')

        # 3. Two sources bound to the same requirement conflict.
        with session_scope() as db:
            db.add(Project(id='p', name='offline', created_by='owner'))
            db.add(ProjectRequirement(uid='pr1', project_id='p', requirement_id='REQ', title='REQ',
                                      source_url='', cases_url='', app_ids=[], revision=1,
                                      created_by='owner', created_at=AT, updated_at=AT))
        body = SourceBody(kind='upload', requirement_id='REQ',
                          configuration={'columns': {'external_case_no': 0, 'steps_raw': 2, 'expected_raw': 3},
                                         'header_rows': 1})
        with execution_user('owner'), patch.object(case_sources, 'owned', return_value='owner'):
            first = case_sources.save('p', body)
            assert first['requirement_id'] == 'REQ'
            expect(lambda: case_sources.save('p', body), 'source_requirement_conflict')
        results.append('same requirement second source conflict')

        # Persist a canonical read for the workflow gate scenarios.
        with session_scope() as db:
            db.add(CaseSource(source_id='src', project_id='p', owner_user_id='owner', generation=1,
                              kind='file', configuration={'columns': {'external_case_no': 0, 'steps_raw': 2, 'expected_raw': 3},
                                                          'header_rows': 1, 'node_id': 'n', 'path': 'f.csv'},
                              requirement_id='REQ', content_digest=HASH))
            db.add(CaseSourceRead(read_id='read', source_id='src', generation=1, status='succeeded', created_at=AT,
                                  receipt={'source_id': 'src', 'read_id': 'read', 'generation': 1, 'complete': True,
                                           'content_hash': HASH, 'units': units, 'project_id': 'p', 'requirement_id': 'REQ'}))
            for unit in units:
                db.add(CaseSourceRow(source_id='src', external_case_no=unit, case_id='i-' + unit, content_digest=HASH))
            db.add(CaseSourceSnapshot(read_id='read', project_id='p', source_id='src', generation=1, content_hash=HASH,
                                      configuration={}, created_at=AT,
                                      rows=[{'number': u, 'position': {'row': i + 2, 'sheet_id': ''},
                                             'fields': {'precondition': 'P', 'steps_raw': 'S', 'expected_raw': 'E'}}
                                            for i, u in enumerate([*units[1:], units[0]])]))

        def plan(env='pre', scope='full', cases=None, content=HASH, rows=None, requirement='REQ',
                 read_id='read', plan_units=None):
            cases = cases if cases is not None else {u: f'tests/REQ/{u}.py' for u in (subset31 if scope == 'smoke' else units)}
            return {'ok': True, 'env': env, 'requirement': requirement, 'scope': scope,
                    'selected': sorted(cases) if scope == 'smoke' else list(units),
                    'case_count': len(cases), 'cases': cases,
                    'source': {'content_sha256': content, 'read_id': read_id,
                               'expected_units': list(units) if plan_units is None else plan_units,
                               'content_sha256_source': 'receipt',
                               'requirement_id': requirement, 'sheet_id': '', 'range': 'A1:T81', 'range_rows': rows},
                    'identity': [], 'fixtures': [], 'questions': [], 'blockers': [], 'next_action': 'run'}

        def make_workflow(wid='w', plans=None, selection=None):
            args = {'scope': 'REQ', 'source_read_id': 'read', 'expected_units': units, 'project_id': 'p',
                    'source': {'kind': 'file', 'reference': 'offline', 'content_hash': HASH, 'requirement_id': 'REQ'},
                    'target_matrix': [{'case_ids': units if not selection else selection['case_ids'], **target}]}
            if selection:
                args['selection'] = selection
            if plans is not None:
                args['reuse_plan'] = plans
            state = transition(None, 'init', wid, args, AT)[0]
            state['obligation_index'] = {u: [] for u in units}
            state['verification_plans'] = {u: {'x': 1} for u in units}
            with session_scope() as db:
                old = db.get(AgentWorkflow, ('owner', wid))
                if old is not None:
                    db.delete(old)
                    db.flush()
                db.add(AgentWorkflow(owner_user_id='owner', workflow_id=wid, state=deepcopy(state), revision=0, updated_at=AT))
            return state

        def scope(wid='w', cases=('C00',), env='pre'):
            return require_run_scope('owner', wid, project_id='p', targets=[{'case_ids': list(cases)}], environment=env)

        def init_args(plans=None, selection=None, matrix=None):
            args = {'scope': 'REQ', 'source_read_id': 'read', 'expected_units': units, 'project_id': 'p',
                    'source': {'kind': 'file', 'reference': 'offline', 'content_hash': HASH, 'requirement_id': 'REQ'},
                    'target_matrix': matrix or [{'case_ids': (selection or {}).get('case_ids') or units, **target}]}
            if selection:
                args['selection'] = selection
            if plans is not None:
                args['reuse_plan'] = plans
            return args

        def mutate_workflow(mutator, wid='w'):
            with session_scope() as db:
                row = db.get(AgentWorkflow, ('owner', wid))
                state = deepcopy(row.state)
                mutator(state)
                row.state = state

        with patch.object(case_sources, 'owned', return_value='owner'):
            # Use the persisted receipt, not fixture sort order or a fresh source read.
            def execution(**overrides):
                return operate('owner', 'w-exec', 'get',
                               {'section': 'execution', 'case_order': 'source_desc', 'limit': 2,
                                'environment': 'pre', **overrides})
            original = make_workflow('w-exec')
            canonical = case_sources.resolve_successful_read('read', 'owner')
            mutate_workflow(lambda state: state.update(source=canonical['source']), 'w-exec')
            first = execution()
            assert [item['case_id'] for item in first['items']] == ['C00', 'C79'], first
            assert first['next_action']['source_position']['row'] == 81
            assert first['next_action']['reason_code'] == 'script_binding_missing'
            assert first['selected'] == len(original['expected_units'])
            assert execution(expected_sheet_id='tab')['next_action']['reason_code'] == 'workflow_writeback_source_mismatch'
            fixed = 'a' * 40
            make_workflow('w-exec', [dict(plan(), script_revision=fixed)])
            mutate_workflow(lambda state: state.update(source=canonical['source']), 'w-exec')
            pinned = execution()
            next_action = pinned['next_action']
            assert next_action['case_id'] == 'C00' and next_action['action'] == 'run_formal', next_action
            assert next_action['revision'] == fixed and next_action['script_targets'][0]['case_ids'] == ['C00']
            def pinned_scope(revision):
                return require_run_scope('owner', 'w-exec', project_id='p', environment='pre',
                                         targets=[{'case_ids': ['C00']}], revision=revision)
            expect(lambda: pinned_scope('b' * 40), 'workflow_reuse_plan_script_revision_mismatch')
            assert pinned_scope(fixed)['requested_units'] == ['C00']
            assert execution()['revision'] == pinned['revision']  # Readiness itself admits no task or write.
            results.append('execution view uses physical order, exposes missing script, and admits only its fixed SHA')
            batch_cases = {'C00': 'tests/REQ/C00.py'}
            batch = dict(plan(scope='batch', cases=batch_cases), selected=['C00'], script_revision=fixed)
            expect(lambda: transition(None, 'init', 'batch-unpinned',
                init_args([{k: v for k, v in batch.items() if k != 'script_revision'}]), AT),
                'workflow_reuse_plan_script_revision_invalid')
            expect(lambda: transition(None, 'init', 'batch-no-read',
                init_args([{**batch, 'source': {**batch['source'], 'read_id': ''}}]), AT),
                'workflow_reuse_plan_source_mismatch')
            batch_state = make_workflow('w-exec', [batch])
            expanded = {**batch, 'selected': ['C00', 'C79'], 'case_count': 2, 'script_revision': 'b' * 40,
                        'cases': {**batch_cases, 'C79': 'tests/REQ/C79.py'}}
            changed, _ = transition(batch_state, 'init', 'w-exec', init_args([expanded]), AT)
            assert changed['expected_units'] == batch_state['expected_units']
            replaced = {**expanded, 'cases': {**expanded['cases'], 'C00': 'tests/REQ/replaced.py'}}
            expect(lambda: transition(batch_state, 'init', 'w-exec', init_args([replaced]), AT),
                   'workflow_reuse_plan_locked')
            mutate_workflow(lambda state: state.update(source=canonical['source']), 'w-exec')
            assert execution()['next_action']['script_targets'][0]['case_ids'] == ['C00']
            assert pinned_scope(fixed)['selected_units'] == sorted(units)
            expect(lambda: require_run_scope('owner', 'w-exec', project_id='p', environment='pre',
                targets=[{'case_ids': ['C79']}], revision=fixed), 'workflow_reuse_plan_incomplete')
            expect(lambda: pinned_scope('b' * 40), 'workflow_reuse_plan_script_revision_mismatch')
            mutate_workflow(lambda state: state['reuse_plan']['envs']['pre'].update(script_revision=''), 'w-exec')
            expect(lambda: pinned_scope(fixed), 'workflow_batch_reuse_binding_incomplete')
            results.append('explicit pinned batch dispatches implemented rows without shrinking locked coverage')
            receipt = dict(executed=True, judged=True, evidence_bound=True, receipt_id='r', task_id='t',
                           finished_at=AT, status='failed', disposition='product_mismatch')
            position = {'sheet_id': 'tab', 'row': 81}
            source_info = {'kind': 'sheets', 'sheet_id': 'tab', 'spreadsheet_token': 's'}
            assert _writeback([receipt], position, source_info)['verdict'] == 'failed'
            assert _writeback([dict(receipt, status='passed', disposition='verified')], position, source_info)['verdict'] == 'passed'
            assert not _writeback([receipt, dict(receipt, judged=False)], position, source_info)
            assert not _writeback([receipt, dict(receipt, status='failed', disposition='script_repair')], position, source_info)
            assert not _writeback([receipt], dict(position, sheet_id='other'), source_info)
            assert not _writeback([receipt], position, dict(source_info, kind='file'))
            results.append('writeback excludes unjudged, technical, wrong-sheet and non-sheet results')

            # 4. A plan bound to a different source digest is rejected both when
            # recorded and again immediately before dispatch.
            expect(lambda: transition(None, 'init', 'w-bad-hash', init_args([plan(content='d' * 64)]), AT),
                   'workflow_reuse_plan_source_mismatch')
            make_workflow('w', [plan()])
            mutate_workflow(lambda state: state['reuse_plan']['envs']['pre']['source'].update(content_sha256='d' * 64))
            expect(lambda: scope(), 'workflow_reuse_plan_source_mismatch')
            results.append('reuse plan hash mismatch rejected at init and dispatch')

            # 5. A 31-case plan cannot be relabeled as full or authorize 80 cases.
            expect(lambda: transition(None, 'init', 'w-bad-scope', init_args([dict(plan(), scope='smoke')]), AT),
                   'workflow_reuse_plan_scope_mismatch')
            make_workflow('w', [plan()])
            mutate_workflow(lambda state: state['reuse_plan']['envs']['pre'].update(
                cases={u: f'tests/REQ/{u}.py' for u in subset31}, case_count=31))
            expect(lambda: scope(), 'workflow_reuse_plan_incomplete')
            results.append('31-case plan rejected at init and for 80-case dispatch')

            # 6. The plan must exist for the dispatch environment itself.
            expect(lambda: transition(None, 'init', 'w-bad-env', init_args([plan(env='test')]), AT),
                   'workflow_reuse_plan_env_mismatch')
            make_workflow('w', [plan()])
            mutate_workflow(lambda state: state['reuse_plan']['envs'].update(test=state['reuse_plan']['envs'].pop('pre')))
            expect(lambda: scope(env='pre'), 'workflow_reuse_plan_env_mismatch')
            results.append('plan env mismatch rejected at init and dispatch')

            # 7. A smoke workflow may be promoted to full in place, but full scope
            # can never be narrowed after the fact.
            smoke_plan = plan(scope='smoke')
            smoke_state = make_workflow('w', [smoke_plan],
                                        selection={'kind': 'smoke', 'case_ids': subset31, 'reason': 'smoke'})
            promoted, _ = transition(smoke_state, 'init', 'w', init_args([plan()], selection={'kind': 'full'}), AT)
            assert promoted['selection']['kind'] == 'full'
            assert promoted['reuse_plan']['envs']['pre']['case_count'] == 80
            assert set(promoted['target_matrix'][0]['case_ids']) == set(units)
            try:
                transition(promoted, 'init', 'w', init_args([smoke_plan],
                           selection={'kind': 'smoke', 'case_ids': subset31, 'reason': 'narrow'}), AT)
            except ValueError as exc:
                assert 'selection differs' in str(exc), str(exc)
            else:
                raise AssertionError('full -> smoke must be refused')
            results.append('smoke->full allowed, full->smoke refused')

            # 8. No machine-generated reuse plan means no dispatch.
            make_workflow('w', None)
            expect(lambda: scope(), 'workflow_reuse_plan_required')
            results.append('dispatch without reuse plan rejected')

            # 9. A plan computed from another receipt read is a different source
            # identity even when the content digest happens to match.
            expect(lambda: transition(None, 'init', 'w-other-read', init_args([plan(read_id='older-read')]), AT),
                   'workflow_reuse_plan_source_mismatch')
            make_workflow('w', [plan()])
            mutate_workflow(lambda state: state['reuse_plan']['envs']['pre']['source'].update(read_id='older-read'))
            expect(lambda: scope(), 'workflow_reuse_plan_source_mismatch')
            results.append('reuse plan read_id mismatch rejected at init and dispatch')

            # 10. A plan whose unit list is a subset of the locked source cannot
            # authorize the full requirement (the 31/80 failure mode again).
            expect(lambda: transition(None, 'init', 'w-few-units', init_args([plan(plan_units=subset31)]), AT),
                   'workflow_reuse_plan_source_mismatch')
            make_workflow('w', [plan()])
            mutate_workflow(lambda state: state['reuse_plan']['envs']['pre']['source'].update(expected_units=subset31))
            expect(lambda: scope(), 'workflow_reuse_plan_source_mismatch')
            results.append('reuse plan expected_units subset rejected at init and dispatch')

            # 11. range_rows may be null only when the receipt read_id and the
            # full unit list prove the range; a null alone proves nothing.
            assert make_workflow('w-null-range', [plan()])
            no_receipt_proof = plan(read_id='', plan_units=[])
            no_receipt_proof['source']['range_rows'] = None
            expect(lambda: transition(None, 'init', 'w-null-range', init_args([no_receipt_proof]), AT),
                   'workflow_reuse_plan_source_mismatch')
            results.append('null range_rows requires receipt-bound plan')

            # 12. A workflow that locked 31 of the 80 receipt units is refused
            # at dispatch, even if the init-time receipt check was bypassed or
            # the workflow predates it. The receipt stays the only case list.
            legacy_args = {'scope': 'REQ', 'source_read_id': 'read', 'expected_units': subset31,
                           'project_id': 'p',
                           'source': {'kind': 'file', 'reference': 'offline', 'content_hash': HASH,
                                      'requirement_id': 'REQ'},
                           'target_matrix': [{'case_ids': subset31, **target}]}
            legacy_state = transition(None, 'init', 'w-legacy31', legacy_args, AT)[0]
            assert legacy_state['expected_units'] == subset31
            legacy_state['obligation_index'] = {u: [] for u in subset31}
            legacy_state['verification_plans'] = {u: {'x': 1} for u in subset31}
            legacy_state['reuse_plan'] = {'envs': {'pre': plan(scope='smoke', cases={u: f'tests/REQ/{u}.py' for u in subset31})}}
            with session_scope() as db:
                db.add(AgentWorkflow(owner_user_id='owner', workflow_id='w-legacy31',
                                     state=deepcopy(legacy_state), revision=0, updated_at=AT))
            expect(lambda: scope('w-legacy31'), 'workflow_scope_source_mismatch')
            results.append('workflow locked 31/80 rejected at dispatch')

            # 13. Shrinking a full workflow's stored scope, obligations and
            # plans down to 31 together is still caught: the lock must equal
            # the receipt, not merely be internally consistent.
            make_workflow('w31', [plan()])
            mutate_workflow(lambda state: state.update(
                expected_units=subset31,
                obligation_index={u: [] for u in subset31},
                verification_plans={u: {'x': 1} for u in subset31},
                reuse_plan={'envs': {'pre': plan(scope='smoke')}}), wid='w31')
            expect(lambda: scope('w31'), 'workflow_scope_source_mismatch')
            results.append('mutated workflow scope 31/80 rejected at dispatch')

    for result in results:
        print('PASS', result)
    print('PASS all %d unique-source/reuse-plan gate scenarios' % len(results))


if __name__ == '__main__':
    main()
