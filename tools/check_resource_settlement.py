#!/usr/bin/env python3
"""Disposable recovery/fault/concurrency contracts; no services or real resources."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
import subprocess
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def reject(fn, reason):
    try:
        fn()
    except (ValueError, KeyError) as exc:
        assert reason in str(exc), (reason, exc)
    else:
        raise AssertionError('accepted: ' + reason)


def main():
    with tempfile.TemporaryDirectory(prefix='nexus-settlement-') as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        from sqlalchemy import text
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        from mino_nexus.platform.identity import execution_user
        from mino_nexus.contract.ownership import bind_user, reset_user
        from mino_nexus.models.run import AppRegressionRun
        from mino_nexus.models.scout_record import ScoutRecord
        from mino_nexus.models.execution_resource import ExecutionResource, ResourceRecovery
        from mino_nexus.models.pool_account import PoolAccount
        from mino_nexus.models.resource_ops import DeviceResourceLease, ResourceAllocationLog
        from mino_nexus.models.device_reservation import DeviceReservation
        from mino_nexus.resources import scout_record_store as records, resource_settlement as settlement
        from mino_nexus.resources import pool_account_store as pool, device_resource_lease as device
        from mino_nexus.casework import execution_resources, run_store
        from mino_nexus.casework.run_resource_release import release_run_resource_holdings
        from mino_nexus.casework.run_safety_status import status
        from mino_nexus.loop.scout_resource_resolution import settle_terminal_task
        from mino_nexus.loop.lease_reaper import force_release_task_resources, reap_expired_account_leases

        def seed(name, *, unknown=False, write=False):
            sn, sid, aid, attempt, unit = 'sn-' + name, 'scout-' + name, 'account-' + name, 'resource-' + name, 'unit-' + name
            keys = {f'device:{sn}': 7, f'account:project:{aid}': 7}
            doc = {'run_id': name, 'task_id': name, 'owner_user_id': 'owner', 'project_id': 'project',
                'app_id': 'app', 'status': 'blocked', 'platform': 'android', 'finished_at': '2026-12-01T00:00:00Z',
                'cancel_requested': True, 'cases': [{'case_id': 'case', 'execution_unit_id': unit,
                    'session_id': sid, 'attempt_id': sid, 'sn': sn, 'status': 'blocked', 'summary': 'historical verdict'}]}
            if write:
                doc['write_safety'] = {'write': {'state': 'isolated', 'attempt_id': sid, 'sn': sn,
                    'execution_unit_id': unit, 'reason_code': 'write_outcome_unknown', 'stop_confirmed': False}}
            req = {'run_id': name, 'owner': 'owner', 'sn': sn, 'project_id': 'project',
                   'execution_unit_id': unit, 'attempt_id': attempt, 'resource_epochs': keys}
            identity = {'task_id': name, 'run_id': name, 'session_id': sid, 'attempt_id': sid,
                        'owner_user_id': 'owner', 'node_id': 'original-node', 'case_id': 'case', 'sn': sn,
                        'execution_unit_id': unit, 'platform': 'android'}
            summary = {**identity, 'sealed': True, 'status': 'blocked', 'summary_version': 3,
                'execution_started': 'unknown' if unknown else 'yes', 'execution_stopped': not unknown,
                'state': 'interrupted' if unknown else 'completed', 'resource_isolated': unknown}
            with session_scope() as db:
                db.add(AppRegressionRun(run_id=name, owner_user_id='owner', app_id='app', status='blocked',
                    finished_at=doc['finished_at'], payload=doc))
                db.add(ScoutRecord(**{k: identity[k] for k in ('task_id','session_id','attempt_id','owner_user_id','node_id','case_id','sn')},
                    payload=identity, status='blocked', summary=summary, summary_version=3,
                    context={'project_id': 'project', 'resource_request': req}, updated_at='2026-12-01T00:00:00Z'))
                for key in keys:
                    db.add(ExecutionResource(resource_key=key, run_id=name, owner_user_id='owner', project_id='project',
                        execution_unit_id=unit, attempt_id=attempt, sn=sn, epoch=7, expires_at=0,
                        state='isolated' if unknown else 'held', detail={'account_id': aid} if key.startswith('account:') else {}))
                db.add(PoolAccount(id=aid, project_id='project', password='DO_NOT_EXPOSE', email='private@example.invalid',
                    lease={'run_id': name, 'session_id': sid, 'sn': sn, 'case_id': 'case',
                           'admission_unit_id': unit, 'admission_attempt_id': attempt, 'expires_at': '2000-01-01T00:00:00Z'}))
                db.add(DeviceResourceLease(sn=sn, package_id='demo.app', run_id=name, project_id='project'))
                db.add(DeviceReservation(resource_key='device:' + sn, run_id=name))
            return sid, sn, aid, keys

        def state(name):
            with session_scope() as db:
                run = db.get(AppRegressionRun, name)
                return {'resources': sorted([settlement.snapshot(row) for row in db.query(ExecutionResource).filter_by(run_id=name)],
                                            key=lambda row: row['resource_key']),
                    'lease': deepcopy(db.get(PoolAccount, 'account-' + name).lease),
                    'devices': db.query(DeviceResourceLease).filter_by(run_id=name).count(),
                    'reservations': db.query(DeviceReservation).filter_by(run_id=name).count(),
                    'logs': db.query(ResourceAllocationLog).filter_by(run_id=name, action='lease_release').count(),
                    'decisions': db.query(ResourceRecovery).filter_by(run_id=name).count(),
                    'resolution': deepcopy(run.payload.get('resource_resolution')),
                    'cases': deepcopy(run.payload['cases'])}

        with execution_user('owner'):
            sid, sn, aid, _ = seed('unknown', unknown=True, write=True)
            before = state('unknown')
            assert not records.settle_resources(records.get(sid))
            settle_terminal_task('unknown', 'owner')
            assert not execution_resources.release('unknown')
            assert not pool.clear_leases_for_run('project', 'unknown')
            assert not pool.set_account_lease('project', aid, {})
            assert not device.release_device_lease(sn, 'demo.app', 'unknown')
            assert not device.release_device_leases_for_run('unknown')
            release_run_resource_holdings(run_store.get('unknown'))
            reject(lambda: force_release_task_resources('unknown', actor='owner', reason='expired deadline'), 'stop_evidence_required')
            assert not reap_expired_account_leases(now=2_000_000_000, grace_sec=0)
            assert state('unknown') == before
            info = status('unknown')['resource_recovery']
            assert not info['timeout_release_allowed'] and info['state'] == 'held'
            assert 'write_resolution_required' in info['blocking_reasons']
            holder = next(item['holder'] for item in info['holdings'] if item['resource_kind'] == 'account')
            assert holder['resource_attempt_id'] == 'resource-unknown' and holder['epoch'] == 7
            raw = json.dumps(info)
            assert 'DO_NOT_EXPOSE' not in raw and 'private@example.invalid' not in raw
            assert any(item.get('tool_id') == 'task.write_safety_recheck' for item in info['recovery_actions'])
            foreign = bind_user('foreign')
            try:
                reject(lambda: status('unknown'), 'task_not_found')
                reject(lambda: force_release_task_resources('unknown', actor='foreign', reason='try recovery'), 'task_not_found')
            finally:
                reset_user(foreign)
            print('PASS: timeout/cancel/offline cleanup cannot release unknown writes; exact holders, blockers, actions; owner/credential boundaries')

            sid, sn, aid, _ = seed('no-ledger-unknown', unknown=True)
            with session_scope() as db:
                for resource in db.query(ExecutionResource).filter_by(run_id='no-ledger-unknown'):
                    resource.state, resource.expires_at = 'held', 2_000_000_000
            before = state('no-ledger-unknown')
            assert not records.settle_resources(records.get(sid))
            assert not execution_resources.release('no-ledger-unknown')
            assert not pool.clear_leases_for_run('project', 'no-ledger-unknown')
            assert not pool.set_account_lease('project', aid, {})
            assert not device.release_device_lease(sn, 'demo.app', 'no-ledger-unknown')
            assert not device.release_device_leases_for_run('no-ledger-unknown')
            settle_terminal_task('no-ledger-unknown', 'owner')
            assert state('no-ledger-unknown') == before
            print('PASS: missing write ledger and still-fresh fences cannot bypass original Scout stop/settlement ownership')

            sid, _, _, _ = seed('safe')
            original = state('safe')['cases']
            assert records.settle_resources(records.get(sid))
            midway = state('safe')
            assert midway['devices'] == midway['reservations'] == 1 and not midway['lease']
            assert all(row['state'] == 'released' and row['epoch'] == 8 for row in midway['resources'])
            settle_terminal_task('safe', 'owner')
            complete = state('safe')
            for _ in range(8):
                records.settle_resources(records.get(sid)); settle_terminal_task('safe', 'owner')
            assert state('safe') == complete
            assert complete['devices'] == complete['reservations'] == 0 and complete['logs'] == 1
            assert complete['decisions'] == 2, complete
            for old, new in zip(original, complete['cases'], strict=True):
                assert all(new[key] == value for key, value in old.items())
            assert status('safe')['resource_recovery']['state'] == 'released'
            print('PASS: attempt + task compensation share atomic settlement; epoch revoked once, stable receipts and exactly-once audit')

            for field, value in [('epoch', 8), ('attempt_id', 'newer'), ('execution_unit_id', 'other-unit'),
                                 ('owner_user_id', 'foreign'), ('project_id', 'other-project'), ('sn', 'other-sn'), ('run_id', 'other-task')]:
                name = 'stale-' + field
                sid, _, aid, _ = seed(name)
                with session_scope() as db:
                    setattr(db.get(ExecutionResource, 'account:project:' + aid), field, value)
                before = state(name)
                assert not records.settle_resources(records.get(sid)), field
                reject(lambda: force_release_task_resources(name, actor='owner', reason='stale stop proof'), 'resource_resolution_conflict')
                assert state(name) == before, field
            print('PASS: old stop proof cannot partially release changed attempt/unit/owner/project/SN/task/epoch sets')

            sid, _, _, _ = seed('rollback')
            before = state('rollback')
            real_commit = settlement.commit
            def fail_after_mutations(*args, **kwargs):
                real_commit(*args, **kwargs)
                raise ValueError('injected_after_release')
            with patch.object(settlement, 'commit', side_effect=fail_after_mutations):
                reject(lambda: records.settle_resources(records.get(sid)), 'injected_after_release')
                reject(lambda: settle_terminal_task('rollback', 'owner'), 'injected_after_release')
            assert state('rollback') == before
            settle_terminal_task('rollback', 'owner')
            assert state('rollback')['logs'] == state('rollback')['decisions'] == 1
            print('PASS: injected failure after device/account mutations rolls back epochs, leases, reservations, decisions and logs together')

            for n in range(4):
                name = 'race-' + str(n)
                sid, _, _, _ = seed(name)
                barrier = Barrier(12)
                def recover(i):
                    with execution_user('owner'):
                        barrier.wait(timeout=10)
                        if i % 3 == 0:
                            records.settle_resources(records.get(sid))
                        elif i % 3 == 1:
                            settle_terminal_task(name, 'owner')
                        else:
                            force_release_task_resources(name, actor='owner', reason='concurrent verified stop', request_id='same-request')
                with ThreadPoolExecutor(max_workers=12) as pool_threads:
                    list(pool_threads.map(recover, range(12)))
                final = state(name)
                assert final['logs'] == 1 and final['devices'] == final['reservations'] == 0
                assert not final['lease'] and all(row['epoch'] == 8 and row['state'] == 'released' for row in final['resources'])
                assert final['decisions'] in {1, 2}
                settle_terminal_task(name, 'owner')
                assert state(name) == final
            print('PASS: 48 concurrent automatic/manual/reaper recoveries produce one release per epoch/account and stable decisions')

            sid, sn, aid, _ = seed('lease-snapshot')
            with session_scope() as db:
                db.execute(text('BEGIN IMMEDIATE'))
                run = db.get(AppRegressionRun, 'lease-snapshot')
                receipt = db.get(ScoutRecord, sid)
                scope = settlement.capture(db, run=run, resources=settlement.record_scope(db, receipt),
                    indexed=[receipt], aliases={run.run_id, sid})
            with session_scope() as db:
                account = db.get(PoolAccount, aid)
                account.lease = {**account.lease, 'admission_attempt_id': 'replacement'}
            before = state('lease-snapshot')
            def stale_commit():
                with session_scope() as db:
                    db.execute(text('BEGIN IMMEDIATE'))
                    settlement.commit(db, scope, actor='owner', verification_kind='fixture_snapshot', evidence={'session_id': sid})
            reject(stale_commit, 'resource_resolution_conflict')
            assert state('lease-snapshot') == before
            reject(lambda: records.settle_resources(records.get(sid)), 'resource_resolution_conflict')
            assert state('lease-snapshot') == before
            print('PASS: changed same-task account lease rejects the complete settlement, not only the account release')
            # A fresh interpreter must read the first decision, not settle the set again.
            before = state('safe')
            child = subprocess.run([sys.executable, '-B', '-c', """
