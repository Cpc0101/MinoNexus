"""Fixed one-shot Compose window; no arbitrary inputs, secrets, SQL or raw logs."""
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import signal
import fcntl
import time

ROOT=Path('/home/ubuntu/mino-production')
CONFIG=ROOT/'docker-compose.yml'
CONFIG_SHA='c89603e153f94ae042f8edfc7f2cc789dd79dbfad6b33787e5d778ac6a008595'
CONTAINER='mino-production-nexus-1'
IMAGE='hkccr.ccs.tencentyun.com/mino/mino-nexus:0.1.190-2d4c167be7c04200878548653493813923ebfa69'
SETTING='MINO_SQLITE_WRITER_TRACE_UNTIL_EPOCH'
DEPLOY_LOCK=ROOT/'.deploy.lock'
MARKER_LABEL='com.mino.writer-observation.run'
COMPOSE=['docker','compose','--project-directory',str(ROOT),'-f',str(CONFIG)]
EVENTS=frozenset('connection_open write_request writer_acquired writer_tracking_unknown statement_error autocommit_write_interval_unknown statement_write_ownership_unknown commit_sql_complete rollback_sql_complete outer_release_complete transaction_end_unknown context_exit_error context_commit_complete context_rollback_complete connection_mode_assignment_failed_unknown connection_mode_boundary_unknown context_autocommit_mode_noop_unknown context_failure_boundary_unknown error_transaction_ended_release_time_unknown error_transaction_state_unknown opaque_statement_boundary_unknown classification_failed_unknown connection_observation_disabled_unknown close_enter close_error close_returned_release_unknown connection_closed observation_closed'.split()) | frozenset(label+suffix for label in ['commit','rollback'] for suffix in ['_enter','_error','_error_transaction_ended_unknown','_error_state_unknown','_autocommit_mode_noop_unknown','_complete'])
MODULES=frozenset('core/database.py casework/run_store.py resources/node_store.py resources/node_registry.py resources/pool_account_store.py resources/accounts/lease.py resources/resource_claim_tx.py casework/execution_resources.py resources/scout_record_store.py loop/scout_record_tasks.py'.split())
FUNCTIONS = {'casework/execution_resources.py': ('_attempt_rows', '_same_attempt', 'admission', 'assert_current', 'claim_without_account', 'heartbeat', 'loop', 'release', 'renew', 'renew_device_leases'), 'casework/run_store.py': ('_case_brief', '_case_display_title', '_close_open_sessions', '_count_runs', '_distinct_app_ids', '_fetch_payloads', '_now', '_parse_payload', '_public_case', '_recompute', '_report_url', '_retention_refs', '_retention_unresolved', '_run_case_meta', '_run_matches_sn', '_run_row', '_session_status_for_close', '_slim_doc', '_task_summaries', '_trim_runs', '_upsert_run', 'begin_report_generation', 'busy_task_for_sn', 'cancel_requested', 'cancel_run', 'clear_cancel', 'debug_formal_runs', 'finish', 'get', 'last_case_results', 'list_runs', 'list_tasks', 'new_run_id', 'notify_resource_change', 'patch_case', 'patch_report_index', 'put', 'reconcile_stale_running_runs', 'refresh_scout_case', 'release_finished_resource_group', 'report_run_id', 'request_cancel', 'request_receipt', 'resume_account_execution_budget', 'running_index', 'running_run_ids_for_sn', 'seed_case', 'summary_for_apps', 'task_cancelled', 'task_is_live', 'to_task_json', 'trim_history', 'wait_for_resource_group', 'wait_resource_change'), 'core/database.py': ('_build_engine', '_load_models', '_set_sqlite_pragma', 'ensure_db', 'get_db', 'rebind_sqlite_to_data_dir', 'register_bootstrap', 'register_model_loader', 'session_scope'), 'loop/scout_record_tasks.py': ('_observe_receipt_gap', '_owner_or_physical', '_predecessor_confirmed', '_project', '_project_capacity_wait', '_receipt_wait', '_request', '_sleep_for_receipt', '_supports_admission_feature', '_supports_capacity_deferral', 'dispatch', 'project', 'receive', 'refresh_resources', 'restore_admission', 'wait_attempt'), 'resources/accounts/lease.py': ('_account_id', '_clear_leased', '_effective_secrets_for_ctx', '_excluded_accounts_for_slot', '_lease_failure_base', '_lease_for_context', '_lease_ttl_sec', '_lease_unavailable_hint', '_login_kind_for_ctx', '_login_mode_for_ctx', '_mark_leased', '_pick_row', '_purge_expired_leases', '_rebuild_account_views', '_requirements_from_ctx', '_restore_leases_for_run', '_row_matches_ctx_login_kind', '_script_identity_matches', '_seed_legacy_account_views', 'account_login_policy', 'apply_lease_to_ctx', 'current_lease_is_active', 'ensure_case_account_lease', 'ensure_run_account_lease', 'format_accounts_brief', 'lease_for_context', 'lease_scoped_script_account', 'lease_script_account', 'leased_account_entries', 'leased_account_for_slot', 'normalize_account_slot', 'persist_account_facets', 'release_ctx_account', 'release_ctx_lease', 'release_ctx_slot', 'release_run_lease', 'renew_run_lease', 'restore_lease_for_run', 'restore_lease_slot_for_run', 'restore_leases_for_run', 'row_satisfies_requirements', 'same_scope', 'scoped', 'slot_conflict', 'validate_account_slot'), 'resources/node_registry.py': ('__init__', '_callback_lock', '_channel_connected', '_channel_value', '_device_identity_valid', '_ev_channel_changed', '_ev_device_found', '_ev_device_lost', '_ev_engine_crashed', '_ev_im_message', '_ev_plugin_progress', '_ev_shutting_down', '_ev_update_progress', '_place_device', '_plain_values', '_plugin_platforms', '_plugin_status', '_public_plugin_job', '_record_device', '_secret_names', '_update_binding_epoch', 'alive', 'available_executors', 'brief', 'callback_scope', 'connectivity_flags', 'devices', 'disconnect', 'execution_snapshot', 'get_node', 'get_registry', 'heartbeat', 'heartbeat_liveness_window_sec', 'known_node_events', 'node_event', 'nodes', 'note_host_mode', 'note_plugins', 'note_seen', 'persist_snapshot', 'provides', 'register', 'register_node_event', 'require_current', 'resolve', 'sanitize_plugins'), 'resources/node_store.py': ('_node_row', '_now_iso', '_root', '_save', '_save_studios', '_studio_root', 'filter_nodes', 'get_node', 'is_admin', 'list_nodes', 'list_studios', 'node_visible', 'ownership_label', 'remember_studio', 'sanitize_id', 'upsert'), 'resources/pool_account_store.py': ('_account_to_dict', '_facets_for_account', '_now', '_read_credentials', '_registered_at_iso', '_upsert_row', '_write_facets', 'clear_leases_for_run', 'count_accounts', 'delete_one', 'env_without_test_accounts_blob', 'get_account', 'lease_detail', 'list_accounts', 'read_account_credentials', 'read_leased_account_credentials', 'replace_all', 'session_id', 'set_account_lease', 'try_claim_account_lease', 'upsert_one'), 'resources/resource_claim_tx.py': ('_lease_holder_terminal', '_same_attempt', '_without_code', 'admission_block', 'claim_account_in_transaction', 'claim_failure_code', 'claim_failure_detail', 'claim_in_transaction', 'deny_claim', 'execution_resource_key', 'holder_reason', 'reset_claim_failure', 'web_capacity'), 'resources/scout_record_store.py': ('_finite_positive', '_now', '_process_tree_stop_valid', '_terminal_scan_page', '_view', 'acknowledge_scoped_deferral', 'admission_without_execution', 'begin_scoped_submission', 'bind_admission_store', 'dynamic_account_terminal', 'execution_outcome_unknown', 'for_node', 'for_task', 'get', 'manually_closed', 'mark_dynamic_account_wait', 'pending_for_node', 'persist_resource_request', 'query_page', 'receive', 'register', 'reject_unstarted', 'release_evidence_confirmed', 'request_cancel', 'resource_isolated', 'resumable_task_ids', 'retire_attempt', 'save_resource_stop', 'sealed_task_ids_for_node', 'settle_resources', 'stop_evidence_confirmed', 'terminal_records_for_projection', 'terminal_records_for_recovery', 'terminal_records_for_settlement', 'view', 'web_stop_proof_valid', 'web_stop_recovery_candidate')}
ERRORS=frozenset('Error DatabaseError OperationalError IntegrityError ProgrammingError InterfaceError DataError NotSupportedError InternalError unrecognized_error'.split())
COVERAGE='process_local_only_external_and_pre_enable_writers_unknown'
INTERVAL='post_successful_statement_confirmation_not_exact_sqlite_acquisition'
MAX_BYTES=1048576;MAX_LINES=4000;MAX_RECORDS=256


