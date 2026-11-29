"""Report orchestration through authenticated Scout RPC; only indexes are durable here."""
from __future__ import annotations
import base64
import hashlib
import json
import re
import threading
import uuid

from mino_nexus.casework import run_store
from mino_nexus.resources import scout_record_store
from mino_nexus.loop import scout_record_proxy as proxy
from mino_nexus.platform.identity import require_user_id, execution_user, user_thread

_LOCK = threading.RLock()
_ACTIVE = set()


def _task(task_id):
    doc = run_store.get(task_id)
    if doc is None:
        raise KeyError(task_id)
    return doc


def generate(task_id):
    doc = _task(task_id)
    if run_store.task_is_live(doc):
        raise ValueError('report_task_not_finished')
    generation = run_store.begin_report_generation(task_id)
    records = scout_record_store.for_task(task_id)
    if not records:
        raise ValueError('report_scout_record_required')
    expected = [{key: row.get(key, '') for key in ('case_id', 'execution_unit_id', 'attempt_id', 'status', 'matrix_variant_id')}
                for row in doc.get('cases', [])]
    by_session = {row['session_id']: row for row in records}
    # The run plan, not a directory listing, determines complete report coverage.
    roster = [by_session.get(str(row.get('session_id') or row.get('report_run_id') or '')) for row in doc.get('cases', [])]
    for row, record in zip(expected, roster):
        if record and not row['attempt_id']:
            row['attempt_id'] = record['attempt_id']
    unavailable, unavailable_reasons, available, seen = [], [], [], set()
    for record in roster:
        if record is None or record['attempt_id'] in seen:
            continue
        seen.add(record['attempt_id'])
        try:
            source = proxy._request(record, 'report.source', timeout=30)
        except proxy.RecordReadError as exc:
            if exc.reason_code == 'report_source_integrity_failed':
                raise ValueError(exc.reason_code) from exc
            unavailable_reasons.append(exc.reason_code)
            unavailable.append(record['attempt_id'])
            continue
        if (source.get('task_id') != task_id or source.get('attempt_id') != record['attempt_id']
                or source.get('session_id') != record['session_id']
                or source.get('location') != 'scout_library' or source.get('sealed') is not True
                or not isinstance(source.get('report_id'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,160}', source['report_id'])
                or not isinstance(source.get('sha256'), str) or not re.fullmatch(r'[a-f0-9]{64}', source['sha256'])
                or type(source.get('size_bytes')) is not int
                or not 0 < source['size_bytes'] <= 64 * 1024 * 1024):
            raise ValueError('report_source_contract_invalid')
        available.append((record, source))
    if not available:
        if unavailable_reasons and all(reason == 'report_source_execution_identity_missing' for reason in unavailable_reasons):
            raise ValueError('report_source_execution_identity_missing')
        raise ValueError('report_sources_unavailable')
    sources = [source['report_id'] for _, source in available]
    digest = hashlib.sha256(json.dumps(['allure_library.v2', task_id, expected, [(source['report_id'], source['sha256']) for _, source in available]], sort_keys=True).encode()).hexdigest()
    report_id = 'report_' + digest
    previous = (_task(task_id).get('allure_report') or {})
    if previous.get('report_id') == report_id and previous.get('sealed'):
        return previous
    coordinator = available[0][0]
    for record, source in available:
        source_id = source['report_id']
        offset, sha = 0, hashlib.sha256()
        while offset < source['size_bytes']:
            chunk = proxy._request(record, 'report.file', {'report_id': source_id, 'filename': 'source.zip',
                                                         'offset': offset, 'length': 262144}, timeout=30)
            try:
                data = base64.b64decode(chunk['data_base64'], validate=True)
            except (KeyError, ValueError, TypeError):
                raise ValueError('report_source_contract_invalid') from None
            if (not data or len(data) > 262144 or chunk.get('report_id') != source_id or chunk.get('filename') != 'source.zip'
                    or chunk.get('offset') != offset or chunk.get('total_size') != source['size_bytes']
                    or chunk.get('bytes_read') != len(data) or offset + len(data) > source['size_bytes']
                    or chunk.get('eof') is not (offset + len(data) == source['size_bytes'])):
                raise ValueError('report_source_contract_invalid')
            sha.update(data)
            staged = proxy._request(coordinator, 'report.stage', {'report_id': report_id, 'source_id': source_id,
                'offset': offset, 'data_base64': chunk['data_base64'], 'sha256': source['sha256'],
                'size_bytes': source['size_bytes']}, timeout=30)
            if (staged.get('report_id') != report_id or staged.get('source_id') != source_id
                    or type(staged.get('complete')) is not bool
                    or offset + len(data) == source['size_bytes'] and not staged['complete']):
                raise ValueError('report_stage_contract_invalid')
            offset += len(data)
        if offset != source['size_bytes'] or sha.hexdigest() != source['sha256']:
            raise ValueError('report_source_integrity_failed')
    manifest = proxy._request(coordinator, 'report.build', {'report_id': report_id, 'expected': expected,
                                                          'sources': sources}, timeout=200)
    if manifest.get('report_id') != report_id or manifest.get('task_id') != task_id or manifest.get('location') != 'scout_library' or manifest.get('sealed') is not True:
        raise ValueError('report_manifest_invalid')
    missing = manifest.get('missing_units')
    if (manifest.get('kind') != 'allure_report' or manifest.get('allure_version') != '3.33.0'
            or type(manifest.get('expected_count')) is not int or manifest['expected_count'] != len(expected)
            or type(manifest.get('source_count')) is not int or manifest['source_count'] != len(sources)
            or not isinstance(missing, list) or any(not isinstance(unit, str) for unit in missing)
            or len(set(missing)) != len(missing) or set(missing) - {row['execution_unit_id'] for row in expected}
            or any(type(manifest.get(prefix + '_size_bytes')) is not int
                   or not 0 < manifest[prefix + '_size_bytes'] <= 256 * 1024 * 1024
                   or not isinstance(manifest.get(prefix + '_sha256'), str)
                   or not re.fullmatch(r'[a-f0-9]{64}', manifest[prefix + '_sha256']) for prefix in ('html', 'archive'))):
        raise ValueError('report_manifest_invalid')
    index = {key: manifest[key] for key in ('report_id', 'task_id', 'location', 'kind', 'allure_version', 'sealed',
                                           'expected_count', 'missing_units', 'source_count', 'html_sha256',
                                           'html_size_bytes', 'archive_sha256', 'archive_size_bytes')}
    index.update(node_id=coordinator['node_id'], anchor_session_id=coordinator['session_id'],
                 unavailable_attempts=unavailable, status='ready')
    with run_store._LOCK:
        published = run_store.patch_report_index(task_id, index, generation=generation)
    current = published.get('allure_report') or {}
    if not current.get('sealed'):
        raise ValueError('report_generation_superseded')
    return current


def read(task_id, filename, report_id=None):
    doc = _task(task_id)
    index = doc.get('allure_report') or {}
    if report_id and report_id != index.get('report_id'):
        raise ValueError('report_generation_changed')
    if not index.get('sealed'):
        raise ValueError('report_not_ready')
    record = scout_record_store.get(index['anchor_session_id'], require_user_id())
    if record is None or record['task_id'] != task_id or record['node_id'] != index['node_id']:
        raise ValueError('report_owner_mismatch')
    if filename not in {'index.html', 'report.zip'}:
        raise ValueError('report_file_invalid')
    size = index['html_size_bytes' if filename == 'index.html' else 'archive_size_bytes']
    expected_sha = index['html_sha256' if filename == 'index.html' else 'archive_sha256']
    def chunks():
        offset, sha = 0, hashlib.sha256()
        while offset < size:
            chunk = proxy._request(record, 'report.file', {'report_id': index['report_id'], 'filename': filename,
                'offset': offset, 'length': 262144}, timeout=30)
            data = base64.b64decode(chunk.get('data_base64', ''), validate=True)
            if (not data or len(data) > 262144 or chunk.get('report_id') != index['report_id'] or chunk.get('filename') != filename
                    or chunk.get('offset') != offset or chunk.get('total_size') != size or chunk.get('bytes_read') != len(data)
                    or offset + len(data) > size or chunk.get('eof') is not (offset + len(data) == size)):
                raise ValueError('report_chunk_invalid')
            sha.update(data)
            offset += len(data)
            yield data
        if offset != size or sha.hexdigest() != expected_sha:
            raise ValueError('report_integrity_failed')
    return index, chunks()


def enqueue(task_id, owner=None):
    owner = require_user_id(owner)
    with _LOCK:
        if task_id in _ACTIVE:
            return
        _ACTIVE.add(task_id)
    def run():
        try:
            with execution_user(owner):
                generate(task_id)
        except Exception as exc:
            # Reporting errors do not rewrite a sealed business verdict.
            with execution_user(owner), run_store._LOCK:
                doc = run_store.get(task_id)
                if doc and not (doc.get('allure_report') or {}).get('sealed'):
                    run_store.patch_report_index(task_id, {'status': 'unavailable',
                        'reason_code': str(getattr(exc, 'reason_code', '') or exc)[:160], 'location': 'scout_library'})
        finally:
            with _LOCK:
                _ACTIVE.discard(task_id)
    user_thread(target=run, name='allure-' + task_id[:24], daemon=True).start()


def recover_for_node(node_id, owner):
    """Reconnect reconstructs incomplete reports from original local record sources."""
    owner = require_user_id(owner)
    def recover():
        with execution_user(owner):
            cursor = ''
            while tasks := scout_record_store.sealed_task_ids_for_node(node_id, after=cursor):
                cursor = tasks[-1]
                for task_id in tasks:
                    doc = run_store.get(task_id)
                    if not doc or run_store.task_is_live(doc) or doc.get('execution_kind') == 'debug':
                        continue
                    index = doc.get('allure_report') or {}
                    if index.get('sealed') and not index.get('missing_units') and not index.get('unavailable_attempts'):
                        continue
                    with _LOCK:
                        if task_id in _ACTIVE:
                            continue
                        _ACTIVE.add(task_id)
                    try:
                        generate(task_id)
                    except (ValueError, KeyError, proxy.RecordReadError):
                        # A subsequent source reconnect or explicit read can retry.
                        pass
                    finally:
                        with _LOCK:
                            _ACTIVE.discard(task_id)
    # user_thread freezes the execution user from the current context. This
    # entry point comes from the node WebSocket, which has no HTTP user context.
    with execution_user(owner):
        user_thread(target=recover, name='allure-recovery-' + node_id[:24], daemon=True).start()
