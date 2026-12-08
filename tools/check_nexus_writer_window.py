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
W.CI_RUN_ID='456';W.CI_RUN_ATTEMPT=1;W.TRUSTED_RELEASE_DIGEST='sha256:'+'f'*64
EPOCH='a'*32
ROW={'schema':1,'epoch':EPOCH,'event':'writer_acquired','connection':1,'generation':1,'at_monotonic':1.2,'locations':['core/database.py:79:session_scope'],'coverage':W.COVERAGE,'writer':1,'acquisition':'explicit_begin','interval_scope':W.INTERVAL}
CLOSED={'schema':1,'epoch':EPOCH,'event':'observation_closed','dropped':0,'sink_failures':0,'active_unfinished':0,'coverage':'incomplete_process_local_window'}
STAMP='2026-12-08T12:00:00.123456789Z'


B_DIGEST='sha256:ad48915d171fea07b06cd7550535535b3be6e4887d57d9e1e2a363b06415cdf2'
B_TARGET='hkccr.ccs.tencentyun.com/mino/mino-nexus:0.1.190-2d4c167be7c04200878548653493813923ebfa69'
B_LOG=''.join('2026-12-08T12:00:00Z '+line+'\n' for line in [
    'Pulling '+B_TARGET+' attempt 1','Pull connection failed; retrying after 15s',
    'Pulling '+B_TARGET+' attempt 2','Pull connection failed; retrying after 15s',
    'Pulling '+B_TARGET+' attempt 3','Digest: '+B_DIGEST,
    'Status: Downloaded newer image for '+B_TARGET,'Pulled immutable Nexus image on Tencent: '+B_TARGET,
    'Production Nexus is healthy at version 0.1.190'])
