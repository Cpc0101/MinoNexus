"""Recover only original durable attempts; uncertain dispatch never creates one."""
from mino_nexus.casework import run_store
from mino_nexus.resources import scout_record_store as records


def reconcile(run_id, checkpoint):
    from mino_nexus.casework.worker_checkpoint import owns
    from mino_nexus.loop.scout_record_tasks import wait_attempt
    doc = run_store.get(run_id)
    indexed = records.for_task(run_id)
    for case in doc.get('cases') or []:
        if not owns(run_id, checkpoint):
            return
        row = next((row for row in indexed
                    if row['session_id'] == case.get('report_run_id')
                    and row['payload'].get('execution_unit_id') == case.get('execution_unit_id')
                    and row['case_id'] == case.get('case_id') and row['sn'] == case.get('sn')), None)
        if row:
            # Existing submission_fence / legacy_never_submitted governs the
            # original attempt, including unknown-send read-only reconciliation.
            wait_attempt(row)
            continue
        with run_store._LOCK:
            if not owns(run_id, checkpoint):
                return
            latest = run_store.get(run_id)
            if not run_store.task_is_live(latest):
                return
            unit = case['execution_unit_id']
            latest.setdefault('write_safety', {})['coordinator:' + unit] = dict(
                state='isolated', sn=case.get('sn'), case_id=case['case_id'],
                execution_unit_id=unit, reason_code='coordinator_dispatch_unconfirmed', stop_confirmed=False)
            run_store.put(latest)
            run_store.patch_case(run_id, case['case_id'], target_sn=case.get('sn'), execution_unit_id=unit,
                                 status='blocked', execution_started='unknown', resource_isolated=True,
                                 reason_code='coordinator_dispatch_unconfirmed',
                                 summary='协调器派发边界已越过但原回执缺失，未重投，保留资源隔离')
    latest = run_store.get(run_id)
    # Other/old unmatched active receipts are not ours to cancel or settle.
    if (owns(run_id, checkpoint) and run_store.task_is_live(latest) and all(row['status'] in records.TERMINAL for row in records.for_task(run_id))):
        run_store.finish(run_id, status='done', release=False)
