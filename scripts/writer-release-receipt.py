"""Read one exact successful release job's immutable digest, never print its log."""
import json
import os
import re
import subprocess
import sys

REPO='Cpc0101/MinoNexus'
SOURCE='2d4c167be7c04200878548653493813923ebfa69'


def api(path):
    process=subprocess.Popen(['timeout','30s','gh','api','repos/'+REPO+'/actions/'+path],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    try:
        data=process.stdout.read(16777217)
        if len(data)>16777216:
            process.kill();process.wait();raise ValueError('receipt_over_budget')
        if process.wait(timeout=5):raise ValueError('receipt_unavailable')
        return data.decode('utf-8')
    finally:process.stdout.close()


TARGET='hkccr.ccs.tencentyun.com/mino/mino-nexus:0.1.190-'+SOURCE


def paired_chain(log):
    # The deployed workflow brackets docker pull with these fixed messages.
    attempt=0;failed=0;state='idle';digest=None;healthy=False
    for raw in log.splitlines():
        line=re.sub(r'\x1b\[[0-9;]*m','',raw)
        match=re.fullmatch(r'\d{4}-\d\d-\d\dT[^ ]+ (.*)',line)
        if not match:continue
        line=match[1]
        if line.startswith('Pulling '):
            if state not in ('idle','failed') or attempt>=6 or line!='Pulling '+TARGET+' attempt '+str(attempt+1):raise ValueError('pull_pair_ambiguous')
            attempt+=1;state='pulling'
        elif line=='Pull connection failed; retrying after 15s':
            if state!='pulling':raise ValueError('failed_pull_boundary_ambiguous')
            state='failed';failed+=1
        elif line.startswith('Digest: '):
            if state!='pulling' or digest is not None or not re.fullmatch(r'Digest: sha256:[a-f0-9]{64}',line):raise ValueError('digest_pair_ambiguous')
            digest=line[len('Digest: '):];state='digest'
        elif line.startswith('Status: '):
            if state!='digest' or line not in ('Status: Downloaded newer image for '+TARGET,'Status: Image is up to date for '+TARGET):raise ValueError('pull_status_ambiguous')
            state='status'
        elif line.startswith('Pulled immutable Nexus image on Tencent: '):
            if state!='status' or line!='Pulled immutable Nexus image on Tencent: '+TARGET:raise ValueError('pull_end_ambiguous')
            state='closed'
        elif line.startswith('Nexus image already exists on Tencent: '):raise ValueError('cached_image_without_pair')
        elif line=='Production Nexus is healthy at version 0.1.190':
            if state!='closed' or healthy:raise ValueError('health_before_pull_pair')
            healthy=True
    if state!='closed' or not healthy:raise ValueError('exact_deployment_digest_missing')
    return digest,attempt,failed


def paired_digest(log):
    return paired_chain(log)[0]


def original_digest(log):
    digest,attempt,failed=paired_chain(log)
    if (attempt,failed)!=(3,2) or digest!='sha256:ad48915d171fea07b06cd7550535535b3be6e4887d57d9e1e2a363b06415cdf2':raise ValueError('original_chain_incomplete_or_changed')
    return digest


def main():
    try:
        run=os.environ.get('RELEASE_RUN_ID','')
        if run!='48057630323':raise ValueError('fixed_release_run_required')
        metadata=json.loads(api('runs/'+run))
        if any(metadata.get(k)!=v for k,v in {'head_sha':SOURCE,'event':'push','status':'completed','conclusion':'success','run_attempt':1,'path':'.github/workflows/release-wheel.yml','head_branch':'v0.1.190'}.items()):raise ValueError('release_identity_mismatch')
        if type(metadata.get('run_attempt')) is not int:raise ValueError('release_attempt_invalid')
        jobs=json.loads(api('runs/'+run+'/attempts/1/jobs?per_page=100'))
        matches=[job for job in jobs.get('jobs',[]) if job.get('name')=='deploy-tencent / deploy' and job.get('conclusion')=='success']
        if len(matches)!=1 or type(matches[0].get('id')) is not int:raise ValueError('release_job_ambiguous')
        job=matches[0]
        fixed={'id':147450092828,'run_id':48057630323,'run_attempt':1,'head_sha':SOURCE,'status':'completed','conclusion':'success','run_url':'https://api.github.com/repos/'+REPO+'/actions/runs/'+run,'html_url':'https://github.com/'+REPO+'/actions/runs/'+run+'/job/147450092828'}
        if any(job.get(k)!=v for k,v in fixed.items()) or any(type(job.get(k)) is not int for k in ('id','run_id','run_attempt')):raise ValueError('original_job_identity_mismatch')
        log=api('jobs/147450092828/logs')
        digest=original_digest(log)
        print(json.dumps({'release_run_id':run,'source_sha':SOURCE,'digest':digest}))
        return 0
    except Exception:
        print('fixed_release_receipt_unavailable',file=sys.stderr)
        return 1


if __name__=='__main__':raise SystemExit(main())