class Refusal(Exception):pass
class UnknownWrite(Exception):pass


def emit(value):
    try:print(json.dumps(value,separators=(',',':'),allow_nan=False),flush=True)
    except (BrokenPipeError,OSError):pass


def inspect(kind,target,template):
    try:r=subprocess.run(['docker',*kind,'--format',template,target],capture_output=True,text=True,timeout=15)
    except Exception:raise Refusal('inspect_unavailable') from None
    if r.returncode:raise Refusal('inspect_unavailable')
    try:return json.loads(r.stdout)
    except ValueError:raise Refusal('invalid_inspect') from None


def sample(base=False,healthy=True,running=True,expected_image=IMAGE):
    fields=['.Id','.Config.Image','.Image','.State.Status','.State.Health.Status']
    fields+=['(index .Config.Labels "com.docker.compose.'+key+'")' for key in ['project','service','project.working_dir','project.config_files']]
    value=inspect(['inspect'],CONTAINER,'['+','.join('{{json '+x+'}}' for x in fields)+']')
    if (not isinstance(value,list) or len(value)!=9 or not re.fullmatch('[a-f0-9]{64}',str(value[0]))
            or value[1]!=expected_image or not re.fullmatch('sha256:[a-f0-9]{64}',str(value[2]))
            or running and value[3]!='running' or value[5:8]!=['mino-production','nexus',str(ROOT)] or healthy and value[4]!='healthy'):raise Refusal('container_identity_or_health_mismatch')
    if base and value[8]!=str(CONFIG):raise Refusal('base_compose_identity_mismatch')
    return value


