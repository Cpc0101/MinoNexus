"""Hold the deployment lock for fresh control-plane observation; never switch runtime."""
import datetime
import fcntl
import importlib.util
import json
from pathlib import Path
import time
import uuid

root = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('preload', root / 'prepare-sr035-account193-image.py')
preload = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preload)


def observe(folder, *, wait_seconds=150):
    with open('/home/ubuntu/mino-production/.deploy.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = preload.baseline()
        candidate = preload.inspect(['image', 'inspect'], preload.TARGET,
            '[{{json .Id}},{{json (index .Config.Labels "org.opencontainers.image.revision")}},{{json .Architecture}}]')
        rollback = preload.inspect(['image', 'inspect'], preload.ROLLBACK, '{{json .Id}}')
        if (candidate != ['sha256:a42ea080d729f086332ed073167b1ca87b278a7facc4a99538b566567db6c9cd', preload.SOURCE, 'amd64']
                or rollback != preload.BASE_ID):
            raise preload.Refusal('candidate_or_rollback_identity_changed')
        nonce = uuid.uuid4().hex
        preflight = {'operation': 'sr035-account193-readonly-handover', 'nonce': nonce,
            'observed_at': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'lock_held': True,
            'before': before, 'candidate_source': preload.SOURCE, 'candidate_image_id': candidate[0],
            'rollback_image_id': rollback, 'cutover_supported': False}
        (folder / 'preflight.json').write_text(json.dumps(preflight))
        deadline = time.monotonic() + wait_seconds
        gate = None
        while time.monotonic() < deadline:
            path = folder / 'gate.json'
            if path.is_file():
                gate = json.loads(path.read_text())
                if gate.get('nonce') != nonce or gate.get('decision') != 'blocked':
                    raise preload.Refusal('observation_receipt_invalid')
                break
            time.sleep(1)
        after = preload.baseline()
        if after != before:
            raise preload.Refusal('runtime_changed_during_observation')
        return {**preflight, 'ok': True, 'gate': gate, 'decision': 'blocked',
            'reason_code': 'handover_unconfirmed' if gate else 'fresh_control_plane_observation_missing',
            'running_container_unchanged': True, 'cutover_executed': False,
            'limits': 'No admission barrier or handover established; no stop/start or business database access'}


if __name__ == '__main__':
    try:
        result = observe(root)
    except Exception as exc:
        result = {'ok': False, 'reason_code': str(exc) if isinstance(exc, preload.Refusal) else type(exc).__name__,
                  'cutover_executed': False}
    print(json.dumps(result, sort_keys=True))