B_JOB={'id':147450092828,'run_id':48057630323,'run_attempt':1,'head_sha':'2d4c167be7c04200878548653493813923ebfa69','name':'deploy-tencent / deploy','status':'completed','conclusion':'success','run_url':'https://api.github.com/repos/Cpc0101/MinoNexus/actions/runs/48057630323','html_url':'https://github.com/Cpc0101/MinoNexus/actions/runs/48057630323/job/147450092828'}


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
    fd=os.open(os.devnull,os.O_WRONLY)
    def sample(base=False,healthy=True,running=True,expected_image=W.IMAGE):
        os.fstat(fd)
        if failure=='pre_identity':raise W.Refusal('identity')
        if failure=='after_enable_read' and state[0]=='b'*64:raise W.Refusal('read')
        if failure=='foreign_rebuild' and sleep_count[0]:state[0]='d'*64
        image_id='sha256:'+('e' if failure=='wrong_image' and commands else 'f')*64
        return [state[0],expected_image,image_id,'running','healthy','mino-production','nexus',str(W.ROOT),str(W.CONFIG)]
    def inspect(kind,target,template):
        assert kind==['image','inspect'] and target==W.IMAGE
        return ['sha256:'+'f'*64,['hkccr.ccs.tencentyun.com/mino/mino-nexus@sha256:'+('e' if failure=='wrong_digest' else 'f')*64]]
    def proof(container_id,deadline,marker):
        assert container_id==state[0]
        if not commands:return [False]*5
        if failure=='enable_proof_drift' and not sleep_count[0]:state[0]='d'*64
        if failure=='restore_proof_drift' and sleep_count[0] and len(commands)==1:state[0]='d'*64
        if failure in {'final_proof_drift','final_name_drift'} and len(commands)==2:state[0]='d'*64
        if len(commands)==2:return [True,False,False,False,False] if failure=='restore_keys_left' else [False]*5
        if failure=='wrong_marker':return [True,True,False,True,False]
        if failure=='wrong_deadline':return [True,False,False,True,True]
        return [True,True,False,True,True]
    def run(args,**kwargs):
        os.fstat(fd);commands.append((args,kwargs.get('input')))
        assert args==W.COMPOSE+['-f','-','up','--no-build','--pull','never','-d','--no-deps','nexus']
        payload=yaml.safe_load(kwargs['input'])
        assert payload['services']['nexus']['image']=='sha256:'+'f'*64
        if len(commands)==1:
            assert payload=={'services':{'nexus':{'image':'sha256:'+'f'*64,'environment':{W.SETTING:'1796731320'},'labels':{W.MARKER_LABEL:'gha-456-'+'b'*12}}}}
            if failure=='enable_unknown':raise subprocess.TimeoutExpired(args,90)
            state[0]='a'*64 if failure=='same_cid' else 'b'*64
        else:
            assert len(commands)==2 and payload=={'services':{'nexus':{'image':'sha256:'+'f'*64}}}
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
    with patch.object(W,'sample',side_effect=sample),patch.object(W,'inspect',side_effect=inspect),patch.object(W,'dedicated_proof',side_effect=proof),patch.object(W,'acquire_deploy_lock',return_value=fd),patch.object(W,'config_hash',return_value=W.CONFIG_SHA),patch.object(W.subprocess,'run',side_effect=run),patch.object(W.time,'time',side_effect=lambda:clock[0]),patch.object(W.time,'sleep',side_effect=sleep),patch.object(W,'collect',side_effect=collect),patch.object(W,'CI_RUN_ATTEMPT',2 if failure=='rerun' else 1),contextlib.redirect_stdout(output):
        assert W.main()==4
    if failure=='rerun':os.close(fd)
    else:
        try:os.fstat(fd)
        except OSError:pass
        else:raise AssertionError('deployment lock descriptor leaked')
    last=json.loads(output.getvalue().splitlines()[-1])
    assert 'PRIVATE' not in output.getvalue()
    no_write={'pre_identity','wrong_digest','rerun'}
    no_restore={'enable_unknown','after_enable_read','foreign_rebuild','same_cid','wrong_image','wrong_marker','wrong_deadline','enable_proof_drift','restore_proof_drift'}
    assert len(commands)==(0 if failure in no_write else 1 if failure in no_restore else 2)
    if failure in {'disconnect','log_timeout',None}:assert last['restore']=='completed' and last['dedicated_keys_absent_verified']
    if failure=='enable_unknown':assert last['enable']=='unknown' and last['restore']=='not_submitted'
    if failure in {'final_proof_drift','final_name_drift'}:assert last['restore']=='unknown' and not last.get('dedicated_keys_absent_verified')
    if failure=='restore_unknown':assert last['restore']=='unknown'
    if failure=='restore_keys_left':assert last['restore']=='verification_failed' and not last.get('dedicated_keys_absent_verified')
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
    for change in [{'schema':True},{'epoch':'PRIVATE_TOKEN'},{'event':'PRIVATE_SQL'},{'sql':'SELECT PRIVATE'},{'duration_ms':float('nan')},{'error_class':'PRIVATE_ERROR'},{'locations':['bad location PRIVATE']}]:
        assert W.project('sqlite_writer_observation '+json.dumps({**ROW,**change})) is None
    out,summary=collection([ROW,CLOSED]);assert len(out)==2 and summary['lifecycle']=='complete_on_observed_epochs' and summary['status']=='incomplete'
    assert collection([ROW])[1]['lifecycle']=='incomplete'
    assert collection([ROW,{**CLOSED,'dropped':1}])[1]['lifecycle']=='incomplete'
    assert collection([ROW]*4,MAX_RECORDS=2)[1]['limited']
    assert collection([ROW],MAX_BYTES=30)[1]['limited']
    assert collection([{**ROW,'locations':['PRIVATE'*4000]}])[1]['limited']
    for failure in [None,'pre_identity','wrong_digest','rerun','same_cid','wrong_image','wrong_marker','wrong_deadline','enable_unknown','after_enable_read','foreign_rebuild','log_timeout','disconnect','restore_unknown','restore_keys_left']:lifecycle(failure)
    current=yaml.safe_load((ROOT/'.github/workflows/host-maintenance.yml').read_text())
    old=yaml.safe_load(subprocess.check_output(['git','show','bfcb7fdaa575dca394db03983dc56f3324b4ce9b:.github/workflows/host-maintenance.yml'],cwd=ROOT,text=True))
    assert current['permissions']==old['permissions'] and current['env']==old['env']
    for name in ['scout-recovery','deployment-preflight']:assert current['jobs'][name]==old['jobs'][name]
    original=dict(current['jobs']['maintenance']);original['if']=old['jobs']['maintenance']['if'];assert original==old['jobs']['maintenance']
    for mode in ['report','scout-recovery','free-disk','deep-disk','deployment-preflight','writer-observation-window']:
        selected=[name for name,job in current['jobs'].items() if eval(job['if'].replace('inputs.task',repr(mode)).replace('github.run_attempt','1').replace('&&','and'),{'__builtins__':{}})]
        expected=mode if mode in ['scout-recovery','deployment-preflight','writer-observation-window'] else 'maintenance';assert selected==[expected]
    print('PASS fixed mode isolation; pinned immutable identity; at-most-once enable/restore and unknown refusal; timeout/disconnect cleanup; foreign rebuild no-write; absolute120s payload; strict schema/privacy/budgets/incomplete')