def healthy_instance(identity,base=False):
    deadline=time.monotonic()+30
    for attempt in range(16):
        if time.monotonic()>=deadline:break
        current=sample(base=base,healthy=False,expected_image=identity[1])
        if current[0]!=identity[0] or current[2]!=identity[2]:raise Refusal('instance_changed_during_health_check')
        if current[4]=='healthy':return current
        if attempt<15:time.sleep(min(2,max(0,deadline-time.monotonic())))
    raise Refusal('health_not_confirmed')


def config_hash():
    fd=os.open(CONFIG,os.O_RDONLY|os.O_NOFOLLOW)
    with os.fdopen(fd,'rb') as stream:
        info=os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size>1048576:raise Refusal('config_invalid')
        value=hashlib.sha256(stream.read(1048577)).hexdigest()
    if value!=CONFIG_SHA:raise Refusal('config_changed')
    return value


def acquire_deploy_lock():
    fd=os.open(DEPLOY_LOCK,os.O_WRONLY|os.O_NOFOLLOW)
    try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except Exception:
        os.close(fd)
        raise Refusal('deploy_lock_unavailable') from None
    return fd


def dedicated_proof(container_id,deadline,marker):
    if not re.fullmatch("[a-f0-9]{64}",container_id):raise Refusal("invalid_proof_container")
    # Docker evaluates only dedicated key/marker predicates at the source.
    # No Env value or complete Env object leaves the Docker formatter.
    template=('{{$seen := false}}{{$equal := false}}{{$duplicate := false}}'
        '{{range .Config.Env}}{{if eq (index (split . "=") 0) "'+SETTING+'"}}'
        '{{if $seen}}{{$duplicate = true}}{{end}}{{$seen = true}}'
        '{{if eq . "'+SETTING+'='+str(deadline)+'"}}{{$equal = true}}{{end}}{{end}}{{end}}'
        '{{$markerSeen := false}}{{$markerEqual := false}}'
        '{{range $key,$value := .Config.Labels}}{{if eq $key "'+MARKER_LABEL+'"}}'
        '{{$markerSeen = true}}{{if eq $value "'+marker+'"}}{{$markerEqual = true}}{{end}}{{end}}{{end}}'
        '[{{$seen}},{{$equal}},{{$duplicate}},{{$markerSeen}},{{$markerEqual}}]')
    result=inspect(['inspect'],container_id,template)
    if not isinstance(result,list) or len(result)!=5 or any(type(v) is not bool for v in result):raise Refusal('dedicated_proof_unavailable')
    return result


