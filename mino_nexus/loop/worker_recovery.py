"""Recover only original durable attempts; uncertain dispatch never creates one."""
from mino_nexus.casework import run_store
from mino_nexus.resources import scout_record_store as records


def _matching_record(indexed, case):
    return next((row for row in indexed
                 if row['session_id'] == case.get('report_run_id')
                 and row['payload'].get('execution_unit_id') == case.get('execution_unit_id')
                 and row['case_id'] == case.get('case_id') and row['sn'] == case.get('sn')), None)


def _closeout_status(run_id, latest):
    failed = (int(latest.get('failed') or 0) + int(latest.get('blocked') or 0)
              + int(latest.get('declined') or 0) + int(latest.get('skipped') or 0))
    return 'cancelled' if run_store.cancel_requested(run_id) else ('failed' if failed else 'done')


def reconcile(run_id, checkpoint):
    from mino_nexus.casework.worker_checkpoint import owns
    from mino_nexus.loop.scout_record_tasks import wait_attempt
    from mino_nexus.core.execution_pulse import active, cursor, GROUPS_PER_PULSE, require_current
    doc = run_store.get(run_id) or {}
    indexed = records.for_task(run_id)
    all_cases = doc.get('cases') or []
    prior_units = set(checkpoint['units']) if isinstance(checkpoint.get('units'), list) else None
    candidates = [case for case in all_cases
                  if prior_units is None or case.get('execution_unit_id') in prior_units
                  or _matching_record(indexed, case) is not None]
    cases = candidates
    if active() and cases:
        offset = cursor() % len(cases)
        cases = (cases[offset:] + cases[:offset])[:GROUPS_PER_PULSE]
    pending_sns: set[str] = set()
    isolated_sns: set[str] = set()
    for case in cases:
        require_current()
        if not owns(run_id, checkpoint):
            return {'pending_sns': pending_sns, 'isolated_sns': isolated_sns, 'has_unstarted': False, 'finished': False}
        sn = str(case.get('sn') or doc.get('sn') or '')
        row = _matching_record(indexed, case)
        if row:
            # Existing submission_fence / legacy_never_submitted governs the
            # original attempt, including unknown-send read-only reconciliation.
            outcome = wait_attempt(row)
            if outcome.get("execution_pending"):
                pending_sns.add(sn)
                continue
            continue
        # A terminal case projection is not rewritten merely because its
        # receipt index is unavailable. It is not a release proof either.
        if case.get('status') in run_store._CASE_TERMINAL:
            continue
        if prior_units is not None and case['execution_unit_id'] not in prior_units:
            continue  # Explicit per-unit no-entry proof; preserve pending state.
        isolated_sns.add(sn)
        with run_store.locked():
            if not owns(run_id, checkpoint):
                return {'pending_sns': pending_sns, 'isolated_sns': isolated_sns, 'has_unstarted': False, 'finished': False}
            latest = run_store.get(run_id)
            if not run_store.task_is_live(latest):
                return {'pending_sns': pending_sns, 'isolated_sns': isolated_sns, 'has_unstarted': False, 'finished': False}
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
    latest = run_store.get(run_id) or {}
    indexed = records.for_task(run_id)
    for row in indexed:
        if row['status'] not in records.TERMINAL:
            pending_sns.add(str(row.get('sn') or latest.get('sn') or ''))
    for guard in (latest.get('write_safety') or {}).values():
        if isinstance(guard, dict) and guard.get('reason_code') == 'coordinator_dispatch_unconfirmed':
            isolated_sns.add(str(guard.get('sn') or latest.get('sn') or ''))
    # Non-empty, complete original receipt coverage is required for closeout.
    # A terminal projection with no index is preserved but cannot prove release.
    covered = {row['payload'].get('execution_unit_id') for row in indexed
               if row['status'] in records.TERMINAL and row['summary'].get('sealed') is True
               and any(case.get('report_run_id') == row['session_id'] and case.get('case_id') == row['case_id']
                       and case.get('sn') == row['sn']
                       and case.get('execution_unit_id') == row['payload'].get('execution_unit_id')
                       for case in latest.get('cases', []))}
    finished = False
    if (indexed and owns(run_id, checkpoint) and run_store.task_is_live(latest)
            and all(row['status'] in records.TERMINAL for row in indexed)
            and all(case['execution_unit_id'] in covered for case in latest.get('cases', []))):
        from mino_nexus.loop.observe.agent_stream import emit_testing_task
        from mino_nexus.loop.observe.persist_run_finish import persist_run_finish
        status = _closeout_status(run_id, latest)
        done_doc = run_store.finish(run_id, status=status, error=latest.get('error') or '', release=False)
        persist_run_finish(done_doc)
        emit_testing_task({
            'event': 'task_finished',
            'run_id': run_id,
            'task_id': run_id,
            'status': done_doc.get('status'),
            'app_id': str(latest.get('app_id') or ''),
        })
        finished = True
    has_unstarted = bool(
        not finished
        and prior_units is not None
        and run_store.task_is_live(latest)
        and any(case.get('status') not in run_store._CASE_TERMINAL
                and case.get('execution_unit_id') not in prior_units
                for case in latest.get('cases') or [])
    )
    return {
        'pending_sns': pending_sns,
        'isolated_sns': isolated_sns,
        'has_unstarted': has_unstarted,
        'finished': finished,
    }