if __name__=='__main__':main()


def runner_fixture():
    with tempfile.TemporaryDirectory(prefix='writer-transport-fixture-') as directory:
        root=Path(directory);binary=root/'bin';binary.mkdir()
        scripts={
            'timeout':"import os,sys;os.execvp(sys.argv[2],sys.argv[2:])",
            'gh':"import json,sys;endpoint=sys.argv[-1];result=({'head_sha':'2d4c167be7c04200878548653493813923ebfa69','event':'push','status':'completed','conclusion':'success','run_attempt':1,'path':'.github/workflows/release-wheel.yml','head_branch':'v0.1.190'} if endpoint.endswith('/runs/48057630323') else {'jobs':[{'id': 147450092828, 'run_id': 48057630323, 'run_attempt': 1, 'head_sha': '2d4c167be7c04200878548653493813923ebfa69', 'name': 'deploy-tencent / deploy', 'status': 'completed', 'conclusion': 'success', 'run_url': 'https://api.github.com/repos/Cpc0101/MinoNexus/actions/runs/48057630323', 'html_url': 'https://github.com/Cpc0101/MinoNexus/actions/runs/48057630323/job/147450092828'}]});print('2026-12-08T12:00:00Z Pulling hkccr.ccs.tencentyun.com/mino/mino-nexus:0.1.190-2d4c167be7c04200878548653493813923ebfa69 attempt 1\\n2026-12-08T12:00:00Z Pull connection failed; retrying after 15s\\n2026-12-08T12:00:00Z Pulling hkccr.ccs.tencentyun.com/mino/mino-nexus:0.1.190-2d4c167be7c04200878548653493813923ebfa69 attempt 2\\n2026-12-08T12:00:00Z Pull connection failed; retrying after 15s\\n2026-12-08T12:00:00Z Pulling hkccr.ccs.tencentyun.com/mino/mino-nexus:0.1.190-2d4c167be7c04200878548653493813923ebfa69 attempt 3\\n2026-12-08T12:00:00Z Digest: sha256:ad48915d171fea07b06cd7550535535b3be6e4887d57d9e1e2a363b06415cdf2\\n2026-12-08T12:00:00Z Status: Downloaded newer image for hkccr.ccs.tencentyun.com/mino/mino-nexus:0.1.190-2d4c167be7c04200878548653493813923ebfa69\\n2026-12-08T12:00:00Z Pulled immutable Nexus image on Tencent: hkccr.ccs.tencentyun.com/mino/mino-nexus:0.1.190-2d4c167be7c04200878548653493813923ebfa69\\n2026-12-08T12:00:00Z Production Nexus is healthy at version 0.1.190\\n' if endpoint.endswith('/logs') else json.dumps(result))",
            'ssh-keyscan':"print('pinned-public-key')",
            'ssh-keygen':"import os;print('256 '+os.environ.get('FAKE_PIN','SHA256:fixture')+' fixed')",
            'sha256sum':"import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest()+'  '+sys.argv[1])",
            'ssh':"import os,sys,json;from pathlib import Path;assert 'DEPLOY_SSH_KEY' not in os.environ and 'GH_TOKEN' not in os.environ;Path(os.environ['MARKER']).write_text(json.dumps(sys.argv[1:]));Path(os.environ['PAYLOAD']).write_text(sys.stdin.read());sys.exit(int(os.environ.get('FAKE_SSH_EXIT','4')))"}
        for name,body in scripts.items():
            path=binary/name;path.write_text('#!'+sys.executable+'\nimport os,sys\nif os.environ.get("FAIL_TOOL")=='+repr(name)+':sys.exit(9)\n'+body+'\n');path.chmod(0o700)
        env={**os.environ,'PATH':str(binary)+os.pathsep+os.environ['PATH'],'TENCENT_HOST':'fixture.invalid','TENCENT_USER':'fixture','HOST_FINGERPRINT':'SHA256:fixture','GITHUB_SHA':'b'*40,'GITHUB_RUN_ID':'456','GITHUB_RUN_ATTEMPT':'1','RELEASE_RUN_ID':'48057630323','GH_TOKEN':'PRIVATE_GH_TOKEN','RUNNER_TEMP':str(root),'DEPLOY_SSH_KEY':'PRIVATE_FIXTURE_KEY','MARKER':str(root/'called'),'PAYLOAD':str(root/'payload')}
        runner=ROOT/'.github/scripts/run-nexus-writer-window.sh'
        for override,called in [({},True),({'FAKE_SSH_EXIT':'255'},True),({'FAKE_PIN':'SHA256:wrong'},False),({'DEPLOY_SSH_KEY':''},False),({'FAIL_TOOL':'sha256sum'},False),({'GITHUB_RUN_ATTEMPT':'2'},False),({'RELEASE_RUN_ID':'bad;command'},False),({'TENCENT_HOST':'bad;command'},False)]:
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