def compose(image_id,enable=None,marker=None):
    if not re.fullmatch('sha256:[a-f0-9]{64}',image_id):raise Refusal('invalid_local_image')
    args=COMPOSE+['-f','-','up','--no-build','--pull','never','-d','--no-deps','nexus']
    payload='services:\n  nexus:\n    image: "'+image_id+'"\n'
    if enable is not None:
        payload+='    environment:\n      '+SETTING+': "'+str(enable)+'"\n    labels:\n      '+MARKER_LABEL+': "'+marker+'"\n'
    try:r=subprocess.run(args,input=payload,text=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=90)
    except Exception:raise UnknownWrite('compose_result_unknown') from None
    if r.returncode:raise UnknownWrite('compose_nonzero_result_unknown')


def number(value,integer=False):
    return type(value) is int and 0<=value<=10**15 if integer else type(value) in (int,float) and math.isfinite(value) and 0<=value<=10**15


PREFIXES=('WARNING:mino_nexus.core.sqlite_writer_observation:sqlite_writer_observation ','sqlite_writer_observation ')
FINISH_EVENTS=frozenset('commit_sql_complete rollback_sql_complete outer_release_complete transaction_end_unknown context_commit_complete context_rollback_complete connection_mode_assignment_failed_unknown connection_mode_boundary_unknown context_failure_boundary_unknown error_transaction_ended_release_time_unknown error_transaction_state_unknown opaque_statement_boundary_unknown close_returned_release_unknown'.split()) | frozenset(label+suffix for label in ['commit','rollback'] for suffix in ['_complete','_error_transaction_ended_unknown','_error_state_unknown'])
ERROR_EVENTS=frozenset('statement_error context_exit_error close_error commit_error rollback_error'.split())
ENTER_EVENTS=frozenset('commit_enter rollback_enter close_enter'.split())


def decode(body):
    prefix=next((value for value in PREFIXES if body.startswith(value)),None)
    if prefix is None:return None,0,False
    try:
        row=json.loads(body[len(prefix):])
        if not isinstance(row,dict) or type(row.get('schema')) is not int or row['schema']!=1:raise ValueError()
        epoch=row.get('epoch');event=row.get('event')
        if not isinstance(epoch,str) or not re.fullmatch('[a-f0-9]{32}',epoch) or event not in EVENTS:raise ValueError()
        if event=='observation_closed':
            if set(row)!={'schema','epoch','event','dropped','sink_failures','active_unfinished','coverage'}:raise ValueError()
            if not all(number(row[k],True) for k in ['dropped','sink_failures','active_unfinished']) or row['coverage']!='incomplete_process_local_window':raise ValueError()
            return {'schema':1,'epoch':epoch,'event':event,'dropped':row['dropped'],'sink_failures':row['sink_failures'],'active_unfinished':row['active_unfinished'],'coverage':'incomplete_process_local_window'},0,False
        required={'schema','epoch','event','connection','generation','at_monotonic','locations','coverage'}
        extra=set()
        if event=='writer_acquired':extra={'writer','acquisition','interval_scope'}
        elif event in FINISH_EVENTS:extra={'writer','duration_ms','interval_scope'}
        elif event in ERROR_EVENTS:extra={'error_class'} | ({'duration_ms'} if event=='statement_error' else set())
        elif event=='autocommit_write_interval_unknown':extra={'duration_ms'}
        optional={'writer','interval_scope'} if event in ENTER_EVENTS else set()
        if not (required | extra) <= set(row) or set(row)-(required|extra|optional):raise ValueError()
        if not all(number(row[k],True) for k in ['connection','generation']) or not number(row['at_monotonic']):raise ValueError()
        if row['coverage']!=COVERAGE or not isinstance(row['locations'],list) or len(row['locations'])>3:raise ValueError()
        locations=[];omitted=0
        for loc in row['locations']:
            if not isinstance(loc,str):raise ValueError()
            match=re.fullmatch(r'([a-z_/]+\.py):([0-9]{1,6}):([A-Za-z_][A-Za-z_0-9]{0,79})',loc)
            if not match or not 1<=int(match[2])<=100000:raise ValueError()
            module,line,function=match.groups()
            if module not in FUNCTIONS or function not in FUNCTIONS[module]:omitted+=1;continue
            locations.append(module+':'+str(int(line))+':'+function)
        output={'schema':1,'epoch':epoch,'event':event,'connection':row['connection'],'generation':row['generation'],'at_monotonic':row['at_monotonic'],'locations':locations,'coverage':COVERAGE}
        if 'writer' in row:
            if not number(row['writer'],True) or row['writer']<1 or row.get('interval_scope')!=INTERVAL:raise ValueError()
            output.update(writer=row['writer'],interval_scope=INTERVAL)
        elif 'interval_scope' in row:raise ValueError()
        if 'duration_ms' in row:
            if not number(row['duration_ms']):raise ValueError()
            output['duration_ms']=row['duration_ms']
        if 'error_class' in row:
            if row['error_class'] not in ERRORS:raise ValueError()
            output['error_class']=row['error_class']
        if 'acquisition' in row:
            if row['acquisition'] not in ['explicit_begin','successful_dml_in_transaction']:raise ValueError()
            output['acquisition']=row['acquisition']
        if len(json.dumps(output))>1200:raise ValueError()
        return output,omitted,False
    except Exception:return None,0,True


