"""Preload one fixed image from the running base; never run or replace Nexus."""
import fcntl
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

SOURCE = 'be1a373f4e59f2c0c193ffb3ed8437aae77a22bc'
BASE_SOURCE = '6bf642417b291e0017a567e9b639e8f9546c7a46'
BASE_ID = 'sha256:cbc99305cf4db6f8a26d60db10f41853547c2f39327a5b7b5fb3d02683a4a072'
REPO = 'hkccr.ccs.tencentyun.com/mino/mino-nexus'
BASE_TAG = REPO + ':0.1.192-' + BASE_SOURCE
BASE_DIGEST = REPO + '@' + BASE_ID
TARGET = REPO + ':0.1.193-' + SOURCE
ROLLBACK = 'mino-rollback:0.1.192-' + BASE_SOURCE
CONTAINER = 'mino-production-nexus-1'
VOLUME = 'mino-production_mino-data'
SNAPSHOT = '[{{json .Id}},{{json .Config.Image}},{{json .Image}},{{json .State.Status}},{{json .State.Health.Status}},{{json .State.StartedAt}},{{json .RestartCount}}]'


class Refusal(Exception):
    pass


def docker(args, *, missing=False, timeout=30):
    result = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        if missing and result.returncode == 1 and ('No such image' in result.stderr or 'No such object' in result.stderr):
            return None
        raise Refusal('docker_operation_failed')
    if len(result.stdout) > 65536:
        raise Refusal('metadata_budget_exceeded')
    return result.stdout.strip()


def inspect(kind, target, template, *, missing=False):
    value = docker([*kind, '--format', template, target], missing=missing)
    return None if value is None else json.loads(value)


def baseline():
    value = inspect(['inspect'], CONTAINER, SNAPSHOT)
    if (not isinstance(value, list) or len(value) != 7 or not re.fullmatch('[a-f0-9]{64}', str(value[0]))
            or value[0] != 'eb3cd0dc31a76a9fd76448aac842cdb13502e4e2b0ecacf7def460244fc7446c'
            or value[1] not in {BASE_TAG, BASE_ID}
            or value[2:5] != [BASE_ID, 'running', 'healthy']):
        raise Refusal('running_baseline_changed')
    mount = inspect(['inspect'], CONTAINER,
                    '[{{range .Mounts}}{{if eq .Destination "/data"}}{{json .Name}},{{json .RW}}{{end}}{{end}}]')
    if mount != [VOLUME, True]:
        raise Refusal('data_volume_changed')
    if docker(['ps', '--no-trunc', '-q', '--filter', 'volume=' + VOLUME]).splitlines() != [value[0]]:
        raise Refusal('unexpected_volume_consumers')
    stored = inspect(['image', 'inspect'], BASE_ID, '[{{json .Id}},{{json (index .Config.Labels "org.opencontainers.image.revision")}},{{json .Architecture}}]')
    if stored != [BASE_ID, BASE_SOURCE, 'amd64']:
        raise Refusal('rollback_digest_unverified')
    return value