def review_v2_counterexamples():
    prefix='sqlite_writer_observation '
    boundary={**ROW,'event':'context_failure_boundary_unknown','duration_ms':2.0}
    boundary.pop('acquisition')
    out,summary=collection([ROW,boundary,CLOSED])
    assert len(out)==3 and out[1]['data']['event']=='context_failure_boundary_unknown'
    assert summary['rejected_records']==0
    for sequence in [[ROW,CLOSED,CLOSED],[CLOSED,ROW],[ROW,CLOSED,ROW]]:
        assert collection(sequence)[1]['lifecycle']=='incomplete'
    for malformed in [{k:v for k,v in ROW.items() if k!='writer'}, {**ROW,'sql':'PRIVATE'}, {**ROW,'writer':True}, {**ROW,'duration_ms':-1}, {**ROW,'epoch':'PRIVATE'}]:
        assert W.project(prefix+json.dumps(malformed)) is None
        summary=collection([malformed,CLOSED])[1]
        assert summary['rejected_records']==1 and summary['lifecycle']=='incomplete'
    out,omitted,rejected=W.decode(prefix+json.dumps({**ROW,'locations':['core/database.py:79:PRIVATE_SECRET_FUNCTION']}))
    assert out['locations']==[] and omitted==1 and not rejected and 'PRIVATE' not in json.dumps(out)
    assert collection([{**ROW,'locations':['core/database.py:79:PRIVATE_SECRET_FUNCTION']},CLOSED])[1]['lifecycle']=='incomplete'
    reconstructed=W.project(prefix+json.dumps({**ROW,'locations':['core/database.py:00079:session_scope']}))
    assert reconstructed['locations']==['core/database.py:79:session_scope']
    for result in [[True,True,False,True,True],[False]*5]:
        with patch.object(W,'inspect',return_value=result) as read:
            assert W.dedicated_proof('a'*64,123,'fixed_marker')==result
            template=read.call_args.args[2]
            assert '{{json .Config.Env}}' not in template and '{{.Config.Env}}' not in template
            assert W.SETTING in template and W.MARKER_LABEL in template and template.endswith('{{$markerEqual}}]')
    # Actual flock on independent descriptors, never a production lock probe.
    with tempfile.TemporaryDirectory(prefix='writer-deploy-lock-') as directory:
        lock=Path(directory)/'.deploy.lock';lock.touch()
        with patch.object(W,'DEPLOY_LOCK',lock):
            fd=W.acquire_deploy_lock()
            try:
                with patch.object(W,'sample') as sampled,patch.object(W.subprocess,'run') as writes,contextlib.redirect_stdout(io.StringIO()):
                    assert W.main()==4
                assert not sampled.called and not writes.called
            finally:os.close(fd)
            next_fd=W.acquire_deploy_lock();os.close(next_fd)
    source=(ROOT/'.github/workflows/host-maintenance.yml').read_text()
    current=yaml.safe_load(source)
    for mode in ['writer-observation-window']:
        for attempt in [1,2]:
            selected=[name for name,job in current['jobs'].items() if eval(job['if'].replace('inputs.task',repr(mode)).replace('github.run_attempt',str(attempt)).replace('&&','and'),{'__builtins__':{}})]
            assert selected==([mode] if attempt==1 else [])
    import ast
    core=subprocess.check_output(['git','show','603e9db66aedb627c761451dff4680f3747479bd:mino_nexus/core/sqlite_writer_observation.py'],cwd='/tmp/hi3d-qa.fAhxS1/nexus-writer-observation',text=True)
    tree=ast.parse(core);events=set()
    def event_values(value):
        if isinstance(value,ast.Constant) and isinstance(value.value,str):return {value.value}
        if isinstance(value,ast.IfExp):return event_values(value.body)|event_values(value.orelse)
        if isinstance(value,ast.BinOp) and isinstance(value.left,ast.Name) and value.left.id=='label' and isinstance(value.right,ast.Constant):return {label+value.right.value for label in ['commit','rollback']}
        return set()
    for node in ast.walk(tree):
        if isinstance(node,ast.Call) and isinstance(node.func,ast.Attribute) and node.func.attr in {'_observe','_boundary','_finish','emit'} and node.args:events|=event_values(node.args[0])
        if isinstance(node,ast.Dict):
            for key,value in zip(node.keys,node.values):
                if isinstance(key,ast.Constant) and key.value=='event':events|=event_values(value)
        if isinstance(node,ast.Assign) and any(isinstance(target,ast.Name) and target.id=='end' for target in node.targets) and isinstance(node.value,ast.Call) and isinstance(node.value.func,ast.Attribute) and isinstance(node.value.func.value,ast.Dict):
            for value in node.value.func.value.values:events|=event_values(value)
            for value in node.value.args[1:]:events|=event_values(value)
    assert events<=W.EVENTS,events-W.EVENTS
    print('PASS V2 ownership/digest/pin/no-build/no-pull/rerun/shared-flock; required event schema/reconstruction; exact closed ordering; frozen core event coverage; unknown functions omitted, never echoed')