def project(body):return decode(body)[0]


def collect(container,start,end):
    args=['timeout','25s','docker','logs','--timestamps','--since',start,'--until',end,'--tail',str(MAX_LINES),container]
    rows=[];bytes_read=lines=invalid=rejected=omitted=0;limited=False
    proc=subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
    try:
        while bytes_read<MAX_BYTES and lines<MAX_LINES:
            raw=proc.stdout.readline(min(16385,MAX_BYTES-bytes_read))
            if not raw:break
            bytes_read+=len(raw);lines+=1
            if len(raw)>16384 or bytes_read>=MAX_BYTES:limited=True;break
            match=re.fullmatch(rb'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z) (.*)\n?',raw.rstrip(b'\r\n'))
            if not match:invalid+=1;continue
            stamp=match[1].decode('ascii')
            # Docker queried the fixed numeric window; UTC lexical seconds with
            # normalized fractional padding preserve the same half-open bound.
            key=stamp[:-1].split('.')[0]
            try:datetime.strptime(key,'%Y-%m-%dT%H:%M:%S')
            except ValueError:invalid+=1;continue
            if not start[:-1]<=key<end[:-1]:invalid+=1;continue
            row,missing,bad=decode(match[2].decode('utf-8',errors='replace'))
            omitted+=missing;rejected+=int(bad)
            if row is not None:
                if len(rows)>=MAX_RECORDS:limited=True;break
                projected={'time_utc':stamp,'data':row}
                if len(json.dumps({'type':'writer_observation',**projected}))>1200:
                    limited=True;continue
                rows.append(projected)
        if bytes_read>=MAX_BYTES or lines>=MAX_LINES:limited=True
        if limited:proc.terminate()
        try:code=proc.wait(timeout=5)
        except subprocess.TimeoutExpired:proc.kill();proc.wait();raise Refusal('log_source_timeout') from None
    finally:
        proc.stdout.close()
    if code and not limited:raise Refusal('log_source_failed')
    by_epoch={}
    for item in rows:by_epoch.setdefault(item['data']['epoch'],[]).append(item['data'])
    lifecycle=True
    for events in by_epoch.values():
        closing=[index for index,event in enumerate(events) if event['event']=='observation_closed']
        if closing!=[len(events)-1]:lifecycle=False;continue
        closed=events[-1]
        if any(closed[key] for key in ['dropped','sink_failures','active_unfinished']):lifecycle=False
    complete=bool(by_epoch) and lifecycle and not limited and not invalid and not rejected and not omitted
    return rows,{'type':'writer_window_summary','bytes':bytes_read,'lines':lines,'records':len(rows),'invalid_source_lines':invalid,'rejected_records':rejected,'omitted_locations':omitted,'limited':limited,'lifecycle':'complete_on_observed_epochs' if complete else 'incomplete','coverage':'filtered_docker_history_not_proven','status':'incomplete'}


