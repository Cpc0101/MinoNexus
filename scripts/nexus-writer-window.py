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
import time

ROOT=Path('/home/ubuntu/mino-production')
CONFIG=ROOT/'docker-compose.yml'
CONFIG_SHA='c89603e153f94ae042f8edfc7f2cc789dd79dbfad6b33787e5d778ac6a008595'
CONTAINER='mino-production-nexus-1'
IMAGE='hkccr.ccs.tencentyun.com/mino/mino-nexus:0.1.190-2d4c167be7c04200878548653493813923ebfa69'
SETTING='MINO_SQLITE_WRITER_TRACE_UNTIL_EPOCH'
COMPOSE=['docker','compose','--project-directory',str(ROOT),'-f',str(CONFIG)]
EVENTS=frozenset('connection_open write_request writer_acquired writer_tracking_unknown statement_error autocommit_write_interval_unknown statement_write_ownership_unknown commit_sql_complete rollback_sql_complete outer_release_complete transaction_end_unknown context_exit_error context_commit_complete context_rollback_complete connection_mode_assignment_failed_unknown connection_mode_boundary_unknown context_autocommit_mode_noop_unknown error_transaction_ended_release_time_unknown error_transaction_state_unknown opaque_statement_boundary_unknown classification_failed_unknown connection_observation_disabled_unknown close_enter close_error close_returned_release_unknown connection_closed observation_closed'.split()) | frozenset(label+suffix for label in ['commit','rollback'] for suffix in ['_enter','_error','_error_transaction_ended_unknown','_error_state_unknown','_autocommit_mode_noop_unknown','_complete'])
MODULES=frozenset('core/database.py casework/run_store.py resources/node_store.py resources/node_registry.py resources/pool_account_store.py resources/accounts/lease.py resources/resource_claim_tx.py casework/execution_resources.py resources/scout_record_store.py loop/scout_record_tasks.py'.split())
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


def sample(base=False,healthy=True,running=True):
    fields=['.Id','.Config.Image','.Image','.State.Status','.State.Health.Status']
    fields+=['(index .Config.Labels "com.docker.compose.'+key+'")' for key in ['project','service','project.working_dir','project.config_files']]
    value=inspect(['inspect'],CONTAINER,'['+','.join('{{json '+x+'}}' for x in fields)+']')
    if (not isinstance(value,list) or len(value)!=9 or not re.fullmatch('[a-f0-9]{64}',str(value[0]))
            or value[1]!=IMAGE or not re.fullmatch('sha256:[a-f0-9]{64}',str(value[2]))
            or running and value[3]!='running' or value[5:8]!=['mino-production','nexus',str(ROOT)] or healthy and value[4]!='healthy'):raise Refusal('container_identity_or_health_mismatch')
    if base and value[8]!=str(CONFIG):raise Refusal('base_compose_identity_mismatch')
    return value


def healthy_instance(identity,base=False):
    deadline=time.monotonic()+30
    for attempt in range(16):
        if time.monotonic()>=deadline:break
        current=sample(base=base,healthy=False)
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


def compose(enable=None):
    args=COMPOSE+(['-f','-'] if enable is not None else [])+['up','-d','--no-deps','nexus']
    payload=('services:\n  nexus:\n    environment:\n      '+SETTING+': "'+str(enable)+'"\n') if enable is not None else None
    try:r=subprocess.run(args,input=payload,text=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=90)
    except Exception:raise UnknownWrite('compose_result_unknown') from None
    # A nonzero compose can have partially rebuilt the service. Do not retry it.
    if r.returncode:raise UnknownWrite('compose_nonzero_result_unknown')


def number(value,integer=False):
    return type(value) is int and 0<=value<=10**15 if integer else type(value) in (int,float) and math.isfinite(value) and 0<=value<=10**15


def project(body):
    prefixes=['WARNING:mino_nexus.core.sqlite_writer_observation:sqlite_writer_observation ','sqlite_writer_observation ']
    prefix=next((x for x in prefixes if body.startswith(x)),None)
    if prefix is None:return None
    try:row=json.loads(body[len(prefix):])
    except ValueError:return None
    if not isinstance(row,dict) or type(row.get('schema')) is not int or row.get('schema')!=1 or not re.fullmatch('[a-f0-9]{32}',str(row.get('epoch',''))):return None
    if row.get('event') not in EVENTS:return None
    if row['event']=='observation_closed':
        if set(row)!={'schema','epoch','event','dropped','sink_failures','active_unfinished','coverage'}:return None
        if not all(number(row[k],True) for k in ['dropped','sink_failures','active_unfinished']) or row['coverage']!='incomplete_process_local_window':return None
    else:
        required={'schema','epoch','event','connection','generation','at_monotonic','locations','coverage'}
        optional={'writer','duration_ms','error_class','acquisition','interval_scope'}
        if not required<=set(row) or set(row)-required-optional:return None
        if not all(number(row[k],True) for k in ['connection','generation']) or not number(row['at_monotonic']):return None
        if row['coverage']!=COVERAGE or not isinstance(row['locations'],list) or len(row['locations'])>3:return None
        for loc in row['locations']:
            if not isinstance(loc,str):return None
            match=re.fullmatch(r'([a-z_/]+\.py):([0-9]{1,6}):([A-Za-z_][A-Za-z_0-9]{0,79})',loc)
            if not match or match[1] not in MODULES or not 1<=int(match[2])<=100000:return None
        if 'writer' in row and row['writer'] is not None and not number(row['writer'],True):return None
        if 'duration_ms' in row and not number(row['duration_ms']):return None
        if 'error_class' in row and row['error_class'] not in ERRORS:return None
        if 'interval_scope' in row and row['interval_scope']!=INTERVAL:return None
        if 'acquisition' in row and row['acquisition'] not in ['explicit_begin','successful_dml_in_transaction']:return None
    return row if len(json.dumps(row))<=1200 else None