def release_receipt_fixture():
    spec=importlib.util.spec_from_file_location('release_receipt',ROOT/'scripts/writer-release-receipt.py');R=importlib.util.module_from_spec(spec);spec.loader.exec_module(R)
    meta={'head_sha':R.SOURCE,'event':'push','status':'completed','conclusion':'success','run_attempt':1,'path':'.github/workflows/release-wheel.yml','head_branch':'v0.1.190'}
    jobs={'jobs':[B_JOB]}
    log=B_LOG
    for changes in [{},{'head_sha':'0'*40},{'run_attempt':2},{'conclusion':'failure'},{'path':'other.yml'}]:
        def api(path):return json.dumps({**meta,**changes}) if path=='runs/48057630323' else json.dumps(jobs) if '/jobs?' in path else log
        out=io.StringIO();err=io.StringIO()
        with patch.dict(os.environ,{'RELEASE_RUN_ID':'48057630323'}),patch.object(R,'api',side_effect=api),contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            code=R.main()
        assert code==(0 if not changes else 1)
        if not changes:assert json.loads(out.getvalue())['digest']==B_DIGEST
        else:assert not out.getvalue() and err.getvalue()=='fixed_release_receipt_unavailable\n'
    print('PASS exact B successful source/workflow/tag/attempt/job digest receipt; mismatches rejected without raw CI log output')


if __name__=='__main__':review_v2_counterexamples();release_receipt_fixture()