def main():
    receipt={'ci_source_sha':globals().get('CI_SOURCE_SHA'),'ci_script_sha256':globals().get('CI_SCRIPT_SHA256'),'type':'writer_window_receipt','enable':'not_submitted','restore':'not_submitted','status':'incomplete'}
    owned=False;active=None;rows=[];summary=None;lock_fd=None
    try:
        if type(globals().get('CI_RUN_ATTEMPT')) is not int or globals().get('CI_RUN_ATTEMPT')!=1 or not re.fullmatch('[1-9][0-9]{0,19}',str(globals().get('CI_RUN_ID',''))):raise Refusal('rerun_or_run_identity_refused')
        if not re.fullmatch('[a-f0-9]{40}',str(receipt['ci_source_sha'])) or not re.fullmatch('[a-f0-9]{64}',str(receipt['ci_script_sha256'])):raise Refusal('ci_provenance_missing')
        trusted=globals().get('TRUSTED_RELEASE_DIGEST','')
        if not re.fullmatch('sha256:[a-f0-9]{64}',str(trusted)):raise Refusal('trusted_release_digest_missing')
        lock_fd=acquire_deploy_lock()
        first=sample(base=True);config_hash()
        image=inspect(['image','inspect'],IMAGE,'[{{json .Id}},{{json .RepoDigests}}]')
        expected_digest='hkccr.ccs.tencentyun.com/mino/mino-nexus@'+trusted
        if not isinstance(image,list) or len(image)!=2 or image[0]!=first[2] or not isinstance(image[1],list) or expected_digest not in image[1]:raise Refusal('trusted_immutable_digest_mismatch')
        receipt.update(container_before=first[0],runtime_repo_digest=expected_digest)
        if dedicated_proof(first[0],0,'absent') != [False,False,False,False,False]:raise Refusal('dedicated_state_not_default')
        if sample(base=True)!=first:raise Refusal('preflight_container_changed')
        start=int(time.time());deadline=start+120
        marker='gha-'+str(CI_RUN_ID)+'-'+str(CI_SOURCE_SHA)[:12]
        receipt.update(start_utc=datetime.fromtimestamp(start,timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),deadline_epoch=deadline,image=IMAGE,image_id=first[2])
        receipt['enable']='submitted'
        compose(first[2],deadline,marker);receipt['enable']='command_returned'
        candidate=sample(healthy=False,expected_image=first[2])
        if candidate[2]!=first[2] or candidate[0]==first[0]:raise Refusal('enabled_rebuild_not_confirmed')
        if dedicated_proof(candidate[0],deadline,marker)!=[True,True,False,True,True]:raise Refusal('enable_ownership_not_proven')
        if sample(healthy=False,expected_image=first[2])[0]!=candidate[0]:raise Refusal("enable_name_changed")
        active=candidate;owned=True
        receipt.update(enable='owned',enabled_ownership_verified=True,container_enabled=active[0])
        healthy_instance(active)
        time.sleep(min(121,max(0,deadline+1-time.time())))
        if sample(expected_image=active[1])[0]!=active[0]:raise Refusal('window_container_changed')
        rows,summary=collect(active[0],receipt['start_utc'],datetime.fromtimestamp(deadline+1,timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
    except UnknownWrite as exc:
        receipt['reason_code']=str(exc)
        if not owned:receipt['enable']='unknown'
    except Exception:receipt['reason_code']='required_fact_or_collection_failed'
    finally:
        if owned:
            try:
                current=sample(healthy=False,running=False,expected_image=active[1])
                if current[0]!=active[0] or current[2]!=active[2] or dedicated_proof(active[0],deadline,marker)!=[True,True,False,True,True]:raise Refusal('restoration_ownership_lost')
                config_hash()
                if sample(healthy=False,running=False,expected_image=active[1])[0]!=active[0]:raise Refusal('restoration_name_changed')
                receipt['restore']='submitted'
                compose(active[2]);receipt['restore']='command_returned'
                restored=sample(healthy=False,expected_image=active[2]);healthy_instance(restored)
                if restored[0]==active[0] or restored[2]!=active[2]:raise Refusal('default_rebuild_not_confirmed')
                if dedicated_proof(restored[0],deadline,marker)!=[False,False,False,False,False]:raise Refusal('default_dedicated_keys_not_absent')
                if sample(healthy=False,expected_image=active[2])[0]!=restored[0]:raise UnknownWrite('final_name_changed')
                receipt.update(restore='completed',dedicated_keys_absent_verified=True,container_restored=restored[0])
            except UnknownWrite:receipt['restore']='unknown'
            except Exception:receipt['restore']='verification_failed'
        if lock_fd is not None:os.close(lock_fd)
    for row in rows:emit({'type':'writer_observation',**row})
    if summary:emit(summary)
    receipt['helper_deadline_is_not_compose_env_removal']=True
    emit(receipt)
    return 4


def interrupted(_signal,_frame):
    raise InterruptedError('maintenance_interrupted')


if __name__=='__main__':
    signal.signal(signal.SIGHUP,interrupted)
    signal.signal(signal.SIGTERM,interrupted)
    raise SystemExit(main())