import mino_nexus.startup
from mino_nexus.platform.identity import execution_user
from mino_nexus.loop.scout_resource_resolution import settle_terminal_task
from mino_nexus.loop.lease_reaper import force_release_task_resources
with execution_user('owner'):
    settle_terminal_task('safe', 'owner')
    result = force_release_task_resources('safe', actor='owner', reason='restart retry')
    assert result['already_released']
"""], capture_output=True, text=True, timeout=30)
            assert child.returncode == 0, child.stdout + child.stderr
            assert state('safe') == before
            print('PASS: cold interpreter retry preserves the first persisted settlement receipt and account release log')

            for changed in ('session_id', 'sn', 'run_id'):
                name = 'lease-' + changed
                sid, _, aid, _ = seed(name)
                with session_scope() as db:
                    account = db.get(PoolAccount, aid)
                    account.lease = {**account.lease, changed: 'replacement'}
                before = state(name)
                reject(lambda: records.settle_resources(records.get(sid)), 'resource_resolution_conflict')
                assert state(name) == before
            print('PASS: mismatched pool session/SN/holder cannot leave a device half-released')

            for changed in ('device', 'reservation', 'receipt'):
                name = 'aux-' + changed
                sid, sn, _, _ = seed(name)
                with session_scope() as db:
                    db.execute(text('BEGIN IMMEDIATE'))
                    run, receipt = db.get(AppRegressionRun, name), db.get(ScoutRecord, sid)
                    scope = settlement.capture(db, run=run, resources=settlement.record_scope(db, receipt),
                                               indexed=[receipt], aliases={name, sid})
                with session_scope() as db:
                    if changed == 'device':
                        db.query(DeviceResourceLease).filter_by(run_id=name).one().leased_at = 'new-lease-generation'
                    elif changed == 'reservation':
                        db.get(DeviceReservation, 'device:' + sn).run_id = 'new-holder'
                    else:
                        db.get(ScoutRecord, sid).summary_version += 1
                before = state(name)
                def commit_old_auxiliary():
                    with session_scope() as db:
                        db.execute(text('BEGIN IMMEDIATE'))
                        settlement.commit(db, scope, actor='owner', verification_kind='fixture_auxiliary', evidence={'session_id': sid})
                reject(commit_old_auxiliary, 'resource_resolution_conflict')
                assert state(name) == before
            print('PASS: changed device lease, reservation or original receipt revision rejects the whole captured settlement')

            sid, sn, aid, _ = seed('new-generation')
            old = records.get(sid)
            settle_terminal_task('new-generation', 'owner')
            with session_scope() as db:
                for resource in db.query(ExecutionResource).filter_by(run_id='new-generation'):
                    resource.state, resource.epoch, resource.attempt_id = 'held', 9, 'new-attempt'
                    resource.expires_at = 2_000_000_000
                db.get(PoolAccount, aid).lease = {'run_id': 'new-generation', 'session_id': 'new-session',
                    'sn': sn, 'admission_unit_id': 'unit-new-generation', 'admission_attempt_id': 'new-attempt'}
                db.add(DeviceResourceLease(sn=sn, package_id='demo.app', run_id='new-generation', project_id='project'))
                db.add(DeviceReservation(resource_key='device:' + sn, run_id='new-generation'))
            before = state('new-generation')
            assert not records.settle_resources(old)
            settle_terminal_task('new-generation', 'owner')
            force_release_task_resources('new-generation', actor='owner', reason='old stop retry')
            assert not pool.clear_leases_for_run('project', 'new-generation')
            assert not pool.set_account_lease('project', aid, {})
            release_run_resource_holdings(run_store.get('new-generation'))
            from mino_nexus.casework.bundle_resources import _release_in_transaction
            with session_scope() as db:
                db.execute(text('BEGIN IMMEDIATE'))
                stale_doc = deepcopy(db.get(AppRegressionRun, 'new-generation').payload)
                stale_doc['cases'][0]['report_run_id'] = sid
                old_entry = {'bundle_claim': {'attempt_id': 'resource-new-generation',
                    'execution_unit_id': 'unit-new-generation', 'sn': sn, 'platform': 'android',
                    'package': 'demo.app', 'bundle_reservation_key': 'device:' + sn,
                    'resource_epochs': old['context']['resource_request']['resource_epochs']}}
                assert not _release_in_transaction(db, stale_doc, old_entry)
                assert old_entry['bundle_claim']
            assert state('new-generation') == before
            assert status('new-generation')['resource_recovery']['state'] == 'held'
            print('PASS: replaying an old stop/settlement/cleanup never frees a new generation, even under the same task ID')
            from mino_nexus.models.auth import User
            from mino_nexus.models.project import Project, App
            from mino_nexus.models.session_event import SessionMeta, SessionEvent
            from mino_nexus.casework.resource_recovery import preview, recover as recover_observed
            from mino_nexus.casework.isolation_exit import commit_baseline_release, try_commit_stop_baseline_exit
            from mino_nexus.api.rExecutionResources import RecoveryBody
            with session_scope() as db:
                db.add(User(user_id='owner', username='fixture-owner'))
                db.add(Project(id='project', name='Synthetic project'))
                db.add(App(id='app', project_id='project', name='Synthetic app'))

            def reviewed(name):
                sid, sn, aid, _ = seed(name, unknown=True, write=True)
                clock = datetime.now(timezone.utc)
                stop_at = (clock - timedelta(seconds=6)).isoformat()
                observed_at = (clock - timedelta(seconds=3)).isoformat()
                ended_at = (clock - timedelta(seconds=1)).isoformat()
                observation_sid = 'observation-' + name
                with session_scope() as db:
                    run = db.get(AppRegressionRun, name)
                    doc = deepcopy(run.payload)
                    doc['package'] = 'demo.app'
                    action = doc['write_safety']['write']
                    action.update(stop_confirmed=True, action_ref={'run_id': sid, 'step_idx': 9})
                    action['recovery'] = {'at': stop_at, 'reviewed_by': 'owner',
                        'baseline_required': {'package_id': 'demo.app'},
                        'proof': {'contract': 'write_stop.v1', 'stop_confirmed': True,
                                  'sn': sn, 'action_ref': deepcopy(action['action_ref'])}}
                    run.payload, run.platform = doc, 'android'
                    db.add(SessionMeta(session_id=observation_sid, run_id=observation_sid,
                        owner_user_id='owner', app_id='app', status='done', started_at=stop_at,
                        finished_at=ended_at, runtime_context={'env_profile': 'test', 'sn': sn,
                            'platform': 'android', 'account_bindings': {aid: {}}}))
                    db.add(SessionEvent(session_id=observation_sid, seq=1, ts=observed_at, type='observe/screen',
                        payload={'thumb': 'synthetic-thumbnail-reference', 'source': 'baseline_recheck', 'task_id': name}))
                return sn, observation_sid, deepcopy(doc['write_safety'])

            sn, observation_sid, _ = reviewed('observed-baseline')
            proposal = preview('project', 'observed-baseline')
            assert len(proposal['resources']) == 2 and all(item['observations'] for item in proposal['resources'])
            body = RecoveryBody(request_id='baseline-original', expected_digest=proposal['expected_digest'],
                reason='Synthetic verified baseline', proofs=[{'resource_key': item['resource_key'],
                    'session_id': observation_sid, 'seq': 1, 'statement': 'Synthetic observation checked'}
                    for item in proposal['resources']])
            before = state('observed-baseline')
            with patch.object(settlement, 'commit', side_effect=fail_after_mutations):
                reject(lambda: recover_observed('project', 'observed-baseline', body), 'injected_after_release')
            assert state('observed-baseline') == before
            result = recover_observed('project', 'observed-baseline', body)
            assert recover_observed('project', 'observed-baseline', body) == result
            changed = body.model_copy(update={'reason': 'Different request body'})
            reject(lambda: recover_observed('project', 'observed-baseline', changed), 'recovery_request_conflict')
            final = state('observed-baseline')
            assert final['cases'] == before['cases'] and final['logs'] == 1 and final['decisions'] == 2
            assert not final['lease'] and final['devices'] == final['reservations'] == 0
            assert all(row['epoch'] == 8 and row['state'] == 'released' for row in final['resources'])
            print('PASS: physical observation recovery validates real indexed observation refs, rolls back faults, and reuses the original request receipt')

            for name, mode in [('screen-baseline', 'screen'), ('stop-baseline', 'stop')]:
                sn, observation_sid, actions = reviewed(name)
                before = state(name)
                def apply():
                    if mode == 'screen':
                        return commit_baseline_release(name, actor='owner', sns={sn}, expected_actions=actions,
                            observations=[{'sn': sn, 'session_id': observation_sid, 'seq': 1}])
                    return try_commit_stop_baseline_exit(name)
                result = apply()
                assert result['committed'] and result['settlement_id']
                final = state(name)
                assert final['logs'] == final['decisions'] == 1 and not final['lease']
                assert final['devices'] == final['reservations'] == 0
                assert all(row['epoch'] == 8 for row in final['resources'])
                apply()
                assert state(name) == final
                assert all(all(new[key] == value for key, value in old.items())
                    for old, new in zip(before['cases'], final['cases'], strict=True))
            print('PASS: screenshot and stop/package-baseline exits use the same device/account decision and remain effect-idempotent')

            reviewed('wrong-human-attempt')
            with session_scope() as db:
                run = db.get(AppRegressionRun, 'wrong-human-attempt')
                doc = deepcopy(run.payload)
                doc['write_safety']['write']['attempt_id'] = 'old-other-attempt'
                run.payload = doc
            before = state('wrong-human-attempt')
            reject(lambda: try_commit_stop_baseline_exit('wrong-human-attempt'), 'resource_resolution_conflict')
            assert state('wrong-human-attempt') == before
            print('PASS: a reviewed stop for a different attempt cannot authorize even a valid physical baseline exit')
        print('Offline synthetic contracts only; no device execution, deployment, or real task recovery.')


if __name__ == '__main__':
    main()
