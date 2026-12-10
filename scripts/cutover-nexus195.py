"""One accepted-risk maintenance replacement, with single-writer and bounded rollback."""
import datetime
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
import tarfile

ROOT = Path('/home/ubuntu/mino-production')
CONTAINER = 'mino-production-nexus-1'
VOLUME = 'mino-production_mino-data'
BASE = 'sha256:39d9fc4b261cb9a491ceb65be8bfe7d17db1dcaf77a48f9d203d48e089f91b21'
TARGET = os.environ['TARGET_IMAGE_ID']
SOURCE = os.environ['TARGET_SOURCE_COMMIT']
BASE_SOURCE = 'a6fa0ee1079352f659957872f7cfbcd3ed60855c'
INSTANCE = '00ac3b31-b3bb-4b6b-95c4-2d5d9e8a3866'
BASE_TAG = '0.1.194-' + BASE_SOURCE
TARGET_TAG = '0.1.195-' + SOURCE
REPO = 'hkccr.ccs.tencentyun.com/mino/mino-nexus'
PIN = ROOT / 'docker-compose.image-pin.json'
BASE_COMPOSE = ROOT / 'docker-compose.yml'
HEALTH = 'https://nexus.minocc.top/health'
IDENTITY = 'https://nexus.minocc.top/sys/server_info'


class Failure(Exception):
    pass


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def run(args, *, timeout=60):
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise Failure('command_failed')
    return result.stdout.strip()


def inspect(kind, target, template):
    return json.loads(run(['docker', *kind, '--format', template, target], timeout=15))


def identity():
    value = inspect(['inspect'], CONTAINER,
        '[{{json .Id}},{{json .Image}},{{json .State.Status}},{{json .State.StartedAt}},{{json .RestartCount}}]')
    if not re.fullmatch('[a-f0-9]{64}', str(value[0])):
        raise Failure('container_identity_invalid')
    mounts = inspect(['inspect'], CONTAINER,
        '[{{range .Mounts}}{{if eq .Destination "/data"}}{{json .Name}},{{json .RW}}{{end}}{{end}}]')
    if mounts != [VOLUME, True]:
        raise Failure('volume_changed')
    return dict(container_id=value[0], image_id=value[1], state=value[2], started_at=value[3], restarts=value[4], volume=VOLUME)


def consumers():
    return run(['docker', 'ps', '--no-trunc', '-q', '--filter', 'volume=' + VOLUME], timeout=15).splitlines()


def empty_volume():
    if consumers():
        raise Failure('volume_still_has_running_consumer')


def atomic(path, content):
    tmp = path.with_name(path.name + '.maintenance-next')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def pin(image):
    if image not in {BASE, TARGET}:
        raise Failure('image_not_fixed')
    atomic(PIN, json.dumps({'services': {'nexus': {'image': image}}}).encode())


def compose(*args):
    return run(['docker', 'compose', '-p', 'mino-production', '-f', str(BASE_COMPOSE), '-f', str(PIN), *args], timeout=90)


def stop():
    compose('stop', '--timeout', '60', 'nexus')
    empty_volume()


def start(image):
    empty_volume()
    pin(image)
    compose('up', '-d', '--no-build', '--pull', 'never', '--no-deps', 'nexus')


def public_json(url):
    value = run(['curl', '--fail', '--silent', '--show-error', '--max-time', '5', url], timeout=8)
    return json.loads(value)


def health(version, source):
    try:
        value, identity = public_json(HEALTH), public_json(IDENTITY)['data']
        if (value.get('ok') is True and value.get('nexus_version') == version
                and identity.get('version') == version and identity.get('source_commit') == source
                and identity.get('instance_id') == INSTANCE
                and identity.get('dirty') is False and identity.get('source_unchanged') is True):
            return {**{k: value.get(k) for k in ('ok', 'nexus_version', 'nodes', 'nodes_alive')},
                    'source_commit': identity['source_commit'], 'instance_id': identity['instance_id']}
    except Exception:
        pass
    return None


