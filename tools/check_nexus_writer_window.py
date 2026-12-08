"""Offline fixed maintenance entrypoint fixtures. No SSH, Docker or real account."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch
import yaml
ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('window',ROOT/'scripts/nexus-writer-window.py');W=importlib.util.module_from_spec(spec);spec.loader.exec_module(W)
W.CI_SOURCE_SHA='b'*40;W.CI_SCRIPT_SHA256='c'*64
EPOCH='a'*32
ROW={'schema':1,'epoch':EPOCH,'event':'writer_acquired','connection':1,'generation':1,'at_monotonic':1.2,'locations':['core/database.py:79:session_scope'],'coverage':W.COVERAGE,'writer':1,'acquisition':'explicit_begin','interval_scope':W.INTERVAL}
CLOSED={'schema':1,'epoch':EPOCH,'event':'observation_closed','dropped':0,'sink_failures':0,'active_unfinished':0,'coverage':'incomplete_process_local_window'}
STAMP='2026-12-08T12:00:00.123456789Z'


class Process:
    def __init__(self,raw,code=0):self.stdout=io.BytesIO(raw);self.code=code;self.terminated=False
    def wait(self,timeout):return self.code
    def terminate(self):self.terminated=True
    def kill(self):self.terminated=True


def collection(rows,**limits):
    raw=b''.join((STAMP+' WARNING:mino_nexus.core.sqlite_writer_observation:sqlite_writer_observation '+json.dumps(row)+'\n').encode() for row in rows)
    proc=Process(raw);calls=[]
    def popen(args,**kwargs):
        calls.append(args);assert args==['timeout','25s','docker','logs','--timestamps','--since','2026-12-08T12:00:00Z','--until','2026-12-08T12:00:01Z','--tail',str(W.MAX_LINES),'a'*64];return proc
    with contextlib.ExitStack() as stack:
        for key,value in limits.items():stack.enter_context(patch.object(W,key,value))
        stack.enter_context(patch.object(W.subprocess,'Popen',side_effect=popen))
        return W.collect('a'*64,'2026-12-08T12:00:00Z','2026-12-08T12:00:01Z')


def lifecycle(failure=None):
    state=['a'*64];commands=[];clock=[1796731200.0];sleep_count=[0]
    def sample(base=False,healthy=True,running=True):
        if failure=='pre_identity':raise W.Refusal('identity')
        if failure=='after_enable_read' and state[0]=='b'*64:raise W.Refusal('read')
        if failure=='foreign_rebuild' and sleep_count[0]:state[0]='d'*64
        return [state[0],W.IMAGE,'sha256:'+'f'*64,'running','healthy','mino-production','nexus',str(W.ROOT),str(W.CONFIG)]
    def inspect(kind,target,template):assert kind==['image','inspect'] and target==W.IMAGE;return ['sha256:'+'f'*64,['hkccr.ccs.tencentyun.com/mino/mino-nexus@sha256:'+'f'*64]]
    def run(args,**kwargs):
        commands.append((args,kwargs.get('input')))
        assert args[-4:]==['up','-d','--no-deps','nexus']
        if len(commands)==1:
            payload=yaml.safe_load(kwargs['input']);assert payload=={'services':{'nexus':{'environment':{W.SETTING:'1796731320'}}}}
            assert '-f' in args and '-' in args and kwargs['stdout']==subprocess.DEVNULL and kwargs['stderr']==subprocess.DEVNULL
            if failure=='enable_unknown':raise subprocess.TimeoutExpired(args,90)
            state[0]='b'*64
        else:
            assert len(commands)==2 and kwargs.get('input') is None and args==W.COMPOSE+['up','-d','--no-deps','nexus']
            if failure=='restore_unknown':raise subprocess.TimeoutExpired(args,90)
            state[0]='c'*64
        return subprocess.CompletedProcess(args,0)
    def sleep(seconds):
        assert 0<=seconds<=121;sleep_count[0]+=1;clock[0]+=seconds
        if failure=='disconnect':raise ConnectionError('PRIVATE_CONNECTION')
    def collect(*args):
        if failure=='log_timeout':raise W.Refusal('timeout')
        return [],{'type':'writer_window_summary','status':'incomplete'}
    output=io.StringIO()
    with patch.object(W,'sample',side_effect=sample),patch.object(W,'inspect',side_effect=inspect),patch.object(W,'config_hash',return_value=W.CONFIG_SHA),patch.object(W.subprocess,'run',side_effect=run),patch.object(W.time,'time',side_effect=lambda:clock[0]),patch.object(W.time,'sleep',side_effect=sleep),patch.object(W,'collect',side_effect=collect),contextlib.redirect_stdout(output):
        assert W.main()==4
    receipts=[json.loads(line) for line in output.getvalue().splitlines()];last=receipts[-1]
    assert 'PRIVATE' not in output.getvalue()
    if failure=='pre_identity':assert not commands
    elif failure in {'enable_unknown','after_enable_read','foreign_rebuild'}:assert len(commands)==1
    else:assert len(commands)==2
    if failure in {'disconnect','log_timeout'}:assert last['restore']=='completed' and last['base_identity_verified']
    if failure=='enable_unknown':assert last['enable']=='unknown' and last['restore']=='not_submitted'
    if failure=='restore_unknown':assert last['restore']=='unknown'
    return last


def main():
    valid=['a'*64,W.IMAGE,'sha256:'+'f'*64,'running','healthy','mino-production','nexus',str(W.ROOT),str(W.CONFIG)]
    with patch.object(W,'inspect',return_value=valid):assert W.sample(base=True)==valid
    for index,value in [(0,'bad-id'),(1,'unapproved-image'),(2,'private-digest'),(3,'exited'),(4,'unhealthy'),(5,'other-project'),(6,'other-service'),(7,'/other'),(8,'/other-compose')]:
        changed=list(valid);changed[index]=value
        with patch.object(W,'inspect',return_value=changed):
            try:W.sample(base=True)
            except W.Refusal:pass
            else:raise AssertionError('identity/health mismatch accepted')
    assert W.project('WARNING:other.logger:sqlite_writer_observation '+json.dumps(ROW)) is None
    assert W.project('prefix sqlite_writer_observation '+json.dumps(ROW)) is None
    for change in [{'schema':True},{'epoch':'PRIVATE_TOKEN'},{'event':'PRIVATE_SQL'},{'sql':'SELECT PRIVATE'},{'duration_ms':float('nan')},{'error_class':'PRIVATE_ERROR'},{'locations':['private/module.py:1:PRIVATE']}]:
        assert W.project('sqlite_writer_observation '+json.dumps({**ROW,**change})) is None
    out,summary=collection([ROW,CLOSED]);assert len(out)==2 and summary['lifecycle']=='complete_on_observed_epochs' and summary['status']=='incomplete'
    assert collection([ROW])[1]['lifecycle']=='incomplete'
    assert collection([ROW,{**CLOSED,'dropped':1}])[1]['lifecycle']=='incomplete'
    assert collection([ROW]*4,MAX_RECORDS=2)[1]['limited']
    assert collection([ROW],MAX_BYTES=30)[1]['limited']
    assert collection([{**ROW,'locations':['PRIVATE'*4000]}])[1]['limited']
    for failure in [None,'pre_identity','enable_unknown','after_enable_read','foreign_rebuild','log_timeout','disconnect','restore_unknown']:lifecycle(failure)
    current=yaml.safe_load((ROOT/'.github/workflows/host-maintenance.yml').read_text())
    old=yaml.safe_load(subprocess.check_output(['git','show','bfcb7fdaa575dca394db03983dc56f3324b4ce9b:.github/workflows/host-maintenance.yml'],cwd=ROOT,text=True))
    assert current['permissions']==old['permissions'] and current['env']==old['env']
    for name in ['scout-recovery','deployment-preflight']:assert current['jobs'][name]==old['jobs'][name]
    original=dict(current['jobs']['maintenance']);original['if']=old['jobs']['maintenance']['if'];assert original==old['jobs']['maintenance']
    for mode in ['report','scout-recovery','free-disk','deep-disk','deployment-preflight','writer-observation-window']:
        selected=[name for name,job in current['jobs'].items() if eval(job['if'].replace('inputs.task',repr(mode)).replace('&&','and'),{'__builtins__':{}})]
        expected=mode if mode in ['scout-recovery','deployment-preflight','writer-observation-window'] else 'maintenance';assert selected==[expected]
    print('PASS fixed mode isolation; pinned immutable identity; at-most-once enable/restore and unknown refusal; timeout/disconnect cleanup; foreign rebuild no-write; absolute120s payload; strict schema/privacy/budgets/incomplete')


if __name__=='__main__':main()


def runner_fixture():
    with tempfile.TemporaryDirectory(prefix='writer-transport-fixture-') as directory:
        root=Path(directory);binary=root/'bin';binary.mkdir()
        scripts={
            'ssh-keyscan':"print('pinned-public-key')",
            'ssh-keygen':"import os;print('256 '+os.environ.get('FAKE_PIN','SHA256:fixture')+' fixed')",
            'sha256sum':"import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest()+'  '+sys.argv[1])",
            'ssh':"import os,sys,json;from pathlib import Path;assert 'DEPLOY_SSH_KEY' not in os.environ;Path(os.environ['MARKER']).write_text(json.dumps(sys.argv[1:]));Path(os.environ['PAYLOAD']).write_text(sys.stdin.read());sys.exit(int(os.environ.get('FAKE_SSH_EXIT','4')))"}
        for name,body in scripts.items():
            path=binary/name;path.write_text('#!'+sys.executable+'\nimport os,sys\nif os.environ.get("FAIL_TOOL")=='+repr(name)+':sys.exit(9)\n'+body+'\n');path.chmod(0o700)
        env={**os.environ,'PATH':str(binary)+os.pathsep+os.environ['PATH'],'TENCENT_HOST':'fixture.invalid','TENCENT_USER':'fixture','HOST_FINGERPRINT':'SHA256:fixture','GITHUB_SHA':'b'*40,'RUNNER_TEMP':str(root),'DEPLOY_SSH_KEY':'PRIVATE_FIXTURE_KEY','MARKER':str(root/'called'),'PAYLOAD':str(root/'payload')}
        runner=ROOT/'.github/scripts/run-nexus-writer-window.sh'
        for override,called in [({},True),({'FAKE_SSH_EXIT':'255'},True),({'FAKE_PIN':'SHA256:wrong'},False),({'DEPLOY_SSH_KEY':''},False),({'FAIL_TOOL':'sha256sum'},False),({'TENCENT_HOST':'bad;command'},False)]:
            (root/'called').unlink(missing_ok=True)
            result=subprocess.run(['bash',str(runner)],env={**env,**override},capture_output=True,text=True)
            assert result.returncode!=0 and (root/'called').exists()==called
            assert not list(root.glob('nexus-writer-window.*'))
            assert 'PRIVATE_FIXTURE_KEY' not in result.stdout+result.stderr
            if called:
                args=json.loads((root/'called').read_text());assert args[-2:]==['fixture@fixture.invalid','python3 -B -']
                assert 'StrictHostKeyChecking=yes' in args and 'IdentitiesOnly=yes' in args
                payload=(root/'payload').read_text();assert payload.endswith((ROOT/'scripts/nexus-writer-window.py').read_text())
                assert 'CI_SOURCE_SHA = "'+'b'*40+'"' in payload
    print('PASS fake-SSH only: exact pinned stdin/hash, no secret env, success/exit255/empty-key/pin/hash failure cleanup')


if __name__=='__main__':runner_fixture()
