"""Fixed read-only Docker projection; no raw log, credential, source text or DB access."""
from collections import Counter
from datetime import datetime, timezone
import json
import re
import subprocess
import sys

CONTAINER = 'mino-production-nexus-1'
START = '2026-12-08T08:05:00Z'
END = '2026-12-08T08:46:00Z'
NODE = 'e22615fbbb917111'
SESSIONS = {
    'CR261208080920126': 'CR261208080920126::debug::webe22615fbbb917111',
    'CR261208082244236': 'CR261208082244236::debug::webe22615fbbb917111',
    'CR261208083709061': 'CR261208083709061::SR-003::webe22615fbbb917111',
}
MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_LINE_BYTES = 16384
MAX_LOG_LINES = 20000
MAX_RECORDS = 80
MAX_LOCATIONS = 6
MAX_OUTPUT_CHARS = 1200
CODES = frozenset('resource_account_lease_held account_queue_ahead resource_account_missing account_slot_already_bound account_slot_scope_mismatch account_scope_mismatch account_requirements_invalid account_slot_invalid resource_busy resource_held_by_other_attempt write_safety_isolated resource_state_isolated resource_lease_expired callback_scope_expired callback_connection_retired callback_admission_replaced callback_overloaded callback_outcome_unknown declared_account_lease_unavailable ScriptAbort PermissionError ValueError OperationalError RuntimeError'.split())
# Only known code coordinates are projected; arbitrary strings that resemble frames are omitted.
LOCATIONS = {
    'mino_nexus/api/ws/node.py': {'invoke', '_dispatch_inbound', '_dispatch_heartbeats', 'on_text', '_handle_inbound'},
    'mino_nexus/loop/script_callback.py': {'handle', '_require', '_call', '_account', '_account_impl', '_lease'},
    'mino_nexus/resources/node_registry.py': {'callback_scope', 'require_current', 'heartbeat', 'get_node', 'resolve'},
    'mino_nexus/resources/pool_account_store.py': {'try_claim_account_lease', 'read_leased_account_credentials'},
    'mino_nexus/resources/accounts/lease.py': {'lease_scoped_script_account', 'lease_script_account', '_bind_account', '_mark_leased', '_pick_row', 'restore_leases_for_run'},
    'mino_nexus/resources/scout_record_store.py': {'for_node', 'get', 'receive', '_view'},
    'mino_nexus/loop/scout_record_tasks.py': {'receive', 'project', '_project', 'restore_admission'},
    'mino_nexus/casework/run_store.py': {'get', 'put', 'patch_case', '_fetch_payloads'},
    'mino_nexus/core/database.py': {'session_scope', 'ensure_db', '_set_sqlite_pragma'},
    'mino_nexus/core/callback_scope.py': {'callback_boundary', 'require_callback_current', 'bind_callback_scope'},
    'mino_nexus/core/bounded_workers.py': {'invoke', 'run'},
    'mino_nexus/api/rMcp.py': {'_call_tool', '_tool_call', 'call_tool', 'invoke'},
    'sqlalchemy/engine/base.py': {'_exec_single_context', '_execute_context', '_execute_clauseelement', 'execute', '_handle_dbapi_exception', '_begin_impl', '_commit_impl'},
    'sqlalchemy/engine/default.py': {'do_execute', 'do_commit', 'do_rollback', 'do_begin'},
    'sqlalchemy/orm/session.py': {'_execute_internal', 'execute', 'commit', '_connection_for_bind', '_prepare_impl', 'connection', 'get', '_get_impl'},
    'threading.py': {'_bootstrap', '_bootstrap_inner', 'run', 'wait', 'acquire', '__enter__'},
    'concurrent/futures/thread.py': {'_worker', 'run'},
    'contextlib.py': {'__enter__', '__exit__'},
}
ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
STAMP = re.compile(r'^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z)\s+(.*)$')
INSPECT = ('{"id":{{json .Id}},"image":{{json .Config.Image}},"status":{{json .State.Status}},'
           '"health":{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}},'
           '"started_at":{{json .State.StartedAt}},"restarts":{{.RestartCount}}}')
STATS = '{"name":{{json .Name}},"cpu":{{json .CPUPerc}},"memory":{{json .MemUsage}},"tasks":{{json .PIDs}}}'