def ready(image, version, source, seconds=180):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            current = identity()
            status = inspect(['inspect'], CONTAINER, '{{json .State.Health.Status}}')
            external = health(version, source)
            if (current['image_id'] == image and current['state'] == 'running' and status == 'healthy'
                    and external is not None and consumers() == [current['container_id']]):
                return {'identity': current, 'health': external, 'ready_at': now()}
        except Exception:
            pass
        time.sleep(3)
    raise Failure('readiness_timeout')


def update_env(original, tag, version):
    text = original.decode()
    for key, value in [('MINO_NEXUS_IMAGE_TAG',tag),('MINO_NEXUS_VERSION',version)]:
        text, count = re.subn(r'^' + key + r'=.*$', key + '=' + value, text, flags=re.M)
        if count == 0:
            text += '\n' + key + '=' + value + '\n'
    atomic(ROOT / '.env', text.encode())


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def backup(receipt, *, failed=False):
    empty_volume()
    folder = ROOT / 'backups'
    folder.mkdir(mode=0o700, exist_ok=True)
    label = 'failed195' if failed else 'before195'
    target = folder / ('mino-data-' + label + '-' + datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + os.environ['OPERATION_ID'] + '.tar.gz')
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        result = subprocess.run(['docker', 'run', '--rm', '--network=none', '--read-only',
            '--mount', 'type=volume,src=' + VOLUME + ',dst=/data,readonly', '--entrypoint', 'tar', BASE,
            '-czf', '-', '-C', '/data', '.'], stdout=stream, stderr=subprocess.PIPE, timeout=120)
        stream.flush()
        os.fsync(stream.fileno())
    if result.returncode or target.stat().st_size == 0:
        raise Failure('backup_failed')
    run(['gzip', '-t', str(target)], timeout=60)
    with tarfile.open(target, 'r:gz') as archive:
        primary = archive.getmember('./mino.db')
        if not primary.isfile() or primary.size < 512:
            raise Failure('backup_missing_data_file')
    empty_volume()
    key = 'failed_candidate_backup' if failed else 'backup'
    receipt[key] = {'path': str(target), 'bytes': target.stat().st_size,
                    'sha256': file_sha256(target), 'database_restored': False}
    return target


def verify_saved_image(path):
    with tarfile.open(path, 'r:gz') as archive:
        manifest = json.load(archive.extractfile('manifest.json'))
        if (len(manifest) != 1 or REPO + ':' + BASE_TAG not in manifest[0].get('RepoTags', [])):
            raise Failure('rollback_archive_manifest_invalid')
        config = archive.extractfile(manifest[0]['Config']).read()
        config_digest = 'sha256:' + hashlib.sha256(config).hexdigest()
        if config_digest == BASE:
            return 'config_digest'
        # Containerd image IDs address an OCI index/manifest, not the config blob.
        index = json.load(archive.extractfile('index.json'))
        visited = set()
        def linked(digest, active=False, depth=0):
            if not re.fullmatch('sha256:[a-f0-9]{64}', digest) or depth > 4 or len(visited) > 32:
                raise Failure('rollback_archive_descriptor_invalid')
            state = (digest, active)
            if state in visited:
                return False
            visited.add(state)
            member = archive.getmember('blobs/sha256/' + digest[7:])
            if member.size > 4 * 1024 * 1024:
                raise Failure('rollback_archive_descriptor_too_large')
            blob = archive.extractfile(member).read()
            if 'sha256:' + hashlib.sha256(blob).hexdigest() != digest:
                raise Failure('rollback_archive_descriptor_hash_invalid')
            descriptor = json.loads(blob)
            active = active or digest == BASE
            if active and descriptor.get('config', {}).get('digest') == config_digest:
                return True
            return any(linked(child['digest'], active, depth + 1) for child in descriptor.get('manifests', []))
        if not any(linked(descriptor['digest']) for descriptor in index.get('manifests', [])):
            raise Failure('rollback_archive_identity_invalid')
        return 'oci_descriptor_chain'


