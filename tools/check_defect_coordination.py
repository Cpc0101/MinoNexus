"""Independent processes contend for a single durable, authenticated creation claim."""
from __future__ import annotations
from dataclasses import asdict
import json
import multiprocessing as mp
import os
from pathlib import Path
import sys
import tempfile
import subprocess
import queue
import threading
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def invoke(root, node_id, job_id, output=None):
    os.environ['MINO_NEXUS_DATA_DIR'] = os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
    import mino_nexus.startup
    from mino_nexus.resources.node_registry import get_registry, NodeSession
    from mino_nexus.resources.defect_creation import coordinate
    registry = get_registry()
    registry._nodes[node_id] = NodeSession(node_id=node_id, owner_user_id='owner')
    result = coordinate(node_id, {'session_id': 's-' + node_id, 'destination_hash': 'd'*64,
        'fingerprint': 'f'*64, 'job_id': job_id, 'op': 'claim', 'issue': ''})
    if output: output.put((node_id, job_id, result))
    return result


def main():
    with tempfile.TemporaryDirectory(prefix='mino-defect-claims-') as temporary:
        root = str(Path(temporary).resolve())
        os.environ['MINO_NEXUS_DATA_DIR'] = os.environ['MINO_NEXUS_DEV_DATA_DIR'] = root
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db, session_scope
        from mino_nexus.models.scout_record import ScoutRecord
        from mino_nexus.models.defect_creation import DefectCreation
        from mino_nexus.resources.node_registry import get_registry, NodeSession
        from mino_nexus.resources.defect_creation import coordinate
        from mino_nexus.core import protocol as P
        from mino_nexus.loop.script_callback import HANDLED, handle
        ensure_db()
        assert DB_PATH.resolve().is_relative_to(Path(root))
        with session_scope() as db:
            for node in ['node'+str(n) for n in range(8)] + ['nodea','nodeb','nodec']:
                db.add(ScoutRecord(session_id='s-'+node, attempt_id='a-'+node, task_id='t-'+node,
                    node_id=node, owner_user_id='owner', case_id='C1', sn='api'+node, status='fail',
                    summary={'sealed': True, 'run_purpose': 'regression', 'assertions': {'fail': 1}}, payload={}, context={}, updated_at='2026-11-29'))
        ctx = mp.get_context('spawn'); output = ctx.Queue()
        processes = [ctx.Process(target=invoke, args=(root, 'node'+str(n), str(n)*64, output)) for n in range(8)]
        for process in processes: process.start()
        answers = [output.get(timeout=60) for _ in processes]
        for process in processes:
            process.join(60); assert process.exitcode == 0
        winners = [r for r in answers if r[2]['can_create']]
        assert len(winners) == 1, answers
        node, job, claim = winners[0]
        assert invoke(root, node, job) == claim, 'same claim did not survive new process'
        registry = get_registry()
        for n in range(8): registry._nodes['node'+str(n)] = NodeSession(node_id='node'+str(n), owner_user_id='owner')
        other = next(n for n, _, _ in answers if n != node)
        params = {'session_id':'s-'+other, 'destination_hash':'d'*64,'fingerprint':'f'*64,'job_id':'a'*64,'op':'claim','issue':''}
        # No expiry transfers an unobserved external write to another node.
        with session_scope() as db:
            row = db.query(DefectCreation).one(); row.created_at = 1; row.updated_at = 1
        assert coordinate(other, params)['can_create'] is False
        assert 'defect.coordinate' in HANDLED
        published = handle(other, P.Execute(run_id='task', step_idx=-1, sn='', capability_id='defect.coordinate',
            params={**params, 'op':'publish', 'issue':'X-1'}))
        assert published.status == P.EventStatus.PASS and published.data['issue'] == 'X-1', published
        assert coordinate(node, {**params,'session_id':'s-'+node})['issue'] == 'X-1'
        try: coordinate(other, {**params,'op':'publish','issue':'X-2'})
        except ValueError as exc: assert str(exc) == 'defect_creation_issue_conflict'
        else: raise AssertionError('issue receipt overwritten')
        registry._nodes[other].owner_user_id = 'foreign'
        try: coordinate(other, params)
        except PermissionError: pass
        else: raise AssertionError('foreign node used another owner record')
        registry._nodes[other].owner_user_id = 'owner'
        for patch in [{'fingerprint':'invalid'},{'issue':'https://private.invalid'},{'draft': 'must not enter Nexus'}]:
            try: coordinate(other, {**params, **patch})
            except ValueError: pass
            else: raise AssertionError('unbounded claim payload accepted')
        with session_scope() as db:
            record = db.get(ScoutRecord,'s-'+other); record.payload={'source_context': {'purpose':'prepare'}}
        try: coordinate(other, {**params,'fingerprint':'b'*64})
        except PermissionError: pass
        else: raise AssertionError('preparation failure acquired product defect permission')
        with session_scope() as db:
            rows = db.query(DefectCreation).all()
            assert len(rows) == 1 and rows[0].issue == 'X-1'
            assert {c.name for c in DefectCreation.__table__.columns} == {'id','owner_user_id','destination_hash','fingerprint','node_id','job_id','issue','created_at','updated_at'}
        for node_id in ('nodea','nodeb','nodec'):
            registry._nodes[node_id] = NodeSession(node_id=node_id, owner_user_id='owner')
        # Actual Scout local outboxes use the production authenticated callback handler
        # over private process pipes; no Scout imports or provider credentials enter Nexus.
        scout = Path(__file__).resolve().parents[2] / 'MinoScout'
        with tempfile.TemporaryFile(mode='w+') as errors:
            child = subprocess.Popen([sys.executable,str(scout/'scripts/check_defect_coordination.py'),'--bridge'],
                cwd=scout,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=errors,text=True,bufsize=1)
            lines=queue.Queue()
            def read_lines():
                for line in child.stdout: lines.put(line)
                lines.put(None)
            threading.Thread(target=read_lines,daemon=True).start()
            checked=False
            deadline=time.monotonic()+90
            try:
                while time.monotonic()<deadline:
                    line=lines.get(timeout=max(0.1,deadline-time.monotonic()))
                    if line is None: break
                    message=json.loads(line)
                    if 'request' in message:
                        reply=handle(message['node_id'],P.Execute(**message['request']))
                        child.stdin.write(json.dumps(asdict(reply))+'\n');child.stdin.flush()
                    else:
                        assert message['ok'] and message['created_issues']==2, message
                        checked=True
                assert checked and child.wait(timeout=10)==0
            finally:
                if child.poll() is None:child.kill();child.wait()
                child.stdin.close();child.stdout.close()
                errors.seek(0)
                stderr=errors.read()
                assert not stderr,stderr
        print(json.dumps({'ok':True,'processes':8,'creation_permissions':1,'checks':['cross_process_atomic_claim','restart_idempotency',
            'no_expiry_recreate','authenticated_callback_route','read_observed_publish','immutable_issue_receipt','owner_origin_isolation',
            'preparation_exclusion','bounded_hash_index_only','actual_two_scout_outboxes_to_nexus_callback','real_jira_http_one_creation','lost_ack_read_only_recovery']}))


if __name__ == '__main__': main()
