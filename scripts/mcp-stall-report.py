"""Fixed read-only Docker projection; no raw log, credential, source text or DB access."""
from collections import Counter
from datetime import datetime, timezone
import json
import re
import subprocess
import sys

CONTAINER = 'mino-production-nexus-1'
START = '2026-12-08T10:11:40Z'
END = '2026-12-08T10:13:00Z'
NODE = 'e22615fbbb917111'
SESSIONS = {'CR261208101135410': 'CR261208101135410::debug::webe22615fbbb917111'}
MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_LINE_BYTES = 16384
MAX_LOG_LINES = 20000
MAX_RECORDS = 80
MAX_LOCATIONS = 6
MAX_OUTPUT_CHARS = 1200
CODES = frozenset(('AmbiguousForeignKeysError', 'ArgumentError', 'ArithmeticError', 'AssertionError', 'AttributeError', 'AwaitRequired', 'Base20DeprecationWarning', 'BlockingIOError', 'BrokenPipeError', 'BufferError', 'BytesWarning', 'ChildProcessError', 'CircularDependencyError', 'CompileError', 'ConnectionAbortedError', 'ConnectionError', 'ConnectionRefusedError', 'ConnectionResetError', 'ConstraintColumnNotFoundError', 'DBAPIError', 'DataError', 'DatabaseError', 'DeprecationWarning', 'DisconnectionError', 'DuplicateColumnError', 'EOFError', 'EncodingWarning', 'EnvironmentError', 'Exception', 'ExceptionGroup', 'FileExistsError', 'FileNotFoundError', 'FloatingPointError', 'FutureWarning', 'IOError', 'IdentifierError', 'IllegalStateChangeError', 'ImportError', 'ImportWarning', 'IndentationError', 'IndexError', 'IntegrityError', 'InterfaceError', 'InternalError', 'InterruptedError', 'InvalidRequestError', 'InvalidatePoolError', 'IsADirectoryError', 'KeyError', 'LegacyAPIWarning', 'LookupError', 'MemoryError', 'MissingGreenlet', 'ModuleNotFoundError', 'MovedIn20Warning', 'MultipleResultsFound', 'NameError', 'NoForeignKeysError', 'NoInspectionAvailable', 'NoReferenceError', 'NoReferencedColumnError', 'NoReferencedTableError', 'NoResultFound', 'NoSuchColumnError', 'NoSuchModuleError', 'NoSuchTableError', 'NotADirectoryError', 'NotImplementedError', 'NotSupportedError', 'OSError', 'ObjectNotExecutableError', 'OperationalError', 'OverflowError', 'PendingDeprecationWarning', 'PendingRollbackError', 'PermissionError', 'ProcessLookupError', 'ProgrammingError', 'RecursionError', 'ReferenceError', 'ResourceClosedError', 'ResourceWarning', 'RuntimeError', 'RuntimeWarning', 'SADeprecationWarning', 'SAPendingDeprecationWarning', 'SATestSuiteWarning', 'SAWarning', 'SQLAlchemyError', 'ScriptAbort', 'StatementError', 'StopAsyncIteration', 'StopIteration', 'SyntaxError', 'SyntaxWarning', 'SystemError', 'TabError', 'TimeoutError', 'TypeError', 'UnboundExecutionError', 'UnboundLocalError', 'UnicodeDecodeError', 'UnicodeEncodeError', 'UnicodeError', 'UnicodeTranslateError', 'UnicodeWarning', 'UnreflectableTableError', 'UnsupportedCompilationError', 'UserWarning', 'ValueError', 'Warning', 'ZeroDivisionError', 'account_app_not_in_scope', 'account_data_invalid', 'account_not_found', 'account_queue_ahead', 'account_requirements_invalid', 'account_scope_invalid', 'account_scope_mismatch', 'account_slot_already_bound', 'account_slot_invalid', 'account_slot_scope_mismatch', 'account_slots_distinct_unavailable', 'agent_tool_arguments_invalid', 'agent_tool_arguments_required', 'app_not_in_repo_config', 'app_project_mismatch', 'author_key_reference_requires_review', 'binding_store_unavailable', 'block_empty', 'blocked_by_update', 'business_event_migration_required', 'callback_admission_replaced', 'callback_connection_retired', 'callback_outcome_unknown', 'callback_overloaded', 'callback_rejected', 'callback_scope_expired', 'case_compilation_removed', 'current_persisted_owner_unconfirmed', 'current_registry_owner_unconfirmed', 'declared_account_lease_unavailable', 'diagnostic_unavailable', 'document_file_too_large', 'document_file_type_invalid', 'dynamic_account_retry_claim_mismatch', 'dynamic_account_retry_scope_changed', 'dynamic_account_wait', 'dynamic_account_write_unconfirmed', 'execution_metadata_missing', 'foreground_probe_empty', 'framework_capability_unknown', 'im_channel_retired', 'initial_session_required', 'input_action_not_allowed', 'integration_agent_native', 'intent_unknown', 'legacy_rerun_requires_original_run_recipe', 'login_required', 'mcp_auth_unavailable', 'mcp_outcome_unknown', 'mcp_overloaded', 'missing_ref', 'mixed_business_event_requires_review', 'model_empty', 'model_unconfigured', 'native_delivery_internal_error', 'native_output_rebinding_required', 'native_write_original_reconciliation_required', 'navigation_degraded_missing_fsm', 'nexus_restarted', 'observation_missing', 'ordinary_execution_result', 'ordinary_navigation', 'otp_environment_unavailable', 'otp_gmail_empty', 'otp_node_unavailable', 'overlay_evidence_missing', 'policy_admin_required', 'project_not_found', 'reconcile_original_attempt', 'record_manually_closed', 'record_not_found', 'record_terminal_missed_projection', 'records_not_sealed', 'records_still_open', 'recovery_action_forbidden', 'recovery_sequence_too_long', 'recovery_step_invalid', 'release_failed', 'repo_apps_invalid', 'requirements_need_compile', 'rerun_request_already_admitted', 'reserve_failed', 'resource_account_lease_held', 'resource_account_missing', 'resource_account_scope_mismatch', 'resource_attempt_mismatch', 'resource_busy', 'resource_held_by_other_attempt', 'resource_isolated', 'resource_lease_expired', 'resource_lease_lost', 'resource_reset_verification_required', 'resource_state_isolated', 'restart_stop_and_reset_evidence_required', 'result_missing', 'run_write_stopped', 'scout_admission_contract_unavailable', 'scout_dynamic_account_contract_unavailable', 'screen_obstacle_invalid', 'script_binding_missing', 'script_edited_locally', 'script_failed', 'script_file_missing', 'script_revision_missing', 'script_revision_unresolved', 'script_step_missing', 'sealed_plan_not_case_serial', 'sealed_plan_part_not_ready', 'sheet_task_source_binding_missing', 'source_generation_changed', 'source_plugin_unavailable', 'source_read_lease_expired', 'source_response_invalid', 'state_already_satisfied', 'stop_action_identity_unavailable', 'stop_evidence_unavailable', 'target_not_admitted', 'task_already_finished', 'task_cancelled', 'task_not_found', 'task_waiting_for_device', 'testing_plan_part_not_ready', 'testing_plan_retry_budget_exhausted', 'testing_profile_owner_mismatch', 'unavailable_cap', 'unsupported', 'verification_plan_required', 'vlm_failed', 'web_parallel_full', 'workflow_attempt_in_progress', 'workflow_business_answer_verification_required', 'workflow_environment_reuse_scope_mismatch', 'workflow_final_requires_all_targets_judged', 'workflow_rerun_full_manifest_scope_required', 'workflow_rerun_original_revision_mismatch', 'workflow_rerun_original_run_not_settled', 'workflow_rerun_part_ambiguous', 'workflow_rerun_part_not_settled', 'workflow_reuse_plan_script_revision_mismatch', 'workflow_reuse_plan_source_mismatch', 'write_outcome_unknown', 'write_safety_isolated'))
# Only known code coordinates are projected; arbitrary strings that resemble frames are omitted.
LOCATIONS = {'concurrent/futures/thread.py': ('_worker', 'run'), 'contextlib.py': ('__enter__', '__exit__'), 'mino_nexus/api/rMcp.py': ('_call_tool', '_tool_call', 'call_tool', 'invoke'), 'mino_nexus/api/ws/node.py': ('_dispatch_heartbeats', '_dispatch_inbound', '_handle_inbound', 'invoke', 'on_text'), 'mino_nexus/casework/execution_resources.py': ('_attempt_rows', '_same_attempt', 'admission', 'assert_current', 'claim_without_account', 'heartbeat', 'loop', 'release', 'renew', 'renew_device_leases'), 'mino_nexus/casework/run_store.py': ('_case_brief', '_case_display_title', '_close_open_sessions', '_count_runs', '_distinct_app_ids', '_fetch_payloads', '_now', '_parse_payload', '_public_case', '_recompute', '_report_url', '_retention_refs', '_retention_unresolved', '_run_case_meta', '_run_matches_sn', '_run_row', '_session_status_for_close', '_slim_doc', '_task_summaries', '_trim_runs', '_upsert_run', 'begin_report_generation', 'busy_task_for_sn', 'cancel_requested', 'cancel_run', 'clear_cancel', 'debug_formal_runs', 'finish', 'get', 'last_case_results', 'list_runs', 'list_tasks', 'new_run_id', 'notify_resource_change', 'patch_case', 'patch_report_index', 'put', 'reconcile_stale_running_runs', 'refresh_scout_case', 'release_finished_resource_group', 'report_run_id', 'request_cancel', 'request_receipt', 'resume_account_execution_budget', 'running_index', 'running_run_ids_for_sn', 'seed_case', 'summary_for_apps', 'task_cancelled', 'task_is_live', 'to_task_json', 'trim_history', 'wait_for_resource_group', 'wait_resource_change'), 'mino_nexus/core/bounded_workers.py': ('invoke', 'run'), 'mino_nexus/core/callback_scope.py': ('bind_callback_scope', 'callback_boundary', 'require_callback_current'), 'mino_nexus/core/database.py': ('_build_engine', '_load_models', '_set_sqlite_pragma', 'ensure_db', 'get_db', 'rebind_sqlite_to_data_dir', 'register_bootstrap', 'register_model_loader', 'session_scope'), 'mino_nexus/loop/scout_record_tasks.py': ('_observe_receipt_gap', '_owner_or_physical', '_predecessor_confirmed', '_project', '_project_capacity_wait', '_receipt_wait', '_request', '_sleep_for_receipt', '_supports_admission_feature', '_supports_capacity_deferral', 'dispatch', 'project', 'receive', 'refresh_resources', 'restore_admission', 'wait_attempt'), 'mino_nexus/loop/script_callback.py': ('_account', '_account_impl', '_call', '_lease', '_require', 'handle'), 'mino_nexus/resources/accounts/lease.py': ('_account_id', '_clear_leased', '_effective_secrets_for_ctx', '_excluded_accounts_for_slot', '_lease_failure_base', '_lease_for_context', '_lease_ttl_sec', '_lease_unavailable_hint', '_login_kind_for_ctx', '_login_mode_for_ctx', '_mark_leased', '_pick_row', '_purge_expired_leases', '_rebuild_account_views', '_requirements_from_ctx', '_restore_leases_for_run', '_row_matches_ctx_login_kind', '_script_identity_matches', '_seed_legacy_account_views', 'account_login_policy', 'apply_lease_to_ctx', 'current_lease_is_active', 'ensure_case_account_lease', 'ensure_run_account_lease', 'format_accounts_brief', 'lease_for_context', 'lease_scoped_script_account', 'lease_script_account', 'leased_account_entries', 'leased_account_for_slot', 'normalize_account_slot', 'persist_account_facets', 'release_ctx_account', 'release_ctx_lease', 'release_ctx_slot', 'release_run_lease', 'renew_run_lease', 'restore_lease_for_run', 'restore_lease_slot_for_run', 'restore_leases_for_run', 'row_satisfies_requirements', 'same_scope', 'scoped', 'slot_conflict', 'validate_account_slot'), 'mino_nexus/resources/node_registry.py': ('__init__', '_callback_lock', '_channel_connected', '_channel_value', '_device_identity_valid', '_ev_channel_changed', '_ev_device_found', '_ev_device_lost', '_ev_engine_crashed', '_ev_im_message', '_ev_plugin_progress', '_ev_shutting_down', '_ev_update_progress', '_place_device', '_plain_values', '_plugin_platforms', '_plugin_status', '_public_plugin_job', '_record_device', '_secret_names', '_update_binding_epoch', 'alive', 'available_executors', 'brief', 'callback_scope', 'connectivity_flags', 'devices', 'disconnect', 'execution_snapshot', 'get_node', 'get_registry', 'heartbeat', 'heartbeat_liveness_window_sec', 'known_node_events', 'node_event', 'nodes', 'note_host_mode', 'note_plugins', 'note_seen', 'persist_snapshot', 'provides', 'register', 'register_node_event', 'require_current', 'resolve', 'sanitize_plugins'), 'mino_nexus/resources/node_store.py': ('_node_row', '_now_iso', '_root', '_save', '_save_studios', '_studio_root', 'filter_nodes', 'get_node', 'is_admin', 'list_nodes', 'list_studios', 'node_visible', 'ownership_label', 'remember_studio', 'sanitize_id', 'upsert'), 'mino_nexus/resources/pool_account_store.py': ('_account_to_dict', '_facets_for_account', '_now', '_read_credentials', '_registered_at_iso', '_upsert_row', '_write_facets', 'clear_leases_for_run', 'count_accounts', 'delete_one', 'env_without_test_accounts_blob', 'get_account', 'lease_detail', 'list_accounts', 'read_account_credentials', 'read_leased_account_credentials', 'replace_all', 'session_id', 'set_account_lease', 'try_claim_account_lease', 'upsert_one'), 'mino_nexus/resources/scout_record_store.py': ('_finite_positive', '_now', '_process_tree_stop_valid', '_terminal_scan_page', '_view', 'acknowledge_scoped_deferral', 'admission_without_execution', 'begin_scoped_submission', 'bind_admission_store', 'dynamic_account_terminal', 'execution_outcome_unknown', 'for_node', 'for_task', 'get', 'manually_closed', 'mark_dynamic_account_wait', 'pending_for_node', 'persist_resource_request', 'query_page', 'receive', 'register', 'reject_unstarted', 'release_evidence_confirmed', 'request_cancel', 'resource_isolated', 'resumable_task_ids', 'retire_attempt', 'save_resource_stop', 'sealed_task_ids_for_node', 'settle_resources', 'stop_evidence_confirmed', 'terminal_records_for_projection', 'terminal_records_for_recovery', 'terminal_records_for_settlement', 'view', 'web_stop_proof_valid', 'web_stop_recovery_candidate'), 'sqlalchemy/engine/base.py': ('_begin_impl', '_commit_impl', '_exec_single_context', '_execute_clauseelement', '_execute_context', '_handle_dbapi_exception', 'execute'), 'sqlalchemy/engine/default.py': ('do_begin', 'do_commit', 'do_execute', 'do_rollback'), 'sqlalchemy/orm/session.py': ('_connection_for_bind', '_execute_internal', '_get_impl', '_prepare_impl', 'commit', 'connection', 'execute', 'get'), 'threading.py': ('__enter__', '_bootstrap', '_bootstrap_inner', 'acquire', 'run', 'wait')}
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
    nexus_locations, library_locations, omitted = [], [], 0
    for index, piece in enumerate(match.group(2).split(' > ')):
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
            group = nexus_locations if known.startswith('mino_nexus/') else library_locations
            if len(group) >= 3:
                group.pop(0)
                omitted += 1
            group.append((index, f'{known}:{int(line)}:{function}'))
    locations = [location for _, location in sorted(nexus_locations + library_locations)]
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
