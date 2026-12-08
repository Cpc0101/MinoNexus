"""Fixed deployment identity receipt; no API, database, logs, exec or Docker writes."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from datetime import datetime, timezone

ROOT = Path('/home/ubuntu/mino-production')
CONTAINER = 'mino-production-nexus-1'
BASE_SHA = '9a975a6e50865db964f7d7d85f8faf04912f7ca5'
IMAGE = 'hkccr.ccs.tencentyun.com/mino/mino-nexus:0.1.187-' + BASE_SHA
DIGEST = 'hkccr.ccs.tencentyun.com/mino/mino-nexus@sha256:182f402c3f40c79a88df54f11b3b761983361c327dc2d057c673f703bddf07fb'


class Refusal(Exception):
    pass


def inspect(kind, target, field):
    command = ['docker', *kind, '--format', field, target]
    result = subprocess.run(command, capture_output=True, text=True, timeout=15, check=False)
    if result.returncode:
        raise Refusal('required_inspect_unavailable')
    try:
        return json.loads(result.stdout)
    except (ValueError, TypeError):
        raise Refusal('invalid_inspect_receipt') from None


def config_hash(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1048576:
            raise Refusal('configuration_not_regular_or_oversized')
        return hashlib.sha256(stream.read(1048577)).hexdigest()


def main():
    receipt = {'ok': False, 'collection_started_at_utc': datetime.now(timezone.utc).isoformat(),
               'ci_source_sha': globals().get('CI_SOURCE_SHA'),
               'ci_script_sha256': globals().get('CI_SCRIPT_SHA256'),
               'expected_runtime_source_ref': BASE_SHA,
               'runtime_source_ref_provenance': 'approved immutable image tag and digest; not a process-source probe'}
    try:
        if (not re.fullmatch(r'[0-9a-f]{40}', str(receipt['ci_source_sha']))
                or not re.fullmatch(r'[0-9a-f]{64}', str(receipt['ci_script_sha256']))):
            raise Refusal('ci_provenance_missing')
        fields = ['.Id', '.Config.Image', '.Image', '.State.Status', '.State.Health.Status', '.RestartCount']
        names = ('project', 'service', 'project.working_dir', 'project.config_files')
        fields += ['(index .Config.Labels "com.docker.compose.' + name + '")' for name in names]
        template = '[' + ','.join('{{json ' + field + '}}' for field in fields) + ']'
        sample = inspect(['inspect'], CONTAINER, template)
        if not isinstance(sample, list) or len(sample) != 10:
            raise Refusal('invalid_container_sample')
        container_id, image, image_id, status, health, restarts = sample[:6]
        if not isinstance(container_id, str) or not re.fullmatch(r'[0-9a-f]{64}', container_id):
            raise Refusal('container_id_invalid')
        labels = dict(zip(names, sample[6:]))
        expected = {'project':'mino-production', 'service':'nexus',
                    'project.working_dir':str(ROOT), 'project.config_files':str(ROOT / 'docker-compose.yml')}
        if labels != expected:
            raise Refusal('compose_identity_mismatch')
        receipt['compose'] = labels
        if image != IMAGE:
            raise Refusal('runtime_image_reference_changed')
        if not isinstance(image_id, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id):
            raise Refusal('runtime_image_id_invalid')
        digests = inspect(['image','inspect'], image_id, '{{json .RepoDigests}}')
        if not isinstance(digests, list) or DIGEST not in digests:
            raise Refusal('runtime_digest_mismatch')
        if status != 'running' or health != 'healthy' or type(restarts) is not int or restarts < 0:
            raise Refusal('runtime_not_healthy')
        old_id, old_digests = inspect(['image','inspect'], IMAGE, '[{{json .Id}},{{json .RepoDigests}}]')
        if old_id != image_id or not isinstance(old_digests, list) or DIGEST not in old_digests:
            raise Refusal('fixed_rollback_image_unverified')
        config = {str(ROOT / 'docker-compose.yml'): config_hash(ROOT / 'docker-compose.yml')}
        end_sample = inspect(['inspect'], CONTAINER, '[{{json .Id}},{{json .Config.Image}},{{json .Image}}]')
        if end_sample != [container_id, image, image_id]:
            raise Refusal('container_changed_during_collection')
        receipt.update(container_id=container_id, runtime_image=image, runtime_image_id=image_id, runtime_digest=DIGEST,
                       runtime_source_ref=image.rsplit('-', 1)[1],
                       status=status, health=health, restart_count=restarts,
                       fixed_rollback_image=IMAGE, fixed_rollback_image_available=True,
                       config_sha256=config, ok=True)
    except Refusal as exc:
        receipt['reason_code'] = str(exc)
    except Exception:
        receipt['reason_code'] = 'required_fact_unavailable'
    receipt['collection_finished_at_utc'] = datetime.now(timezone.utc).isoformat()
    print(json.dumps(receipt, sort_keys=True))
    return 0 if receipt['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