def utc(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def project(raw):
    match = STAMP.fullmatch(ANSI.sub('', raw.rstrip('\r\n')))
    if not match:
        return None, None, 0
    stamp, body = match.groups()
    try:
        if not utc(START) <= utc(stamp) < utc(END):
            return None, None, 0
    except ValueError:
        return None, None, 0
    classification = ('database_locked' if 'database is locked' in body.lower() else
                      'timeout' if re.search(r'callback.*timeout|callback_worker_timeout|worker_deadline|等应答超时', body, re.I) else None)
    if re.search(r'(?:^|\s)ScriptCallback:\s', body):
        pairs = re.findall(r'\b(callback|node|run|session|rejected)=([^\s]+)', body)
        fields = dict(pairs)
        if len(pairs) != 5 or len(fields) != 5:
            return None, classification, 0
        if (fields['node'] != NODE or SESSIONS.get(fields['run']) != fields['session']
                or fields['callback'] not in {'case.account', 'account'}):
            return None, None, 0
        code = fields['rejected'] if fields['rejected'] in CODES else 'unrecognized_code_omitted'
        return {'type': 'callback_rejection', 'time': stamp, 'node': NODE,
                'run': fields['run'], 'session': fields['session'], 'rejected': code}, classification, 0
    category = 'callback_worker_stack' if 'callback_worker_stack ' in body else 'worker_deadline' if 'worker_deadline ' in body else None
    if not category:
        return None, classification, 0
    thread = re.search(r'\bthread=(asyncio_[0-9]{1,4})\b', body) if category == 'callback_worker_stack' else None
    pool = re.search(r'\bpool=(mcp-auth|mcp-control|mcp-tools)\b', body) if category == 'worker_deadline' else None
    if not thread and not pool:
        return None, classification, 1
    stack = body.partition(' stack=')[2]
    locations, omitted = [], 0
    for piece in stack.split(' > '):
        frame = re.fullmatch(r'([^\s:]{1,400}):(\d{1,6}):([A-Za-z_][A-Za-z_0-9]{0,79})', piece)
        if not frame:
            omitted += bool(piece)
            continue
        path, line, function = frame.groups()
        known = next((name for name, functions in LOCATIONS.items()
                      if (path == name or path.endswith('/' + name)) and function in functions), None)
        if known is None or not 1 <= int(line) <= 100000:
            omitted += 1
        else:
            if len(locations) >= MAX_LOCATIONS:
                locations.pop(0)
                omitted += 1
            locations.append(f'{known}:{int(line)}:{function}')
    if not locations:
        return None, classification, omitted
    row = {'type': category, 'time': stamp, 'locations': locations}
    row['thread' if thread else 'pool'] = (thread or pool).group(1)
    return row, classification, omitted


def filter_stream(stream, emit):
    counters = Counter()
    emitted = total_bytes = lines = omitted = 0
    truncated = False
    while True:
        raw = stream.readline(MAX_LINE_BYTES + 1)
        if not raw:
            break
        lines += 1
        total_bytes += len(raw)
        if total_bytes > MAX_INPUT_BYTES or lines > MAX_LOG_LINES:
            truncated = True
            break
        if len(raw) > MAX_LINE_BYTES:
            truncated = True
            while raw and not raw.endswith(b'\n'):
                raw = stream.readline(MAX_LINE_BYTES + 1)
                total_bytes += len(raw)
                if total_bytes > MAX_INPUT_BYTES:
                    break
            if total_bytes > MAX_INPUT_BYTES:
                break
            continue
        row, category, missing = project(raw.decode('utf-8', errors='replace'))
        omitted += missing
        if category:
            counters[category] += 1
        if row:
            if emitted >= MAX_RECORDS:
                truncated = True
            else:
                encoded = json.dumps(row, ensure_ascii=True, separators=(',', ':'))
                if len(encoded) > MAX_OUTPUT_CHARS:
                    truncated = True
                else:
                    emit(row)
                    emitted += 1
    truncated |= lines >= MAX_LOG_LINES
    return {'type': 'projection_summary', 'window_start': START, 'window_end_exclusive': END,
            'scanned_lines': lines, 'scanned_bytes': total_bytes, 'emitted_records': emitted,
            'classification_counts': dict(counters), 'classification_scope': 'container_window_not_run_attributed',
            'unrecognized_or_capped_locations': omitted, 'truncated_or_tail_may_be_incomplete': truncated,
            'input_tail_limit': MAX_LOG_LINES, 'output_record_limit': MAX_RECORDS,
            'status': 'truncated' if truncated else 'observed' if emitted else 'no_match',
            'no_match_is_not_recovery': True, 'root_cause': 'not_determined'}


def emit(row):
    print(json.dumps(row, ensure_ascii=True, separators=(',', ':')), flush=True)


def metadata(runner):
    commands = [(['docker', 'inspect', '--format', INSPECT, CONTAINER], 'container'),
                (['docker', 'stats', '--no-stream', '--format', STATS, CONTAINER], 'stats')]
    for command, kind in commands:
        result = runner(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20, check=True)
        if len(result.stdout) > 4096:
            raise ValueError('metadata_limit')
        value = json.loads(result.stdout)
        if kind == 'container':
            if (set(value) != {'id', 'image', 'status', 'health', 'started_at', 'restarts'}
                    or not re.fullmatch(r'[a-f0-9]{64}', value['id'])
                    or not re.fullmatch(r'[A-Za-z0-9._/:@-]{1,256}', value['image'])
                    or value['status'] != 'running' or value['health'] not in {None, 'healthy', 'unhealthy', 'starting'}
                    or type(value['restarts']) is not int or value['restarts'] < 0):
                raise ValueError('invalid_metadata')
            utc(value['started_at'])
        else:
            if (set(value) != {'name', 'cpu', 'memory', 'tasks'} or value['name'] != CONTAINER
                    or not re.fullmatch(r'\d+(?:\.\d+)?%', value['cpu'])
                    or not re.fullmatch(r'[0-9.]+[kKMGTPE]?i?B / [0-9.]+[kKMGTPE]?i?B', value['memory'])
                    or not re.fullmatch(r'\d{1,8}', value['tasks'])):
                raise ValueError('invalid_stats')
        emit({'type': kind, **value})


def main():
    if len(sys.argv) != 1:
        emit({'type': 'error', 'reason': 'arguments_not_allowed'})
        return 2
    try:
        emit({'type': 'report_start', 'sampled_at': datetime.now(timezone.utc).isoformat(),
              'window_start': START, 'window_end_exclusive': END})
        metadata(subprocess.run)
        command = ['timeout', '60s', 'docker', 'logs', '--timestamps', '--since', START, '--until', END,
                   '--tail', str(MAX_LOG_LINES), CONTAINER]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            summary = filter_stream(process.stdout, emit)
        finally:
            process.stdout.close()
        code = process.wait(timeout=5)
        emit(summary)
        if code:
            emit({'type': 'error', 'reason': 'log_source_failed', 'source_exit': code})
            return 2
        return 4 if summary['truncated_or_tail_may_be_incomplete'] else 0 if summary['emitted_records'] else 3
    except Exception:
        emit({'type': 'error', 'reason': 'bounded_report_failed'})
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
