"""Disposable maintenance orchestration checks; no live service or business database."""
import contextlib
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

root=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('cutover',root/'scripts/cutover-sr035-account193-maintenance.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

for mode in ('success','candidate_failure','rollback_failure','already_current','wrong_baseline','second_writer','missing_authorization','wrong_nonce','wrong_source','old_operation','stale_gate'):
    with tempfile.TemporaryDirectory() as folder:
        work=Path(folder);env=work/'.env';env.write_text('PRIVATE_KEY=not-for-output\nMINO_NEXUS_IMAGE_TAG='+m.BASE_TAG+'\n')
        compose=work/'docker-compose.yml';compose.write_text('fixture')
        state={'running':True,'image':m.TARGET if mode=='already_current' else (('sha256:'+'f'*64) if mode=='wrong_baseline' else m.BASE)}
        (work/'gate.json').write_text(json.dumps({'operation':'sr035-account193-direct-switch','source':'Mino MCP read-only','observed_at':m.now(),'container_id':'eb3cd0dc31a76a9fd76448aac842cdb13502e4e2b0ecacf7def460244fc7446c','target_image_id':m.TARGET,'nonce':'a'*32,'source_commit':m.SOURCE,'base_image_id':m.BASE,'authorization_id':'msg_c8e18d721bf8','accepted_unknown_inflight':True}))
        gate_path=work/'gate.json';gate=json.loads(gate_path.read_text())
        if mode=='missing_authorization':gate['accepted_unknown_inflight']=False
        if mode=='wrong_nonce':gate['nonce']='wrong'
        if mode=='wrong_source':gate['source_commit']='wrong'
        if mode=='old_operation':gate['operation']='nexus192-direct-switch'
        if mode=='stale_gate':gate['observed_at']='2020-01-01T00:00:00+00:00'
        gate_path.write_text(json.dumps(gate))
        events=[]
        def identity():
            return dict(container_id='eb3cd0dc31a76a9fd76448aac842cdb13502e4e2b0ecacf7def460244fc7446c',image_id=state['image'],state='running' if state['running'] else 'exited',started_at='fixture',restarts=0,volume=m.VOLUME)
        def consumers():return ['eb3cd0dc31a76a9fd76448aac842cdb13502e4e2b0ecacf7def460244fc7446c','b'*64] if mode=='second_writer' else (['eb3cd0dc31a76a9fd76448aac842cdb13502e4e2b0ecacf7def460244fc7446c'] if state['running'] else [])
        def stop():events.append('stop');state['running']=False
        def start(image):
            assert state['running'] is False
            events.append('start:'+image);state.update(running=True,image=image)
        def inspect(kind,target,template):
            if target==m.REPO+':'+m.BASE_TAG:return [m.BASE,[m.REPO+'@'+m.BASE]]
            if target==m.REPO+':'+m.TARGET_TAG:return [m.TARGET,[m.REPO+'@'+m.TARGET]]
            if target=='mino-rollback:'+m.BASE_TAG:return m.BASE
            if target==m.TARGET:return m.SOURCE
            raise AssertionError((kind,target,template))
        def ready(image,version,seconds=180):
            events.append('ready:'+image)
            if mode in ('candidate_failure','rollback_failure') and image==m.TARGET:raise m.Failure('readiness_timeout')
            if mode=='rollback_failure' and image==m.BASE:raise m.Failure('rollback_timeout')
            return {'identity':identity(),'health':{'ok':True,'nexus_version':version},'ready_at':'fixture-ready'}
        def backup(receipt):
            assert state['running'] is False
            events.append('backup');receipt['backup']={'fixture':True}
        with patch.multiple(m,__file__=str(work/'cutover.py'),ROOT=work,PIN=work/'pin.json',BASE_COMPOSE=compose,identity=identity,consumers=consumers,
                            stop=stop,start=start,inspect=inspect,ready=ready,backup=backup,health=lambda v:{'ok':True}), \
             patch.object(m.uuid,'uuid4',return_value=type('ID',(),{'hex':'a'*32})()), patch.object(m.os,'statvfs',return_value=type('Stat',(),{'f_bavail':4*1024**3,'f_frsize':1})()):
            try:receipt=m.perform()
            except m.Failure:
                assert mode in ('wrong_baseline','second_writer','missing_authorization','wrong_nonce','wrong_source','old_operation','stale_gate');assert events==[];continue
        assert 'not-for-output' not in json.dumps(receipt)
        if mode=='success':
            assert receipt['ok'] and state['image']==m.TARGET
            assert events[:3]==['stop','backup','start:'+m.TARGET]
            assert 'MINO_NEXUS_IMAGE_TAG='+m.TARGET_TAG in env.read_text()
        elif mode=='already_current':assert receipt['already_switched'] and not any(e=='stop' for e in events)
        else:
            assert not receipt['ok'] and receipt['rollback_executed']
            assert events[-2:]==['start:'+m.BASE,'ready:'+m.BASE]
            assert ('rollback_unverified' in receipt)==(mode=='rollback_failure')
            assert 'MINO_NEXUS_IMAGE_TAG='+m.BASE_TAG in env.read_text()

# A real contended advisory lock must reject before any orchestration.
with tempfile.TemporaryDirectory() as folder:
    work=Path(folder)
    with (work/'.deploy.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        output=io.StringIO()
        with patch.object(m,'ROOT',work),patch.object(m,'perform',side_effect=AssertionError('must not execute')),contextlib.redirect_stdout(output):
            assert m.main()==1
        result=json.loads(output.getvalue());assert result['reason_code']=='BlockingIOError' and not result['cutover_executed']
print('PASS: eleven orchestration paths and fresh authorization/nonce guards, exact rollback, single-writer ordering, no secret output, real deployment-lock exclusion')
