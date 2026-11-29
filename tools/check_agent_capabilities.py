"""Disposable-database capability contract smoke; never a live business-test verdict."""
import json
import os
import sys
import tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def run():
    with tempfile.TemporaryDirectory(prefix='mino-nexus-capabilities-') as temporary:
        os.environ['MINO_NEXUS_DATA_DIR'] = temporary
        os.environ['MINO_NEXUS_DEV_DATA_DIR'] = temporary
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.casework import run_store
        from mino_nexus.casework.data_matrix import expand, validate
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.core import protocol as P
        assert DB_PATH.resolve().parent == Path(temporary).resolve()
        ensure_db()
        def reject(action, reason):
            try: action()
            except ValueError as exc: assert reason in str(exc), str(exc)
            else: raise AssertionError('accepted invalid input: ' + reason)
        source = [{'case_id': 'C1', 'script_path': 'tests/REQ/C1.py', 'steps': ['Read API'], 'expected': ['Correct result'], 'inputs': {'shared': True}}]
        matrix = {'C1': [{'id': 'first', 'inputs': {'number': 1}}, {'id': 'second', 'inputs': {'number': 2}}]}
        rows = expand(source, matrix)
        assert rows[0]['inputs'] == {'shared': True, 'number': 1} and source[0]['inputs'] == {'shared': True}
        reject(lambda: validate({'C1': [{'id': 'same', 'inputs': {}}, {'id': 'same', 'inputs': {}}]}), 'case_matrix_row_invalid')
        reject(lambda: expand(source, {'missing': [{'id': 'x', 'inputs': {}}]}), 'case_matrix_target_unknown')
        reject(lambda: expand(source, {**matrix, 'tests/REQ/C1.py': matrix['C1']}), 'case_matrix_target_ambiguous')
        reject(lambda: expand(source * 10001, {}), 'case_matrix_too_large')
        cases = [run_store.seed_case('matrix-run', row, i, sn='web:fixture') for i, row in enumerate(rows)]
        assert len({row['execution_unit_id'] for row in cases}) == len({row['report_run_id'] for row in cases}) == 2
        doc = {'run_id': 'matrix-run', 'owner_user_id': 'fixture-owner', 'app_id': 'app-fixture', 'status': 'running',
               'started_at': '2026-11-29T00:00:00+00:00', 'platform': 'web', 'cases': cases, 'case_matrix': matrix}
        with execution_user('fixture-owner'):
            # Seed synthetic state directly into this disposable DB, not device admission.
            with session_scope() as db: db.add(run_store._run_row(doc))
            reject(lambda: run_store.patch_case('matrix-run', 'C1', target_sn='web:fixture', status='fail'), 'execution_unit_ambiguous')
            first = run_store.patch_case('matrix-run', 'C1', target_sn='web:fixture', execution_unit_id=cases[0]['execution_unit_id'], status='fail')
            assert [row['status'] for row in first['cases']] == ['fail', 'pending']
            second = run_store.patch_case('matrix-run', 'C1', target_sn='web:fixture', execution_unit_id=cases[1]['execution_unit_id'], status='blocked')
            assert [row['status'] for row in second['cases']] == ['fail', 'blocked']
            second['status'] = 'done'; run_store.put(second)
            index = {'status': 'ready', 'location': 'scout_library', 'report_id': 'report-fixture', 'sealed': True, 'html_sha256': 'a'*64}
            run_store.patch_report_index('matrix-run', index)
            assert run_store.get('matrix-run')['allure_report'] == index
            run_store._LIVE.clear()
            assert run_store.get('matrix-run')['allure_report'] == index
            with session_scope() as db:
                stored = db.get(AppRegressionRun, 'matrix-run').payload
                assert stored['status'] == 'done' and [r['status'] for r in stored['cases']] == ['fail', 'blocked']
                assert 'index.html' not in json.dumps(stored)
            reject(lambda: run_store.patch_report_index('matrix-run', {'html': '<html>private report</html>'}), 'report_index_invalid')
            stale = {**second, 'allure_report': {'html': 'bad'}}
            run_store.put(stale)
            assert run_store.get('matrix-run')['allure_report'] == index
        with execution_user('another-owner'):
            assert run_store.get('matrix-run') is None
            try: run_store.patch_report_index('matrix-run', index)
            except KeyError: pass
            else: raise AssertionError('cross-owner report update accepted')
        payload = P.ScriptRun(run_id='run', session_id='s', case_id='C1', sn='web:fixture', platform='web', repo_url='https://example.invalid/repo.git',
                              execution_unit_id='unit1', matrix_variant_id='first', owner_user_id='node-owner', testing_owner_user_id='request-owner')
        loaded = P.load_script_run(P.dump_script_run(payload))
        assert loaded.testing_owner_user_id == 'request-owner' and loaded.matrix_variant_id == 'first'
        print(json.dumps({'ok': True, 'matrix_instances': 2, 'checks': ['row_expansion', 'input_merge', 'duplicate_row_rejection', 'target_scope',
                'size_bound', 'independent_instance_identity', 'ambiguous_projection_rejection', 'independent_verdicts',
                'closed_task_report_index', 'cache_consistency', 'verdict_immutability', 'nexus_index_only', 'owner_isolation', 'protocol_roundtrip']}))


if __name__ == '__main__':
    run()
