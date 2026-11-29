"""Disposable SQLite cross-process report generations and owner-scoped recovery pages."""
import json
import multiprocessing
import os
import sys
import tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def reserve(root, output):
    os.environ['MINO_NEXUS_DATA_DIR'] = os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
    import mino_nexus.startup
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.casework.run_store import begin_report_generation
    with execution_user('owner'): output.put(begin_report_generation('report-run'))


def run():
    with tempfile.TemporaryDirectory(prefix='mino-report-generations-') as root:
        os.environ['MINO_NEXUS_DATA_DIR'] = os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup
        from mino_nexus.core.database import ensure_db, session_scope
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.casework import run_store as runs
        from mino_nexus.resources import scout_record_store as records
        from mino_nexus.models.scout_record import ScoutRecord
        from mino_nexus.loop.allure_reports import read
        ensure_db()
        with execution_user('owner'):
            doc = {'run_id':'report-run','owner_user_id':'owner','app_id':'fixture','status':'done','platform':'web','cases':[]}
            with session_scope() as db:
                db.add(runs._run_row(doc))
                for n in range(5):
                    db.add(ScoutRecord(session_id=f's{n}',attempt_id=f'a{n}',task_id=f'task{n}',owner_user_id='other' if n==4 else 'owner',
                        node_id='node2' if n==3 else 'node1',case_id='C1',sn='webfixture',status='pass',summary={'sealed':True},updated_at='2026-11-29'))
            assert records.sealed_task_ids_for_node('node1',limit=2) == ['task0','task1']
            assert records.sealed_task_ids_for_node('node1',after='task1',limit=2) == ['task2']
            first = runs.begin_report_generation('report-run'); second = runs.begin_report_generation('report-run')
            new = {'status':'ready','report_id':'report-new','location':'scout_library','sealed':True,'source_count':2,'missing_units':[]}
            runs.patch_report_index('report-run',new,generation=second)
            old = {**new,'report_id':'report-old','source_count':1,'missing_units':['unit2']}
            assert runs.patch_report_index('report-run',old,generation=first)['allure_report'] == new
            third = runs.begin_report_generation('report-run')
            assert runs.patch_report_index('report-run',old,generation=third)['allure_report'] == new
            assert runs.patch_report_index('report-run',{'status':'unavailable'},generation=third)['allure_report'] == new
            runs._LIVE.clear(); assert runs.get('report-run')['allure_report'] == new
            try: read('report-run','index.html','report-old')
            except ValueError as exc: assert str(exc)=='report_generation_changed'
            else: raise AssertionError('unpinned download accepted')
        ctx = multiprocessing.get_context('spawn'); queue = ctx.Queue()
        jobs = [ctx.Process(target=reserve,args=(root,queue)) for _ in range(8)]
        for job in jobs: job.start()
        for job in jobs:
            job.join(30); assert job.exitcode==0
        generations = sorted(queue.get(timeout=3) for _ in jobs)
        assert generations == list(range(4,12)), generations
        with execution_user('other'):
            try: runs.begin_report_generation('report-run')
            except KeyError: pass
            else: raise AssertionError('cross-owner generation reservation accepted')
            assert records.sealed_task_ids_for_node('node1') == ['task4']
        print(json.dumps({'ok':True,'checks':['cross_process_monotonic_generation','stale_publication_rejected','coverage_downgrade_rejected',
            'sealed_report_preserved_on_error','immutable_download_pin','cache_reload','recovery_pagination','owner_isolation']}))


if __name__ == '__main__': run()
