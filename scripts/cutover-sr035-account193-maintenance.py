"""One accepted-risk maintenance replacement, with single-writer and bounded rollback."""
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import time
import sys
import uuid
import urllib.request

ROOT = Path('/home/ubuntu/mino-production')
CONTAINER = 'mino-production-nexus-1'
VOLUME = 'mino-production_mino-data'
BASE = 'sha256:cbc99305cf4db6f8a26d60db10f41853547c2f39327a5b7b5fb3d02683a4a072'
TARGET = 'sha256:a42ea080d729f086332ed073167b1ca87b278a7facc4a99538b566567db6c9cd'
SOURCE = 'be1a373f4e59f2c0c193ffb3ed8437aae77a22bc'
BASE_TAG = '0.1.192-6bf642417b291e0017a567e9b639e8f9546c7a46'
TARGET_TAG = '0.1.193-' + SOURCE
REPO = 'hkccr.ccs.tencentyun.com/mino/mino-nexus'
PIN = ROOT / 'docker-compose.image-pin.json'
BASE_COMPOSE = ROOT / 'docker-compose.yml'
HEALTH = 'https://nexus.minocc.top/health'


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


def health(version):
    try:
        with urllib.request.urlopen(HEALTH, timeout=5) as stream:
            value = json.loads(stream.read(65536))
        return value if value.get('ok') is True and value.get('nexus_version') == version else None
    except Exception:
        return None


def ready(image, version, seconds=180):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            current = identity()
            status = inspect(['inspect'], CONTAINER, '{{json .State.Health.Status}}')
            external = health(version)
            if (current['image_id'] == image and current['state'] == 'running' and status == 'healthy'
                    and external is not None and consumers() == [current['container_id']]):
                return {'identity': current, 'health': {k: external.get(k) for k in ('ok','nexus_version','nodes','nodes_alive')}, 'ready_at': now()}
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


def backup(receipt):
    folder = ROOT / 'backups'
    folder.mkdir(mode=0o700, exist_ok=True)
    target = folder / ('mino-data-maintenance-sr035-account193-' + datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '.tar.gz')
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd,'wb') as stream:
        result = subprocess.run(['docker','run','--rm','--network=none','--read-only',
            '--mount','type=volume,src='+VOLUME+',dst=/data,readonly','--entrypoint','tar',BASE,'-czf','-','-C','/data','.'],
            stdout=stream,stderr=subprocess.PIPE,timeout=60)
    if result.returncode or target.stat().st_size == 0:
        raise Failure('backup_failed')
    run(['gzip','-t',str(target)],timeout=30)
    receipt['backup']={'path':str(target),'bytes':target.stat().st_size,'database_restored':False}


