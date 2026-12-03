#!/usr/bin/env python3
"""Offline regression checks for budget projections and recoverable history growth."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_nexus.contract.agent_workflow import transition, summary
from mino_nexus.contract.testing_lifecycle import update
from mino_nexus.contract.testing_plan import run_budget_exhausted
from mino_nexus.contract.workflow_dependencies import update as dependency_update

NOW = '2026-12-03T00:00:00Z'


class BudgetReviewTests(unittest.TestCase):
    def state(self, **extra):
        return transition(None, 'init', 'fixture', {
            'scope': 'offline budget review', 'source_read_id': 'fixture-read',
            'expected_units': ['A'],
            'target_matrix': [{'case_ids': ['A'], 'app_id': 'fixture-app', 'platform': 'web',
                               'environment': 'test', 'surface': '', 'build': ''}],
            'source': {'kind': 'fixture', 'reference': 'offline', 'content_hash': 'b' * 64},
            **extra}, NOW)[0]

    def adjust(self, **fields):
        return {'action': 'adjust_budget', 'request_id': 'adjust', 'expected_revision': 0,
                'reference': 'fixture-decision', 'note': 'Preserve original scope and history', **fields}

    def start(self, state, name='attempt'):
        return transition(state, 'start', 'fixture', {'attempt_id': name, 'unit': 'A',
            'stage': 'authoring', 'action': 'Inspect original fixture', 'evidence': [name],
            'writes': False}, NOW)

    def test_reference_counters_never_report_hard_zero(self):
        state = self.state()
        for index in range(8):
            state, reply = self.start(state, str(index))
            self.assertTrue(reply['allowed'])
            state['attempts'][-1].update(outcome='progress', finished_at=NOW)
        view = summary(state, NOW)
        self.assertIsNone(reply['stage_remaining'])
        self.assertIsNone(reply['total_remaining'])
        self.assertIsNone(view['total_remaining'])
        self.assertIsNone(view['units'][0]['stages']['authoring']['remaining'])
        self.assertEqual(view['units'][0]['stages']['authoring']['reference_remaining'], 0)

    def test_explicit_limits_and_adjusted_projection_agree(self):
        state = self.state(stage_budget=1, total_budget=4)
        state, reply = self.start(state)
        self.assertEqual(reply['stage_remaining'], 0)
        state['attempts'][-1].update(outcome='progress', finished_at=NOW)
        self.assertFalse(self.start(state, 'blocked')[1]['allowed'])
        original = deepcopy(state)
        state, view = transition(state, 'execution', 'fixture', {'execution': self.adjust(
            stage_budget=8, total_budget=20)}, NOW)
        self.assertEqual(view['total_remaining'], 19)
        self.assertEqual(view['units'][0]['stages']['authoring']['remaining'], 7)
        self.assertEqual(state['attempts'], original['attempts'])
        self.assertEqual(state['source'], original['source'])
        state, reply = self.start(state, 'continued')
        self.assertEqual(reply['stage_remaining'], 6)
        self.assertEqual(reply['total_remaining'], 18)

    def test_unlimited_override_keeps_legacy_counts(self):
        state = self.state(stage_budget=1, total_budget=4)
        state, _ = transition(state, 'execution', 'fixture', {'execution': self.adjust(
            stage_budget=None, total_budget=None)}, NOW)
        self.assertEqual(state['stage_budget'], 1)
        self.assertIsNone(summary(state, NOW)['total_remaining'])

    def test_old_states_remain_hard(self):
        state = self.state(stage_budget=1, total_budget=4)
        state.pop('hard_attempt_budget_fields')
        state, _ = self.start(state)
        state['attempts'][-1].update(outcome='progress', finished_at=NOW)
        self.assertFalse(self.start(state, 'legacy')[1]['allowed'])

    def test_control_history_does_not_disable_pause_or_adjustment(self):
        state = self.state()
        state['testing_plan'] = {'parts': [{'part_id': 'suite'}]}
        state['testing_control'] = {'status': 'running', 'revision': 1000, 'history': [
            {'request_id': str(i), 'request_hash': str(i)} for i in range(1000)]}
        payload = self.adjust(total_budget=None, expected_revision=1000)
        update(state, payload, NOW)
        once = deepcopy(state)
        update(state, payload, NOW)
        self.assertEqual(state, once)
        update(state, {'action': 'pause', 'request_id': 'pause', 'expected_revision': 1001,
                       'note': 'fixture pause'}, NOW)
        self.assertEqual(state['testing_control']['status'], 'paused')
        self.assertEqual(len(state['testing_control']['history']), 1002)
        with self.assertRaisesRegex(ValueError, 'revision_conflict'):
            update(state, {**payload, 'request_id': 'stale'}, NOW)
        self.assertEqual(state['testing_control']['status'], 'paused')

    def test_cancelled_state_is_not_resumed_by_adjustment(self):
        state = self.state()
        state['testing_control'] = {'status': 'cancelled', 'revision': 0, 'history': []}
        update(state, self.adjust(total_budget=None), NOW)
        self.assertEqual(state['testing_control']['status'], 'cancelled')

    def test_invalid_adjustment_does_not_mutate_transition_input(self):
        state = self.state()
        original = deepcopy(state)
        with self.assertRaises(ValueError):
            transition(state, 'execution', 'fixture', {'execution': self.adjust(
                stage_budget=None, total_budget=False)}, NOW)
        self.assertEqual(state, original)

    def test_full_run_cap_is_explicit_and_null_override_is_effective(self):
        part = {'part_id': 'suite'}
        contexts = [{'full_manifest': True}] * 101
        self.assertFalse(run_budget_exhausted({}, part, contexts, full=True))
        part['max_full_runs'] = 3
        self.assertTrue(run_budget_exhausted({}, part, contexts, full=True))
        state = {'testing_control': {'run_budgets': {'suite': None}}}
        self.assertFalse(run_budget_exhausted(state, part, contexts, full=True))
        self.assertFalse(run_budget_exhausted({}, part, contexts, full=False))

    def test_large_summary_keeps_budget_cas_recovery_identity(self):
        from mino_nexus.contract.workflow_paging import compact
        state = self.state()
        state, view = transition(state, 'execution', 'fixture', {'execution': self.adjust(
            stage_budget=None, total_budget=None)}, NOW)
        view['padding'] = 'x' * 300000
        reduced = compact(view)
        self.assertEqual(reduced['budget_control'], view['budget_control'])
        self.assertEqual(reduced['budget_control']['revision'], 1)
        self.assertIsNone(reduced['total_remaining'])
        self.assertFalse(reduced['response_complete'])
        self.assertNotIn('padding', reduced)

    def test_impact_and_diagnosis_history_do_not_disable_new_evidence(self):
        state = self.state()
        state['testing_plan'] = {'parts': [{'part_id': 'suite'}]}
        state['testing_impacts'] = [{'change_id': str(i)} for i in range(1000)]
        update(state, {'action': 'impact', 'request_id': 'new-impact', 'expected_revision': 0,
            'change_id': 'new', 'reference': 'fixture-source', 'affected_units': ['A'],
            'unknown_units': [], 'reason': 'New reviewed change'}, NOW)
        self.assertEqual(len(state['testing_impacts']), 1001)
        state['testing_diagnoses'] = [{'diagnosis_id': str(i)} for i in range(1000)]
        state['task_contexts'] = {'original': {'plan_part_id': 'suite'}}
        state['testing_run_receipts'] = {'original': [{'receipt_id': 'proof', 'evidence_bound': True}]}
        update(state, {'action': 'diagnosis', 'request_id': 'new-diagnosis', 'expected_revision': 1,
            'diagnosis_id': 'new', 'part_id': 'suite', 'task_id': 'original', 'evidence': ['proof'],
            'category': 'unknown', 'observation': 'Fixture observation', 'hypothesis': 'Needs review',
            'repair_commit': '', 'changes_expectations': False, 'review_ref': '', 'retest_run_id': ''}, NOW)
        self.assertEqual(len(state['testing_diagnoses']), 1001)
        self.assertEqual(state['testing_diagnoses'][-1]['confirmation'], 'hypothesis_not_product_verdict')

    def test_calibration_change_history_keeps_cas_and_idempotence(self):
        from mino_nexus.contract.workflow_calibration import change, dependency_key
        dependency = {'kind': 'code', 'reference': 'fixture-source', 'content_hash': 'a' * 64}
        state = {'calibration_changes': [{'request_id': str(i)} for i in range(1000)],
                 'calibration_dependencies': {dependency_key(dependency): 'b' * 64}}
        raw = {'request_id': 'new', 'dependency': dependency, 'expected_hash': 'b' * 64,
               'evidence': ['fixture-proof']}
        result = change(state, raw, NOW, 'fixture-owner')
        self.assertEqual(len(state['calibration_changes']), 1001)
        self.assertEqual(change(state, raw, NOW, 'fixture-owner'), result)
        with self.assertRaisesRegex(ValueError, 'revision_conflict'):
            change(state, {**raw, 'request_id': 'stale'}, NOW, 'fixture-owner')

    def test_dependency_history_does_not_block_real_recovery(self):
        state = self.state()
        raw = {'dependency_id': 'fixture-dependency', 'request_id': 'first',
               'expected_revision': 0, 'unit': 'A', 'kind': 'preparation', 'status': 'waiting'}
        dependency_update(state, {'dependency': raw}, NOW)
        entry = state['dependencies'][0]
        entry['history'] = [{'request_id': str(i), 'payload': {}} for i in range(100)]
        entry['revision'] = 100
        ready = {**raw, 'request_id': 'ready', 'expected_revision': 100,
                 'status': 'ready', 'evidence': ['fixture-new-evidence']}
        result = dependency_update(state, {'dependency': ready}, NOW)
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(len(result['history']), 101)
        self.assertEqual(dependency_update(state, {'dependency': ready}, NOW), result)


if __name__ == '__main__':
    unittest.main()
