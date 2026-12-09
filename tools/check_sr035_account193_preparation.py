"""Offline command-level safety checks for fixed image preloading, no Docker daemon."""
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import zipfile
import hashlib

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('prepare', ROOT / 'scripts/prepare-sr035-account193-image.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

for mode in ('success', 'wrong_baseline', 'wrong_volume', 'extra_consumer', 'bad_rollback',
             'target_exists', 'rollback_conflict', 'container_drift', 'build_failed', 'wrong_arch', 'bad_wheel'):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        wheel = root / 'mino_nexus-0.1.193-py3-none-any.whl'
        with zipfile.ZipFile(wheel, 'w') as z:
            z.writestr('mino_nexus/VERSION', '0.1.193')
            z.writestr('mino_nexus/BUILD.json', json.dumps({'source_commit':m.SOURCE, 'dirty':False}))
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        calls = []; snapshots = [0]; pinned = [False]; target = [False]
        cid = 'eb3cd0dc31a76a9fd76448aac842cdb13502e4e2b0ecacf7def460244fc7446c'; iid = 'sha256:' + 'b' * 64
        def invoke(command, **kw):
            calls.append(command)
            assert command[0] == 'docker'
            assert command[1] in ('inspect', 'image', 'ps', 'tag', 'build'), command
            assert not any(x in ('run', 'exec', 'stop', 'restart', 'compose', 'prune', 'rm', 'push') for x in command), command
            if command[1] == 'build':
                assert '--network=none' in command and '--pull=false' in command
                assert str(root) == command[-1]
                text=(root/'Dockerfile').read_text()
                assert 'FROM '+m.ROLLBACK in text and '--no-deps' in text and '--no-index' in text
                assert 'BUILD.json' in text and m.SOURCE in text
                assert not any(x in text for x in ('ENTRYPOINT', 'CMD ', '/data'))
                (root/'image-id').write_text(iid);target[0]=True
                return SimpleNamespace(returncode=1 if mode=='build_failed' else 0)
            if command[1] == 'tag':
                assert command[2:] == [m.BASE_ID, m.ROLLBACK]
                pinned[0]=True
                return SimpleNamespace(returncode=0, stdout='', stderr='')
            if command[1] == 'ps':
                value=cid+('\n'+'c'*64 if mode=='extra_consumer' else '')
                return SimpleNamespace(returncode=0, stdout=value, stderr='')
            if command[1] == 'inspect':
                if '.Mounts' in command[3]:
                    value=[m.VOLUME if mode!='wrong_volume' else 'wrong', True]
                else:
                    snapshots[0]+=1
                    value=[cid, m.BASE_TAG, m.BASE_ID, 'running', 'healthy', 'time', 0]
                    if mode=='wrong_baseline':value[2]=iid
                    if mode=='container_drift' and snapshots[0]>1:value[0]='d'*64
            elif command[-1] == m.BASE_ID:
                value=[m.BASE_ID, m.BASE_SOURCE if mode!='bad_rollback' else 'wrong', 'amd64']
            elif command[-1] == m.ROLLBACK:
                if mode=='rollback_conflict':value=iid
                elif pinned[0]:value=m.BASE_ID
                else:return SimpleNamespace(returncode=1,stdout='',stderr='No such image')
            elif not target[0]:
                if mode=='target_exists':value=iid
                else:return SimpleNamespace(returncode=1,stdout='',stderr='No such image')
            else:value=[iid, [], m.SOURCE, 'arm64' if mode=='wrong_arch' else 'amd64']
            return SimpleNamespace(returncode=0,stdout=json.dumps(value),stderr='')
        with patch.object(m.subprocess,'run',invoke):
            try:
                receipt=m.prepare(root,'0'*64 if mode=='bad_wheel' else digest)
                assert mode=='success',mode
                assert receipt['cutover_executed'] is False and receipt['running_container_unchanged'] is True
                assert receipt['candidate_repo_digests']==[]
            except m.Refusal:
                assert mode!='success',mode
        if mode in ('wrong_baseline','wrong_volume','extra_consumer','bad_rollback','target_exists','rollback_conflict','bad_wheel'):
            assert not any(c[1]=='build' for c in calls),mode
print('PASS: eleven isolated preload scenarios; no run/exec/compose/volume mounts; drift and conflicts refuse')