def collect(container,start,end):
    args=['timeout','25s','docker','logs','--timestamps','--since',start,'--until',end,'--tail',str(MAX_LINES),container]
    rows=[];bytes_read=lines=invalid=0;limited=False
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
            row=project(match[2].decode('utf-8',errors='replace'))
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
    epochs={row['data']['epoch'] for row in rows};closed=[row['data'] for row in rows if row['data']['event']=='observation_closed']
    complete=bool(epochs) and epochs=={row['epoch'] for row in closed} and all(row['dropped']==row['sink_failures']==row['active_unfinished']==0 for row in closed) and not limited and not invalid
    return rows,{'type':'writer_window_summary','bytes':bytes_read,'lines':lines,'records':len(rows),'invalid_source_lines':invalid,'limited':limited,'lifecycle':'complete_on_observed_epochs' if complete else 'incomplete','coverage':'filtered_docker_history_not_proven','status':'incomplete'}


def main():
    receipt={'ci_source_sha':globals().get('CI_SOURCE_SHA'),'ci_script_sha256':globals().get('CI_SCRIPT_SHA256'),'type':'writer_window_receipt','enable':'not_submitted','restore':'not_submitted','status':'incomplete'}
    enabled=False;restore_attempted=False;active=None;rows=[];summary=None
    try:
        if not re.fullmatch('[a-f0-9]{40}',str(receipt['ci_source_sha'])) or not re.fullmatch('[a-f0-9]{64}',str(receipt['ci_script_sha256'])):raise Refusal('ci_provenance_missing')
        first=sample(base=True);config_hash()
        image=inspect(['image','inspect'],IMAGE,'[{{json .Id}},{{json .RepoDigests}}]')
        if not isinstance(image,list) or len(image)!=2 or image[0]!=first[2] or not isinstance(image[1],list):raise Refusal('immutable_image_unverified')
        digests=[v for v in image[1] if isinstance(v,str) and re.fullmatch('hkccr.ccs.tencentyun.com/mino/mino-nexus@sha256:[a-f0-9]{64}',v)]
        if len(digests)!=1:raise Refusal('immutable_digest_ambiguous')
        receipt.update(container_before=first[0],runtime_repo_digest=digests[0])
        if sample(base=True)!=first:raise Refusal('preflight_container_changed')
        start=int(time.time());deadline=start+120
        receipt.update(start_utc=datetime.fromtimestamp(start,timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),deadline_epoch=deadline,image=IMAGE,image_id=first[2])
        receipt['enable']='submitted'
        compose(deadline);enabled=True;receipt['enable']='completed'
        active=sample(healthy=False)
        receipt['container_enabled']=active[0]
        if active[2]!=first[2] or active[0]==first[0]:raise Refusal('enabled_rebuild_not_confirmed')
        healthy_instance(active)
        time.sleep(max(0,deadline+1-time.time()))
        if sample()[0]!=active[0]:raise Refusal('window_container_changed')
        rows,summary=collect(active[0],receipt['start_utc'],datetime.fromtimestamp(deadline+1,timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
    except UnknownWrite as exc:receipt['reason_code']=str(exc);receipt['enable']='unknown' if not enabled else receipt['enable']
    except Exception:receipt['reason_code']='required_fact_or_collection_failed'
    finally:
        # Restore once only after a confirmed successful enable. Unknown writes
        # require original-run reconciliation, never an automatic second rebuild.
        if enabled:
            restore_attempted=True;receipt['restore']='submitted'
            try:
                if active is None:raise Refusal('enabled_instance_unknown_no_restore_write')
                current=sample(healthy=False,running=False)
                if current[0]!=active[0] or current[2]!=active[2]:raise Refusal('foreign_rebuild_no_restore_write')
                config_hash();compose();receipt['restore']='completed'
                restored=sample(base=True,healthy=False)
                healthy_instance(restored,base=True)
                if restored[2]!=active[2] or restored[0]==active[0]:raise Refusal('default_rebuild_not_confirmed')
                receipt['base_identity_verified']=True
                receipt['container_restored']=restored[0]
            except UnknownWrite:receipt['restore']='unknown'
            except Exception:receipt['restore']='verification_failed'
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