def prepare(root, expected_hash):
    wheel = root / 'mino_nexus-0.1.193-py3-none-any.whl'
    if not re.fullmatch('[a-f0-9]{64}', expected_hash) or hashlib.sha256(wheel.read_bytes()).hexdigest() != expected_hash:
        raise Refusal('wheel_hash_mismatch')
    with zipfile.ZipFile(wheel) as archive:
        if any(name.startswith(('site/', 'node_modules/')) for name in archive.namelist()):
            raise Refusal('unexpected_frontend_content')
        build = json.loads(archive.read('mino_nexus/BUILD.json'))
        if build.get('source_commit') != SOURCE or build.get('dirty') is not False or archive.read('mino_nexus/VERSION').decode().strip() != '0.1.193':
            raise Refusal('wheel_source_mismatch')
    before = baseline()
    old_target = inspect(['image', 'inspect'], TARGET, '{{json .Id}}', missing=True)
    if old_target is not None:
        raise Refusal('candidate_tag_already_exists')
    rollback = inspect(['image', 'inspect'], ROLLBACK, '{{json .Id}}', missing=True)
    if rollback is not None and rollback != BASE_ID:
        raise Refusal('rollback_tag_conflict')
    if rollback is None:
        docker(['tag', BASE_ID, ROLLBACK])
    if inspect(['image', 'inspect'], ROLLBACK, '{{json .Id}}') != BASE_ID:
        raise Refusal('rollback_pin_failed')
    (root / '.dockerignore').write_text('*\n!Dockerfile\n!mino_nexus-0.1.193-py3-none-any.whl\n')
    (root / 'Dockerfile').write_text(
        'FROM ' + ROLLBACK + '\nUSER root\n'
        'COPY mino_nexus-0.1.193-py3-none-any.whl /tmp/nexus.whl\n'
        'RUN mv /tmp/nexus.whl /tmp/mino_nexus-0.1.193-py3-none-any.whl && '
        'python -B -m pip install --no-index --no-deps --force-reinstall /tmp/mino_nexus-0.1.193-py3-none-any.whl && '
        'rm /tmp/mino_nexus-0.1.193-py3-none-any.whl\n'
        'RUN python -B -c \'import importlib.util,pathlib,json; p=pathlib.Path(importlib.util.find_spec("mino_nexus").origin).parent; assert (p/"VERSION").read_text().strip()=="0.1.193"; assert json.loads((p/"BUILD.json").read_text())["source_commit"]=="be1a373f4e59f2c0c193ffb3ed8437aae77a22bc"\'\n'
        'USER 10001:10001\n', encoding='utf-8')
    with (root / 'build.private.log').open('wb') as log:
        result = subprocess.run(['docker', 'build', '--pull=false', '--network=none', '--iidfile', str(root / 'image-id'),
                                 '--label', 'org.opencontainers.image.revision=' + SOURCE,
                                 '--label', 'org.opencontainers.image.version=0.1.193',
                                 '--label', 'io.mino.base-image-id=' + BASE_ID,
                                 '-t', TARGET, str(root)], stdout=log, stderr=subprocess.STDOUT, timeout=900)
    if result.returncode:
        raise Refusal('image_build_failed')
    image_id = (root / 'image-id').read_text().strip()
    if not re.fullmatch('sha256:[a-f0-9]{64}', image_id):
        raise Refusal('invalid_candidate_image_id')
    actual = inspect(['image', 'inspect'], TARGET,
                     '[{{json .Id}},{{json .RepoDigests}},{{json (index .Config.Labels "org.opencontainers.image.revision")}},{{json .Architecture}}]')
    if actual[0] != image_id or actual[2:] != [SOURCE, 'amd64']:
        raise Refusal('candidate_image_unverified')
    after = baseline()
    if before != after:
        raise Refusal('running_container_changed_during_prepare')
    return {'ok': True, 'source_commit': SOURCE, 'candidate_tag': TARGET, 'candidate_image_id': image_id,
            'candidate_repo_digests': actual[1], 'wheel_sha256': expected_hash,
            'container_id': before[0], 'runtime_image_id': BASE_ID, 'runtime_source': BASE_SOURCE,
            'runtime_started_at': before[5], 'runtime_restart_count': before[6], 'data_volume': VOLUME,
            'rollback_image_id': BASE_ID, 'rollback_local_pin': ROLLBACK,
            'running_container_unchanged': True, 'shared_volume_executor_started': False,
            'cutover_executed': False, 'limits': 'Preload only; no admission barrier or handover proof'}


def main():
    root = Path(__file__).resolve().parent
    if not re.fullmatch('/tmp/sr035-account193-prepare\\.[A-Za-z0-9]{6}', str(root)):
        print(json.dumps({'ok': False, 'reason_code': 'private_build_directory_invalid'}))
        return 1
    try:
        with open('/home/ubuntu/mino-production/.deploy.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if shutil.disk_usage('/').free < 3 * 1024**3:
                raise Refusal('insufficient_disk_space')
            result = prepare(root, sys.argv[1])
    except BlockingIOError:
        result = {'ok': False, 'reason_code': 'deployment_lock_busy', 'cutover_executed': False}
    except Refusal as exc:
        result = {'ok': False, 'reason_code': str(exc), 'cutover_executed': False}
    except Exception:
        result = {'ok': False, 'reason_code': 'prepare_unknown', 'cutover_executed': False}
    finally:
        shutil.rmtree(root)
    print(json.dumps(result, sort_keys=True))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
