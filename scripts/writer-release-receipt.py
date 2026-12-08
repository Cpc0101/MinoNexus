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


def main():
    try:
        run=os.environ.get('RELEASE_RUN_ID','')
        if not re.fullmatch('[1-9][0-9]{0,19}',run):raise ValueError('invalid_release_run')
        metadata=json.loads(api('runs/'+run))
        if any(metadata.get(k)!=v for k,v in {'head_sha':SOURCE,'event':'push','status':'completed','conclusion':'success','run_attempt':1,'path':'.github/workflows/release-wheel.yml','head_branch':'v0.1.190'}.items()):raise ValueError('release_identity_mismatch')
        if type(metadata.get('run_attempt')) is not int:raise ValueError('release_attempt_invalid')
        jobs=json.loads(api('runs/'+run+'/jobs?per_page=100'))
        matches=[job for job in jobs.get('jobs',[]) if job.get('name')=='deploy-tencent / deploy' and job.get('conclusion')=='success']
        if len(matches)!=1 or type(matches[0].get('id')) is not int:raise ValueError('release_job_ambiguous')
        log=api('jobs/'+str(matches[0]['id'])+'/logs')
        digests=[];healthy=False
        for line in log.splitlines():
            line=re.sub(r'\x1b\[[0-9;]*m','',line)
            match=re.fullmatch(r'\d{4}-\d\d-\d\dT[^ ]+ Digest: (sha256:[a-f0-9]{64})',line)
            if match:digests.append(match[1])
            healthy |= bool(re.fullmatch(r'\d{4}-\d\d-\d\dT[^ ]+ Production Nexus is healthy at version 0\.1\.190',line))
        if len(digests)!=1 or not healthy:raise ValueError('exact_deployment_digest_missing')
        print(json.dumps({'release_run_id':run,'source_sha':SOURCE,'digest':digests[0]}))
        return 0
    except Exception:
        print('fixed_release_receipt_unavailable',file=sys.stderr)
        return 1


if __name__=='__main__':raise SystemExit(main())