def review_v3_counterexamples():
    for kind in ['enable_proof_drift','restore_proof_drift','final_proof_drift','final_name_drift']:
        lifecycle(kind)
    with patch.object(W,'inspect',return_value=[False]*5) as read:
        W.dedicated_proof('e'*64,123,'fixed_marker')
        assert read.call_args.args[1]=='e'*64
    spec=importlib.util.spec_from_file_location('release_pair',ROOT/'scripts/writer-release-receipt.py')
    R=importlib.util.module_from_spec(spec);spec.loader.exec_module(R)
    def stamped(*lines):return ''.join('2026-12-08T12:00:00Z '+line+'\n' for line in lines)
    start='Pulling '+R.TARGET+' attempt 1'
    digest='Digest: sha256:'+'f'*64
    status='Status: Downloaded newer image for '+R.TARGET
    end='Pulled immutable Nexus image on Tencent: '+R.TARGET
    health='Production Nexus is healthy at version 0.1.190'
    good=stamped(start,digest,status,end,health)
    assert R.paired_digest(good)=='sha256:'+'f'*64
    cases=[
        stamped('Nexus image already exists on Tencent: '+R.TARGET,'Pulling foreign/image:v1 attempt 1',digest,health),
        good+stamped('Pulling foreign/image:v1 attempt 1',digest),
        stamped(start.replace(R.TARGET,R.TARGET+'-similar'),digest,status,end,health),
        stamped(start,digest,digest,status,end,health),
        stamped(digest,status,end,health),stamped(start,digest,status,health),
        stamped(start,digest,'Status: Downloaded newer image for foreign/image:v1',end,health)]
    for log in cases:
        try:R.paired_digest(log)
        except ValueError:pass
        else:raise AssertionError('unpaired release digest accepted')
    print('PASS V3 full-CID dedicated proof and enable/restore/final-name drift; fixed target pull/status/end digest pairing, cache/foreign/multiple/similar/missing/ambiguous rejected')


if __name__=='__main__':review_v3_counterexamples()


def retry_pair_fixture():
    spec=importlib.util.spec_from_file_location('retry_pair',ROOT/'scripts/writer-release-receipt.py')
    R=importlib.util.module_from_spec(spec);spec.loader.exec_module(R)
    workflow=yaml.safe_load((ROOT/'.github/workflows/deploy-tencent.yml').read_text())
    step=next(s for s in workflow['jobs']['deploy']['steps'] if s.get('name')=='Ensure immutable Nexus image on Tencent')
    with tempfile.TemporaryDirectory(prefix='fixed-release-loop-') as directory:
        root=Path(directory);binary=root/'bin';binary.mkdir();count=root/'pull_count'
        scripts={
            'ssh':"import os,sys;os.execv('/bin/bash',['bash','-c',sys.argv[-1]])",
            'timeout':"import os,sys;os.execvp(sys.argv[2],sys.argv[2:])",
            'sleep':"pass",
            'docker':"import os,sys;from pathlib import Path;p=Path(os.environ['PULL_COUNT']);n=int(p.read_text()) if p.exists() else 0;a=sys.argv[1:];\nif a[:2]==['image','inspect']:sys.exit(0 if n>=int(os.environ['SUCCEED_AT']) else 1)\nif a[0]=='login':sys.stdin.read();sys.exit(0)\nif a[0]=='logout':sys.exit(0)\nif a[0]=='pull':\n n+=1;p.write_text(str(n));\n if n<int(os.environ['SUCCEED_AT']):sys.exit(1)\n print('Digest: sha256:'+'f'*64);print('Status: Downloaded newer image for '+a[-1]);sys.exit(0)\nsys.exit(9)"}
        for name,body in scripts.items():
            path=binary/name;path.write_text('#!'+sys.executable+'\n'+body+'\n');path.chmod(0o700)
        env={**os.environ,'PATH':str(binary)+os.pathsep+os.environ['PATH'],'PULL_COUNT':str(count),'TCR_IMAGE':R.TARGET.rsplit(':',1)[0],'NEXUS_IMAGE_TAG':R.TARGET.rsplit(':',1)[1],'TCR_REGISTRY':'fixture.invalid','TCR_USERNAME':'fixture','TCR_PASSWORD':'PRIVATE_FIXTURE','TENCENT_USER':'fixture','TENCENT_HOST':'fixture.invalid'}
        for succeed in [1,3,6]:
            count.unlink(missing_ok=True)
            result=subprocess.run(['bash','-c',step['run']],env={**env,'SUCCEED_AT':str(succeed)},stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=10)
            assert result.returncode==0 and 'PRIVATE' not in result.stdout+(result.stderr or '')
            assert int(count.read_text())==succeed
            log=''.join('2026-12-08T12:00:00Z '+line+'\n' for line in result.stdout.splitlines())+'2026-12-08T12:00:01Z Production Nexus is healthy at version 0.1.190\n'
            try:got=R.paired_digest(log)
            except ValueError as error:raise AssertionError(repr(log)) from error
            assert got=='sha256:'+'f'*64
            if succeed==3:three=log
    fail='2026-12-08T12:00:00Z Pull connection failed; retrying after 15s\n'
    negatives=[three.replace(fail,'',1),three.replace('attempt 2','attempt 4'),three.replace('attempt 3','attempt 7'),three.replace('attempt 3','attempt 2'),three.replace(fail,fail+'2026-12-08T12:00:00Z Digest: sha256:'+'e'*64+'\n',1),three.split('Pulled immutable')[0],three+three]
    for log in negatives:
        try:R.paired_digest(log)
        except ValueError:pass
        else:raise AssertionError('incomplete or ambiguous retry chain accepted')
    print('PASS exact deployed shell with local fakeSSH/Docker: first/third/sixth success, contiguous complete failure boundaries; missing/gapped/duplicate/over6/foreign digest/truncated/multiple success refused')