def pin_rollback_image(receipt):
    rollback_tag = 'mino-rollback:' + BASE_TAG
    run(['docker', 'tag', BASE, rollback_tag])
    if inspect(['image', 'inspect'], rollback_tag, '{{json .Id}}') != BASE:
        raise Failure('rollback_pin_changed')
    folder = ROOT / 'backups'
    folder.mkdir(mode=0o700, exist_ok=True)
    target = folder / ('image-nexus-' + BASE_TAG + '.tar.gz')
    if not target.exists():
        partial = target.with_suffix(target.suffix + '.partial')
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as file, gzip.GzipFile(fileobj=file, mode='wb', mtime=0) as compressed:
            process = subprocess.Popen(['docker', 'image', 'save', REPO + ':' + BASE_TAG], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                import shutil
                shutil.copyfileobj(process.stdout, compressed)
                process.stdout.close()
                process.wait(timeout=120)
                if process.returncode:
                    raise Failure('rollback_image_export_failed')
            finally:
                if process.poll() is None:
                    process.kill(); process.wait()
        run(['gzip', '-t', str(partial)], timeout=90)
        os.replace(partial, target)
    run(['gzip', '-t', str(target)], timeout=90)
    archive_identity = verify_saved_image(target)
    receipt['rollback_image_archive'] = {'path': str(target), 'bytes': target.stat().st_size,
        'sha256': file_sha256(target), 'image_id': BASE, 'identity_verification': archive_identity}


def perform():
    if (SOURCE != '586a19566bedb2d3af7d5323003c4cd4691da2d4' or TARGET != 'sha256:89992c0a5bf9f9be451a075b9039855d72d27a2511d8bf291b82a9f3aeb8f6c7'
            or not re.fullmatch('[a-f0-9]{40}', SOURCE) or not re.fullmatch('sha256:[a-f0-9]{64}', TARGET)
            or not re.fullmatch('[0-9]+', os.environ['OPERATION_ID'])):
        raise Failure('fixed_release_identity_invalid')
    receipt = {'operation': 'nexus195-single-writer-cutover', 'started_at': now(), 'source_commit': SOURCE,
        'risk_authorization': 'Current user authorized this 0.1.195 window via msg_f9ebd78d6b2a; Nexus only; no manual replay, client updates or resource release',
        'target_image_id': TARGET, 'rollback_image_id': BASE, 'cutover_executed': False,
        'business_replay_authorized': False, 'account_claims_performed': False, 'leases_cleared': False}
    before = identity(); receipt['before'] = before
    if before['image_id'] == TARGET:
        receipt.update(ok=True, already_switched=True, after=ready(TARGET, '0.1.195', SOURCE))
        return receipt
    if (before['image_id'] != BASE or before['state'] != 'running'
            or before['container_id'] != 'da89f831090e24225b1bed866fa89b92883bd34077b89887f433af809641bad0'
            or consumers() != [before['container_id']]):
        raise Failure('baseline_or_single_writer_changed')
    if health('0.1.194', BASE_SOURCE) is None:
        raise Failure('baseline_unhealthy')
    for image, tag in [(BASE, BASE_TAG), (TARGET, TARGET_TAG)]:
        value = inspect(['image', 'inspect'], REPO + ':' + tag, '[{{json .Id}},{{json .RepoDigests}}]')
        if value[0] != image or (REPO + '@' + image) not in (value[1] or []):
            raise Failure('immutable_image_not_available')
    for image in (BASE, TARGET):
        version = run(['docker', 'run', '--rm', '--network=none', '--entrypoint', 'python', image,
            '-B', '-c', 'from mino_nexus.core.schema_migrations import SCHEMA_VERSION; print(SCHEMA_VERSION)'])
        if version != '20':
            raise Failure('schema_contract_changed')
    build = json.loads(run(['docker', 'run', '--rm', '--network=none', '--entrypoint', 'python', TARGET, '-B', '-c',
        'import importlib.util,pathlib; p=pathlib.Path(importlib.util.find_spec("mino_nexus").origin).parent; print((p/"BUILD.json").read_text())']))
    if build.get('source_commit') != SOURCE or build.get('build_id') != 'nexus-0.1.195' or build.get('dirty') is not False:
        raise Failure('candidate_source_changed')
    env_path = ROOT / '.env'
    if not env_path.is_file() or not BASE_COMPOSE.is_file():
        raise Failure('deployment_configuration_missing')
    original_env = env_path.read_bytes()
    original_pin = PIN.read_bytes() if PIN.exists() else None
    if original_pin is None or json.loads(original_pin).get('services', {}).get('nexus', {}).get('image') != BASE:
        raise Failure('running_image_pin_changed')
    if os.statvfs(ROOT).f_bavail * os.statvfs(ROOT).f_frsize < 3 * 1024**3:
        raise Failure('insufficient_free_space')
    pin_rollback_image(receipt)
    if os.statvfs(ROOT).f_bavail * os.statvfs(ROOT).f_frsize < 3 * 1024**3:
        raise Failure('insufficient_free_space_after_recovery_export')
    private = ROOT / 'backups' / ('release195-config-' + os.environ['OPERATION_ID'])
    private.mkdir(mode=0o700)
    atomic(private / 'environment', original_env)
    atomic(private / 'docker-compose.yml', BASE_COMPOSE.read_bytes())
    if original_pin is not None:
        atomic(private / 'docker-compose.image-pin.json', original_pin)
    receipt['configuration_backup'] = str(private)
    if identity() != before or consumers() != [before['container_id']]:
        raise Failure('baseline_drift_before_stop')
    stopped, target_attempted, snapshot = False, False, None
    try:
        claim = ROOT / 'backups' / 'nexus195-authorized-window-started'
        with claim.open('x', encoding='utf-8') as marker:
            marker.write(os.environ['OPERATION_ID'] + '\n')
            marker.flush()
            os.fsync(marker.fileno())
        pin(BASE)
        receipt['stop_requested_at'] = now()
        stopped = True
        stop(); receipt['old_stopped_at'] = now()
        snapshot = backup(receipt)
        target_attempted = True
        start(TARGET)
        receipt.update(cutover_executed=True, candidate_start_completed_at=now())
        result = ready(TARGET, '0.1.195', SOURCE)
        update_env(original_env, TARGET_TAG, '0.1.195')
        receipt.update(ok=True, after=result, rollback_executed=False,
            offline_interval_upper_bound=[receipt['stop_requested_at'], result['ready_at']],
            admission_paused=False, production_schema_migrated=False, schema_version=20)
    except Exception as exc:
        receipt['failure_code'] = str(exc) if isinstance(exc, Failure) else type(exc).__name__
        if stopped:
            receipt['rollback_started_at'] = now()
            try:
                stop()
                if target_attempted:
                    if snapshot is None:
                        raise Failure('rollback_snapshot_missing')
                    backup(receipt, failed=True)
                    # Both images use schema 20. Keep the current volume and any new receipts.
                    receipt['backup']['database_restored'] = False
                atomic(env_path, original_env)
                start(BASE)
                receipt.update(ok=False, rollback_executed=True, rollback=ready(BASE, '0.1.194', BASE_SOURCE))
            except Exception as rollback_error:
                receipt.update(ok=False, rollback_executed=True, rollback_unverified=True,
                    rollback_failure_code=str(rollback_error) if isinstance(rollback_error, Failure) else type(rollback_error).__name__)
        else:
            receipt.update(ok=False)
    receipt['finished_at'] = now()
    return receipt


def main():
    receipt=None
    try:
        with (ROOT/'.deploy.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            path = ROOT / 'backups' / 'nexus195-authorized-window-started'
            if path.exists():
                raise Failure('window_previously_started_reconcile_original_run')
            receipt=perform()
    except Exception as exc:
        receipt={'ok':False,'cutover_executed':False,'reason_code':str(exc) if isinstance(exc,Failure) else type(exc).__name__}
    print(json.dumps(receipt,sort_keys=True))
    return 0 if receipt.get('ok') else 1


if __name__=='__main__':
    raise SystemExit(main())