def perform():
    receipt={'operation':'accepted-risk-sr035-account193-maintenance','started_at':now(),'source_commit':SOURCE,
             'risk_authorization':'Current user authorized fixed account .193 switch via msg_c8e18d721bf8, including unknown legacy inflight risk; no business replay or resource clearing',
             'target_image_id':TARGET,'rollback_image_id':BASE,'cutover_executed':False}
    before=identity(); receipt['before']=before
    if before['image_id']==TARGET:
        receipt.update(ok=True,already_switched=True,after=ready(TARGET,'0.1.193'))
        return receipt
    if before['image_id'] != BASE or before['state']!='running' or consumers()!=[before['container_id']]:
        raise Failure('baseline_or_single_writer_changed')
    if health('0.1.192') is None:
        raise Failure('baseline_unhealthy')
    for image, tag in [(BASE,BASE_TAG),(TARGET,TARGET_TAG)]:
        value=inspect(['image','inspect'],REPO+':'+tag,'[{{json .Id}},{{json .RepoDigests}}]')
        if value[0]!=image or REPO+'@'+image not in value[1]:
            raise Failure('immutable_image_not_available')
    if inspect(['image','inspect'],'mino-rollback:'+BASE_TAG,'{{json .Id}}')!=BASE:
        raise Failure('rollback_pin_changed')
    if inspect(['image','inspect'],TARGET,'{{json (index .Config.Labels "org.opencontainers.image.revision")}}')!=SOURCE:
        raise Failure('candidate_source_changed')
    env_path=ROOT/'.env'
    if not env_path.is_file() or not BASE_COMPOSE.is_file():
        raise Failure('deployment_configuration_missing')
    original_env=env_path.read_bytes()
    if os.statvfs(ROOT).f_bavail*os.statvfs(ROOT).f_frsize < 3*1024**3:
        raise Failure('insufficient_free_space')
    if before['container_id'] != 'eb3cd0dc31a76a9fd76448aac842cdb13502e4e2b0ecacf7def460244fc7446c':
        raise Failure('fixed_baseline_container_changed')
    gate_root = Path(__file__).resolve().parent
    nonce = uuid.uuid4().hex
    atomic(gate_root / 'preflight.json', json.dumps({'operation':'sr035-account193-direct-switch', 'before':before,
           'target_image_id':TARGET, 'source_commit':SOURCE, 'lock_held':True, 'at':now(), 'nonce':nonce, 'rollback_image_id':BASE}).encode())
    deadline = time.monotonic() + 180
    while not (gate_root / 'gate.json').exists():
        if time.monotonic() >= deadline:
            raise Failure('control_plane_snapshot_not_delivered')
        time.sleep(1)
    gate = json.loads((gate_root / 'gate.json').read_text())
    observed = datetime.datetime.fromisoformat(gate['observed_at']).timestamp()
    if (gate.get('operation') != 'sr035-account193-direct-switch' or gate.get('source') != 'Mino MCP read-only'
            or gate.get('container_id') != before['container_id'] or gate.get('target_image_id') != TARGET
            or gate.get('nonce') != nonce or gate.get('source_commit') != SOURCE
            or gate.get('base_image_id') != BASE or gate.get('authorization_id') != 'msg_c8e18d721bf8'
            or gate.get('accepted_unknown_inflight') is not True
            or not 0 <= time.time() - observed <= 120):
        raise Failure('control_plane_snapshot_invalid')
    receipt['inflight_under_lock'] = gate
    if identity() != before or consumers() != [before['container_id']]:
        raise Failure('baseline_drift_during_gate')
    stopped=False
    try:
        pin(BASE)
        receipt['stop_requested_at']=now()
        # From this point every exception takes the fixed-image rollback path.
        stopped=True
        stop(); receipt['old_stopped_at']=now()
        backup(receipt)
        start(TARGET); receipt['cutover_executed']=True;receipt['candidate_start_completed_at']=now()
        result=ready(TARGET,'0.1.193')
        update_env(original_env,TARGET_TAG,'0.1.193')
        receipt.update(ok=True,after=result,offline_interval_upper_bound=[receipt['stop_requested_at'],result['ready_at']],
                       admission_paused=False,rollback_executed=False)
    except Exception as exc:
        receipt['failure_code']=str(exc) if isinstance(exc,Failure) else type(exc).__name__
        if stopped:
            receipt['rollback_started_at']=now()
            try:
                stop()
                atomic(env_path,original_env)
                start(BASE)
                receipt.update(ok=False,rollback_executed=True,rollback=ready(BASE,'0.1.192'))
            except Exception as rollback_error:
                receipt.update(ok=False,rollback_executed=True,rollback_unverified=True,
                    rollback_failure_code=str(rollback_error) if isinstance(rollback_error,Failure) else type(rollback_error).__name__)
        else:
            receipt.update(ok=False)
    receipt['finished_at']=now()
    return receipt


def main():
    receipt=None
    try:
        with (ROOT/'.deploy.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            receipt=perform()
    except Exception as exc:
        receipt={'ok':False,'cutover_executed':False,'reason_code':str(exc) if isinstance(exc,Failure) else type(exc).__name__}
    print(json.dumps(receipt,sort_keys=True))
    return 0 if receipt.get('ok') else 1


if __name__=='__main__':
    raise SystemExit(main())