if __name__=='__main__':retry_pair_fixture()


def original_attempt_identity_fixture():
    spec=importlib.util.spec_from_file_location('original_pair',ROOT/'scripts/writer-release-receipt.py')
    R=importlib.util.module_from_spec(spec);spec.loader.exec_module(R)
    metadata={'head_sha':R.SOURCE,'event':'push','status':'completed','conclusion':'success','run_attempt':1,'path':'.github/workflows/release-wheel.yml','head_branch':'v0.1.190'}
    jobs_path='runs/48057630323/attempts/1/jobs?per_page=100'
    for changes in [{},{'run_attempt':2},{'id':147450092829},{'run_id':48057630324},{'head_sha':'0'*40},{'run_url':'https://api.github.com/repos/foreign/repo/actions/runs/48057630323'},{'status':'in_progress'}]:
        calls=[]
        def api(path):
            calls.append(path)
            if path=='runs/48057630323':return json.dumps(metadata)
            if path==jobs_path:return json.dumps({'jobs':[{**B_JOB,**changes}]})
            assert not changes,'invalid job identity reached logs'
            assert path=='jobs/147450092828/logs'
            return B_LOG
        out=io.StringIO();err=io.StringIO()
        with patch.dict(os.environ,{'RELEASE_RUN_ID':'48057630323'}),patch.object(R,'api',side_effect=api),contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):code=R.main()
        assert code==(1 if changes else 0)
        assert calls[:2]==['runs/48057630323',jobs_path]
        if changes:assert len(calls)==2 and not out.getvalue()
        else:assert json.loads(out.getvalue())['digest']==B_DIGEST
    original_lines=B_LOG.splitlines(keepends=True)
    # Delete everything after first start through third start inclusive.
    shortened=''.join([original_lines[0]]+original_lines[5:])
    assert R.paired_digest(shortened)==B_DIGEST
    for log in [shortened,B_LOG.replace('attempt 3','attempt 4'),B_LOG.replace('Pull connection failed; retrying after 15s\n','',1),B_LOG.replace(B_DIGEST,'sha256:'+'e'*64)]:
        try:R.original_digest(log)
        except ValueError:pass
        else:raise AssertionError('changed original B chain accepted')
    assert R.original_digest(B_LOG)==B_DIGEST
    print('PASS attempt1 endpoint plus original job147450092828/run/source/repo ownership before any logs; attempt2 race refused; original1fail/2fail/3success+observed digest pinned; actual-style deleted segment/forged first success rejected')


if __name__=='__main__':original_attempt_identity_fixture()
