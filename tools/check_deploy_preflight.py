#!/usr/bin/env python3
"""Offline executable fixtures; no real SSH, Docker, credentials or host access."""
import contextlib
import copy
import hashlib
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

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('preflight', ROOT/'scripts/nexus-deploy-preflight.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def remote_fixture(change=None, failure=None, config_failure=False, replacement=None):
    image_id = 'sha256:' + 'a'*64
    values = {
        (module.CONTAINER,'.Id'):'e'*64,
        (module.CONTAINER,'.Config.Image'):module.IMAGE,
        (module.CONTAINER,'.Image'):image_id,
        (module.CONTAINER,'.State.Status'):'running',
        (module.CONTAINER,'.State.Health.Status'):'healthy',
        (module.CONTAINER,'.RestartCount'):0,
        (image_id,'.RepoDigests'):[module.DIGEST],
        (module.IMAGE,'.Id'):image_id,
        (module.IMAGE,'.RepoDigests'):[module.DIGEST],
    }
    labels={'project':'mino-production','service':'nexus','project.working_dir':str(module.ROOT),
            'project.config_files':str(module.ROOT/'docker-compose.yml')}
    values.update({(module.CONTAINER,'(index .Config.Labels "com.docker.compose.'+k+'")'):v for k,v in labels.items()})
    if change: values.update(change)
    calls=[]
    def run(command, **kwargs):
        calls.append(command)
        assert command[0]=='docker' and command[1:2] in (['inspect'],['image'])
        assert command[1:-3] in (['inspect'],['image','inspect'])
        assert command[-3]=='--format'
        import re
        fields=re.findall(r'\{\{json (.*?)\}\}',command[-2])
        assert command[-2] in ('{{json .RepoDigests}}','[{{json .Id}},{{json .RepoDigests}}]',
            '[{{json .Id}},{{json .Config.Image}},{{json .Image}}]',
            '['+','.join('{{json '+f+'}}' for f in ['.Id','.Config.Image','.Image','.State.Status','.State.Health.Status','.RestartCount']+
                ['(index .Config.Labels "com.docker.compose.'+n+'")' for n in labels])+']')
        keys=[(command[-1],f) for f in fields]
        assert all(k in values for k in keys),command
        if failure in keys:return subprocess.CompletedProcess(command,1,'','ENV_SECRET private Docker error')
        result=[values[k] for k in keys]
        if len(fields)==3 and replacement is not None:result=replacement
        return subprocess.CompletedProcess(command,0,json.dumps(result if command[-2].startswith('[') else result[0]),'')
    def hash_config(path):
        assert path==module.ROOT/'docker-compose.yml'
        if config_failure:raise FileNotFoundError('ENV_SECRET')
        return 'd'*64
    output=io.StringIO()
    with patch.object(module,'CI_SOURCE_SHA','b'*40,create=True),patch.object(module,'CI_SCRIPT_SHA256','c'*64,create=True), \
            patch.object(module.subprocess,'run',side_effect=run),patch.object(module,'config_hash',side_effect=hash_config),contextlib.redirect_stdout(output):
        code=module.main()
    assert 'ENV_SECRET' not in output.getvalue()
    assert all(not set(c)&{'pull','up','restart','stop','logs','exec','rm','prune'} for c in calls)
    return code,json.loads(output.getvalue())


def main():
    current=yaml.safe_load((ROOT/'.github/workflows/host-maintenance.yml').read_text())
    # HEAD is the baseline while preparing; after commit use its fixed trusted SHA.
    baseline=yaml.safe_load(subprocess.check_output(['git','show','9a975a6e50865db964f7d7d85f8faf04912f7ca5:.github/workflows/host-maintenance.yml'],cwd=ROOT,text=True))
    assert current['permissions']==baseline['permissions']=={'contents':'read'}
    assert current['env']==baseline['env']
    event_key='on' if 'on' in current else True
    expected=copy.deepcopy(baseline[event_key]);expected['workflow_dispatch']['inputs']['task']['options'].extend(['deployment-preflight','writer-observation-window'])
    expected['workflow_dispatch']['inputs']['release_run_id']={'description':'Exact successful fixed 0.1.190 release run, required only for writer window','required':False,'type':'string','default':''}
    assert current[event_key]==expected
    original=copy.deepcopy(current['jobs']['maintenance']);original['if']=baseline['jobs']['maintenance']['if']
    assert original==baseline['jobs']['maintenance']
    assert current['jobs']['scout-recovery']==baseline['jobs']['scout-recovery']
    for mode in ['report','scout-recovery','free-disk','deep-disk','deployment-preflight','writer-observation-window']:
        selected=[]
        for name,job in current['jobs'].items():
            expression=job['if'].replace('inputs.task',repr(mode)).replace('github.run_attempt','1').replace('&&','and')
            if eval(expression,{'__builtins__':{}}): selected.append(name)
        assert selected==(['writer-observation-window'] if mode=='writer-observation-window' else ['deployment-preflight'] if mode=='deployment-preflight' else ['scout-recovery'] if mode=='scout-recovery' else ['maintenance'])
    assert remote_fixture()[0]==0
    for change in [
        {(module.CONTAINER,'.Config.Image'):'unexpected'},
        {(module.CONTAINER,'.Image'):'--invalid'},
        {(module.CONTAINER,'.State.Health.Status'):'unhealthy'},
        {(module.CONTAINER,'(index .Config.Labels "com.docker.compose.service")'):'another-service'},
        {('sha256:'+'a'*64,'.RepoDigests'):[]},
        {(module.IMAGE,'.RepoDigests'):[]}]:
        assert remote_fixture(change)[0]!=0
    assert remote_fixture(failure=(module.IMAGE,'.Id'))[0]!=0
    assert remote_fixture(config_failure=True)[0]!=0
    for replacement in [['f'*64,module.IMAGE,'sha256:'+'a'*64],['e'*64,'different','sha256:'+'a'*64],['e'*64,module.IMAGE,'sha256:'+'b'*64]]:
        assert remote_fixture(replacement=replacement)[1]['reason_code']=='container_changed_during_collection'
    code,receipt=remote_fixture()
    assert code==0 and receipt['collection_started_at_utc']<=receipt['collection_finished_at_utc']
    assert list(receipt['config_sha256'])==[str(module.ROOT/'docker-compose.yml')]
    with tempfile.TemporaryDirectory(prefix='preflight-fixture-') as directory:
        root=Path(directory);fake=root/'bin';fake.mkdir()
        for name,body in {
            'ssh-keyscan':"print('pinned public key')",
            'ssh-keygen':"import os;print('256 '+os.environ.get('FIXTURE_FINGERPRINT','SHA256:fixture')+' fixture')",
            'sha256sum':"import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest()+'  '+sys.argv[1])",
            'ssh':"import json,os,sys;from pathlib import Path;assert 'DEPLOY_SSH_KEY' not in os.environ;Path(os.environ['FIXTURE_MARKER']).write_text(json.dumps(sys.argv[1:]));Path(os.environ['FIXTURE_PAYLOAD']).write_text(sys.stdin.read());print('{\"ok\":true}');sys.exit(int(os.environ.get('FIXTURE_SSH_EXIT','0')))",
        }.items():
            path=fake/name;path.write_text('#!'+sys.executable+'\nimport os,sys\nif os.environ.get("FIXTURE_FAIL_TOOL")=='+repr(name)+':sys.exit(9)\n'+body+'\n');path.chmod(0o700)
        env={**os.environ,'PATH':str(fake)+os.pathsep+os.environ['PATH'],'TENCENT_HOST':'fixture.invalid','TENCENT_USER':'fixture',
             'HOST_FINGERPRINT':'SHA256:fixture','DEPLOY_SSH_KEY':'PRIVATE_KEY_FIXTURE_DO_NOT_LOG','RUNNER_TEMP':str(root),
             'GITHUB_SHA':'b'*40,'FIXTURE_MARKER':str(root/'ssh-called'),'FIXTURE_PAYLOAD':str(root/'payload')}
        script=ROOT/'.github/scripts/run-nexus-deploy-preflight.sh'
        result=subprocess.run(['bash',str(script)],env=env,capture_output=True,text=True)
        assert result.returncode==0,result.stderr
        assert not list(root.glob('nexus-preflight.*'))
        assert 'PRIVATE_KEY_FIXTURE' not in result.stdout+result.stderr
        args=json.loads((root/'ssh-called').read_text());assert args[-2:]==['fixture@fixture.invalid','python3 -B -']
        assert 'StrictHostKeyChecking=yes' in args
        assert 'IdentitiesOnly=yes' in args
        payload=(root/'payload').read_text();assert payload.endswith((ROOT/'scripts/nexus-deploy-preflight.py').read_text())
        assert 'CI_SOURCE_SHA = "'+'b'*40+'"' in payload
        for override in [{'FIXTURE_FINGERPRINT':'SHA256:wrong'},{'TENCENT_HOST':'bad;touch SENTINEL'},{'TENCENT_USER':'root;bad'}, {'GITHUB_SHA':'$(command)'},{'DEPLOY_SSH_KEY':''}]:
            (root/'ssh-called').unlink(missing_ok=True)
            result=subprocess.run(['bash',str(script)],env={**env,**override},capture_output=True,text=True)
            assert result.returncode!=0 and not (root/'ssh-called').exists()
            assert not list(root.glob('nexus-preflight.*'))
            assert 'PRIVATE_KEY_FIXTURE' not in result.stdout+result.stderr
        result=subprocess.run(['bash',str(script)],env={**env,'FIXTURE_SSH_EXIT':'7'},capture_output=True,text=True)
        assert result.returncode==7 and not list(root.glob('nexus-preflight.*'))
        assert 'PRIVATE_KEY_FIXTURE' not in result.stdout+result.stderr
        for tool in ['ssh-keyscan','ssh-keygen','sha256sum']:
            result=subprocess.run(['bash',str(script)],env={**env,'FIXTURE_FAIL_TOOL':tool},capture_output=True,text=True)
            assert result.returncode!=0 and not list(root.glob('nexus-preflight.*'))
            assert 'PRIVATE_KEY_FIXTURE' not in result.stdout+result.stderr
        config=root/'docker-compose.yml';config.write_text('services: {}\n')
        assert module.config_hash(config)==hashlib.sha256(config.read_bytes()).hexdigest()
        link=root/'link';link.symlink_to(config)
        try:module.config_hash(link)
        except OSError:pass
        else:raise AssertionError('Symlink configuration accepted')
    print('PASS: isolated mode matrix/old jobs unchanged; fixed read-only inspect allowlist; runtime/rollback/identity failures; pinned fingerprint; injection refusal; stdin exact source; no Env/key/DB/log output; Compose-only final-component no-follow hash; consistent container window/replacement rejection; runner cleanup/empty-key refusal/secret unset')


if __name__=='__main__':main()
