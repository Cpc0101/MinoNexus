"""Report orchestration through authenticated Scout RPC; only indexes are durable here."""
from __future__ import annotations
import asyncio
import base64
import hashlib
import json
import re
import threading
import time

from mino_nexus.casework import run_store
from mino_nexus.resources import scout_record_store
from mino_nexus.loop import scout_record_proxy as proxy
from mino_nexus.platform.identity import require_user_id, execution_user
from mino_nexus.resources import allure_report_work as jobs
from mino_nexus.core.wait_signals import WaitSignals

_WAKE = threading.Event()
_REPORT_BUDGET = 380.0
_HTTP_WAIT_BUDGET = 225.0
_REPORT_WAIT_SIGNALS = WaitSignals()


def _task(task_id):
    doc = run_store.get(task_id)
    if doc is None:
        raise KeyError(task_id)
    return doc


def _binding(record):
    from mino_nexus.core import protocol as P

    return {**{key: record[key] for key in ("task_id", "session_id", "attempt_id", "node_id", "owner_user_id")},
            "scoped_store": bool(record["context"].get("scoped_store")),
            "store_id": record["context"].get(P.SCRIPT_STORE_KEY)}


class ReportWorkerDraining(Exception):
    pass


def generate(task_id, *, work=None, stopped=None):
    doc = _task(task_id)
    if run_store.task_is_live(doc):
        raise ValueError('report_task_not_finished')
    generation = work["generation"] if work is not None else run_store.begin_report_generation(task_id)
    deadline = time.monotonic() + _REPORT_BUDGET

    def rpc(record, capability, params=None, *, timeout):
        if stopped is not None and stopped():
            raise ReportWorkerDraining
        if work is not None:
            jobs.require_current(work)
            remaining = deadline - time.monotonic()
            if remaining < 1.0:
                raise proxy.RecordReadError("evidence_temporarily_unavailable")
            timeout = min(timeout, remaining)
        return proxy._request(record, capability, params, timeout=timeout)

    def publish(index):
        if stopped is not None and stopped():
            raise ReportWorkerDraining
        payload = run_store.patch_report_index(task_id, index, generation=generation, work=work)
        current = payload.get("allure_report") or {}
        if not current.get("sealed"):
            raise ValueError("report_generation_superseded")
        return current

    records = scout_record_store.for_task(task_id)
    if not records:
        raise ValueError('report_scout_record_required')
    by_session = {row['session_id']: row for row in records}
    plan = (work.get("plan") or {}) if work is not None else {}
    if plan:
        available = []
        for binding, source in plan["sources"]:
            record = by_session.get(binding["session_id"])
            if record is None or _binding(record) != binding:
                raise proxy.RecordReadError("record_store_changed")
            available.append((record, source))
        report_id, expected, unavailable = plan["report_id"], plan["expected"], plan["unavailable"]
    else:
        expected = [{key: row.get(key, '') for key in ('case_id', 'execution_unit_id', 'attempt_id', 'status', 'matrix_variant_id')}
                    for row in doc.get('cases', [])]
        if not 1 <= len(expected) <= 10000:
            raise ValueError("report_expected_invalid")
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
                source = rpc(record, 'report.source', timeout=30)
            except proxy.RecordReadError as exc:
                if exc.reason_code in {'report_source_integrity_failed', 'record_store_changed'}:
                    raise
                unavailable_reasons.append(exc.reason_code)
                unavailable.append(record['attempt_id'])
                continue
            if (source.get('task_id') != task_id or source.get('attempt_id') != record['attempt_id']
                    or source.get('session_id') != record['session_id']
                    or source.get('location') != 'scout_library' or source.get('sealed') is not True
                    or not isinstance(source.get('report_id'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,160}', source['report_id'])
                    or not isinstance(source.get('sha256'), str) or not re.fullmatch(r'[a-f0-9]{64}', source['sha256'])
                    or type(source.get('size_bytes')) is not int or not 0 < source['size_bytes'] <= 64 * 1024 * 1024):
                raise ValueError('report_source_contract_invalid')
            available.append((record, {key: source[key] for key in ('report_id', 'sha256', 'size_bytes')}))
        if not available:
            if unavailable_reasons and all(reason == 'report_source_execution_identity_missing' for reason in unavailable_reasons):
                raise ValueError('report_source_execution_identity_missing')
            raise proxy.RecordReadError('evidence_temporarily_unavailable')
        if len({source['report_id'] for _, source in available}) != len(available):
            raise ValueError("report_sources_invalid")
        digest = hashlib.sha256(json.dumps(['allure_library.v2', task_id, expected,
            [(source['report_id'], source['sha256']) for _, source in available]], sort_keys=True).encode()).hexdigest()
        report_id = 'report_' + digest
        if work is not None:
            jobs.save_plan(work, {"report_id": report_id, "expected": expected, "unavailable": unavailable,
                                 "sources": [[_binding(record), source] for record, source in available], "verified": []})
    sources = [source['report_id'] for _, source in available]
    previous = _task(task_id).get('allure_report') or {}
    if previous.get('report_id') == report_id and previous.get('sealed'):
        return publish(previous) if work is not None else previous
    coordinator = available[0][0]
    binding = _binding(coordinator)
    resumable = bool(work is not None and binding["scoped_store"] and binding["store_id"])
    for record, source in available:
        source_id = source['report_id']
        if resumable and source_id in work['plan'].get('verified', []):
            continue
        offset, sha = 0, hashlib.sha256()
        while offset < source['size_bytes']:
            chunk = rpc(record, 'report.file', {'report_id': source_id, 'filename': 'source.zip',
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
            staged = rpc(coordinator, 'report.stage', {'report_id': report_id, 'source_id': source_id,
                'offset': offset, 'data_base64': chunk['data_base64'], 'sha256': source['sha256'],
                'size_bytes': source['size_bytes']}, timeout=30)
            if (staged.get('report_id') != report_id or staged.get('source_id') != source_id
                    or type(staged.get('complete')) is not bool
                    or offset + len(data) == source['size_bytes'] and not staged['complete']):
                raise ValueError('report_stage_contract_invalid')
            offset += len(data)
        if offset != source['size_bytes'] or sha.hexdigest() != source['sha256']:
            raise ValueError('report_source_integrity_failed')
        if resumable:
            jobs.verified_source(work, source_id)
    manifest = rpc(coordinator, 'report.build', {'report_id': report_id, 'expected': expected,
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
    return publish(index)

def _read_binding(task_id, filename, report_id):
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
    prefix = 'html' if filename == 'index.html' else 'archive'
    size, expected_sha = index[prefix + '_size_bytes'], index[prefix + '_sha256']
    if type(size) is not int or not 0 < size <= 256 * 1024 * 1024:
        raise ValueError('report_size_invalid')
    if not isinstance(expected_sha, str) or not re.fullmatch(r'[a-f0-9]{64}', expected_sha):
        raise ValueError('report_integrity_failed')
    return index, record, size, expected_sha


class _ReportFile:
    def __init__(self, report_id, filename, size, expected_sha):
        self.report_id = report_id
        self.filename = filename
        self.size = size
        self.expected_sha = expected_sha
        self.offset = 0
        self.sha = hashlib.sha256()

    def params(self):
        return {'report_id': self.report_id, 'filename': self.filename, 'offset': self.offset, 'length': 262144}

    def consume(self, chunk):
        encoded = chunk.get('data_base64')
        if not isinstance(encoded, str) or len(encoded) > (262144 + 2) // 3 * 4:
            raise ValueError('report_chunk_invalid')
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as exc:
            raise ValueError('report_chunk_invalid') from exc
        end = self.offset + len(data)
        if (not data or len(data) > 262144 or chunk.get('report_id') != self.report_id
                or chunk.get('filename') != self.filename or chunk.get('offset') != self.offset
                or chunk.get('total_size') != self.size or chunk.get('bytes_read') != len(data)
                or end > self.size or chunk.get('eof') is not (end == self.size)):
            raise ValueError('report_chunk_invalid')
        self.sha.update(data)
        if end == self.size and self.sha.hexdigest() != self.expected_sha:
            raise ValueError('report_integrity_failed')
        self.offset = end
        return data


def read(task_id, filename, report_id=None):
    index, record, size, expected_sha = _read_binding(task_id, filename, report_id)
    file = _ReportFile(index['report_id'], filename, size, expected_sha)

    def chunks():
        while file.offset < size:
            yield file.consume(proxy._request(record, 'report.file', file.params(), timeout=30))

    return index, chunks()


async def read_async(task_id, filename, report_id=None):
    owner = require_user_id()
    index, record, size, expected_sha = await asyncio.to_thread(_read_binding, task_id, filename, report_id)
    file = _ReportFile(index['report_id'], filename, size, expected_sha)

    async def chunks():
        while file.offset < size:
            with execution_user(owner):
                chunk = await proxy._request_async(record, 'report.file', file.params(), timeout=30)
            yield file.consume(chunk)

    return index, chunks()


def enqueue(task_id, owner=None):
    with execution_user(require_user_id(owner)):
        index = jobs.enqueue(task_id)
    _WAKE.set()
    return index


def wake():
    _WAKE.set()


def recover_for_node(node_id, owner):
    require_user_id(owner)
    # Actual source scope is re-checked from SQLite by the claimant and by each RPC.
    wake()


def _publish_signal(task_id, owner):
    _REPORT_WAIT_SIGNALS.publish(("allure", owner, task_id))


class ReportWorker:
    def __init__(self):
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="allure-dispatch", daemon=True)

    def start(self):
        self.thread.start()
        return self

    def close(self):
        self.stop.set()
        _WAKE.set()
        self.thread.join(1)
        return not self.thread.is_alive()

    def _loop(self):
        from mino_nexus.core.log import SLog

        next_backfill = 0.0
        while not self.stop.is_set():
            _WAKE.clear()
            try:
                if time.monotonic() >= next_backfill:
                    jobs.backfill()
                    next_backfill = time.monotonic() + 2.0
                work = jobs.claim()
                if work is not None:
                    owner, task_id = work["owner_user_id"], work["task_id"]
                    with execution_user(owner):
                        try:
                            generate(task_id, work=work, stopped=self.stop.is_set)
                        except jobs.ReportClaimRetired:
                            pass
                        except ReportWorkerDraining:
                            jobs.fail(work, "report_worker_draining")
                        except proxy.RecordReadError as exc:
                            jobs.fail(work, exc.reason_code, permanent=exc.status_code in (403, 409, 410))
                        except (KeyError, ValueError) as exc:
                            reason = str(exc)
                            jobs.fail(work, reason if re.fullmatch(r"[a-z_]{1,100}", reason) else "report_generation_failed",
                                      permanent=True)
                        except Exception:
                            jobs.fail(work, "report_generation_failed")
                        finally:
                            _publish_signal(task_id, owner)
                    continue
            except Exception as exc:
                SLog.w("AllureWork", f"report cycle deferred: {type(exc).__name__}")
            if not self.stop.is_set():
                _WAKE.wait(2)


async def build_report(task_id, owner):
    end = asyncio.get_running_loop().time() + _HTTP_WAIT_BUDGET
    with _REPORT_WAIT_SIGNALS.subscribe(owner, ("allure", owner, task_id)) as notification:
        with execution_user(owner):
            index = await asyncio.to_thread(jobs.enqueue, task_id, refresh=True)
        _WAKE.set()
        if index is not None:
            return index
        while True:
            notification.clear()
            index, (state, reason) = await asyncio.to_thread(jobs.status, task_id, owner)
            if index.get("sealed") and state in {"done", "partial"}:
                return index
            if state in {"failed", "retry"} and reason:
                if reason in proxy._ERRORS:
                    raise proxy.RecordReadError(reason)
                raise ValueError(reason)
            remaining = end - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError("report_generation_pending")
            try:
                async with asyncio.timeout(min(remaining, 1.5)):
                    await notification.wait()
            except TimeoutError:
                pass
