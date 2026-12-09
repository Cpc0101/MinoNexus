"""Recover only original durable attempts; uncertain dispatch never creates one."""
from mino_nexus.casework import run_store
from mino_nexus.resources import scout_record_store as records


def reconcile(run_id, checkpoint):
    from mino_nexus.casework.worker_checkpoint import owns
    from mino_nexus.loop.scout_record_tasks import wait_attempt
    from mino_nexus.core.execution_pulse import active, cursor, GROUPS_PER_PULSE, require_current
    doc = run_store.get(run_id)
    indexed = records.for_task(run_id)
    cases = doc.get('cases') or []
    if active() and cases:
        offset = cursor() % len(cases)
        cases = (cases[offset:] + cases[:offset])[:GROUPS_PER_PULSE]
    for case in cases:
        require_current()
        if not owns(run_id, checkpoint):
            return
        row = next((row for row in indexed
                    if row['session_id'] == case.get('report_run_id')
                    and row['payload'].get('execution_unit_id') == case.get('execution_unit_id')
                    and row['case_id'] == case.get('case_id') and row['sn'] == case.get('sn')), None)
        if row:
            # Existing submission_fence / legacy_never_submitted governs the
            # original attempt, including unknown-send read-only reconciliation.
            outcome = wait_attempt(row)
            if outcome.get("execution_pending"):
                continue
            continue
        # A terminal case projection is not rewritten merely because its
        # receipt index is unavailable. It is not a release proof either.
        if case.get('status') in run_store._CASE_TERMINAL:
            continue
        if isinstance(checkpoint.get('units'), list) and case['execution_unit_id'] not in checkpoint['units']:
            continue  # Explicit per-unit no-entry proof; preserve pending state.
        with run_store._LOCK:
            if not owns(run_id, checkpoint):
                return
            latest = run_store.get(run_id)
            if not run_store.task_is_live(latest):
                return
            unit = case['execution_unit_id']
            guard = dict(
                state='isolated', sn=case.get('sn'), case_id=case['case_id'],
                execution_unit_id=unit, reason_code='coordinator_dispatch_unconfirmed', stop_confirmed=False)
            guards = latest.setdefault('write_safety', {})
            if guards.get('coordinator:' + unit) != guard:
                guards['coordinator:' + unit] = guard
                run_store.put(latest)
            run_store.patch_case(run_id, case['case_id'], target_sn=case.get('sn'), execution_unit_id=unit,
                                 status='blocked', execution_started='unknown', resource_isolated=True,
                                 reason_code='coordinator_dispatch_unconfirmed',
                                 summary='协调器派发边界已越过但原回执缺失，未重投，保留资源隔离')
    require_current()
    latest = run_store.get(run_id)
    indexed = records.for_task(run_id)
    # Non-empty, complete original receipt coverage is required for closeout.
    # A terminal projection with no index is preserved but cannot prove release.
    covered = {row['payload'].get('execution_unit_id') for row in indexed
               if row['status'] in records.TERMINAL and row['summary'].get('sealed') is True
               and any(case.get('report_run_id') == row['session_id'] and case.get('case_id') == row['case_id']
                       and case.get('sn') == row['sn']
                       and case.get('execution_unit_id') == row['payload'].get('execution_unit_id')
                       for case in latest.get('cases', []))}
    if (indexed and owns(run_id, checkpoint) and run_store.task_is_live(latest)
            and all(row['status'] in records.TERMINAL for row in indexed)
            and all(case['execution_unit_id'] in covered for case in latest.get('cases', []))):
        run_store.finish(run_id, status='done', release=False)
