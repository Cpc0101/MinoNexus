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
STAMP = re.compile(r'^([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z) (.*)$')
INSPECT = ('{"id":{{json .Id}},"image":{{json .Config.Image}},"status":{{json .State.Status}},'
           '"health":{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}},'
           '"started_at":{{json .State.StartedAt}},"restarts":{{.RestartCount}}}')
STATS = '{"name":{{json .Name}},"cpu":{{json .CPUPerc}},"memory":{{json .MemUsage}},"tasks":{{json .PIDs}}}'


def utc(value):
    """Strict RFC3339 UTC as integer nanoseconds, including on Python 3.10."""
    match = re.fullmatch(r'([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]{1,9}))?Z', value)
    if not match:
        raise ValueError('invalid_utc')
    year, month, day, hour, minute, second = map(int, match.groups()[:6])
    date = datetime(year, month, day, hour, minute, second)
    fraction = int((match.group(7) or '').ljust(9, '0'))
    return (date.toordinal() * 86400 + hour * 3600 + minute * 60 + second) * 1000000000 + fraction


def source_line(raw):
    match = STAMP.fullmatch(ANSI.sub('', raw.rstrip('\r\n')))
    if not match:
        raise ValueError('timestamp_unparseable')
    stamp, body = match.groups()
    return stamp, body, utc(stamp)


def project(raw):
    try:
        stamp, body, instant = source_line(raw)
    except ValueError:
        return None, None, 0
    if not utc(START) <= instant < utc(END):
        return None, None, 0
    classification = ('database_locked' if 'database is locked' in body.lower() else
                      'timeout' if re.search(r'callback.*timeout|callback_worker_timeout|worker_deadline|等应答超时', body, re.I) else None)
    outer = re.fullmatch(r'([0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3})  [0-9]+  [0-9]+ [DIWE] ([A-Za-z_][A-Za-z_0-9]*): (.*)', body)
    if outer:
        # Validate the actual deployed SLog date/time shape, not text quoted inside its message.
        try:
            datetime.strptime('2026-' + outer.group(1), '%Y-%m-%d %H:%M:%S.%f')
        except ValueError:
            return None, classification, 0
        if outer.group(2) != 'ScriptCallback':
            return None, classification, 0
        fields = re.fullmatch(r'callback=(case\.account|account) node=([A-Za-z0-9._-]{1,80}) run=([A-Za-z0-9._-]{1,80}) session=([A-Za-z0-9:._-]{1,160}) rejected=([A-Za-z_][A-Za-z_0-9]{0,119})', outer.group(3))
        if fields is None:
            return None, classification, 0
        callback, node, run, session, rejected = fields.groups()
        if node != NODE or SESSIONS.get(run) != session:
            return None, classification, 0
        code = rejected if rejected in CODES else 'unrecognized_code_omitted'
        return {'type': 'callback_rejection', 'time': stamp, 'node': NODE,
                'run': run, 'session': session, 'rejected': code}, classification, 0
    # bounded_workers uses logging.getLogger(__name__). Last-resort output is bare;
    # logging.BASIC_FORMAT is the only additional accepted logger envelope.
    prefix = 'WARNING:mino_nexus.core.bounded_workers:'
    message = body[len(prefix):] if body.startswith(prefix) else body
    worker = re.fullmatch(r'callback_worker_stack thread=(asyncio_[0-9]{1,4}) stack=(.+)', message)
    deadline = re.fullmatch(r'worker_deadline pool=(mcp-auth|mcp-control|mcp-tools) call=[a-f0-9]{32} operation=[^\s]{1,160} elapsed=[0-9]+(?:\.[0-9]+)? stack=(.+)', message)
    if not worker and not deadline:
        return None, classification, 0
    match = worker or deadline
    category = 'callback_worker_stack' if worker else 'worker_deadline'
    locations, omitted = [], 0
    for piece in match.group(2).split(' > '):
        frame = re.fullmatch(r'([^\s:]{1,400}):([0-9]{1,6}):([A-Za-z_][A-Za-z_0-9]{0,79}|<module>|<lambda>|<listcomp>|<dictcomp>|<genexpr>)', piece)
        if not frame:
            # Appended body/source/locals make the whole event untrustworthy.
            return None, classification, 1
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
    row['thread' if worker else 'pool'] = match.group(1)
    return row, classification, omitted


def filter_stream(stream, emit):
    counters = Counter()
    emitted = total_bytes = lines = omitted = invalid_timestamps = in_window = outside_window = 0
    truncated = False
    while total_bytes < MAX_INPUT_BYTES and lines < MAX_LOG_LINES:
        remaining = MAX_INPUT_BYTES - total_bytes
        raw = stream.readline(min(MAX_LINE_BYTES + 1, remaining))
        if not raw:
            break
        lines += 1
        total_bytes += len(raw)
        if total_bytes >= MAX_INPUT_BYTES:
            truncated = True
            break
        if len(raw) > MAX_LINE_BYTES:
            truncated = True
            while raw and not raw.endswith(b'\n') and total_bytes < MAX_INPUT_BYTES:
                raw = stream.readline(min(MAX_LINE_BYTES + 1, MAX_INPUT_BYTES - total_bytes))
                total_bytes += len(raw)
            continue
        text = raw.decode('utf-8', errors='replace')
        try:
            _, _, instant = source_line(text)
        except ValueError:
            invalid_timestamps += 1
            continue
        if not utc(START) <= instant < utc(END):
            outside_window += 1
            continue
        in_window += 1
        row, category, missing = project(text)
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
    truncated |= lines >= MAX_LOG_LINES or total_bytes >= MAX_INPUT_BYTES
    return {'type': 'projection_summary', 'window_start': START, 'window_end_exclusive': END,
            'scanned_lines': lines, 'scanned_bytes': total_bytes, 'emitted_records': emitted,
            'classification_counts': dict(counters), 'classification_scope': 'container_window_not_run_attributed',
            'classification_kind': 'text_matches_not_event_counts',
            'invalid_timestamp_lines': invalid_timestamps, 'in_window_lines': in_window,
            'outside_window_lines': outside_window,
            'window_observation': 'some_timestamped_lines' if in_window else 'not_observed',
            'window_coverage': 'not_proven_from_filtered_docker_history',
            'unrecognized_or_capped_locations': omitted, 'truncated_or_tail_may_be_incomplete': truncated,
            'input_tail_limit': MAX_LOG_LINES, 'output_record_limit': MAX_RECORDS,
            'status': 'incomplete', 'projection_status': 'observed' if emitted else 'no_match',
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
        return 4  # Historical coverage is not proven; observed projected facts remain useful.
    except Exception:
        emit({'type': 'error', 'reason': 'bounded_report_failed'})
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
