"""Offline fixed-window projection, workflow isolation and fake-SSH regression."""
from contextlib import redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location('stall_projection', ROOT / 'scripts/mcp-stall-report.py')
report = module_from_spec(spec)
spec.loader.exec_module(report)
STAMP = '2026-12-08T10:12:00.123456789Z'
SECRET = 'ADVERSARIAL_PRIVATE_CONTENT_DO_NOT_PRINT'
run, session = next(iter(report.SESSIONS.items()))
rejection = f'12-08 18:12:00.123  10  20 W ScriptCallback: callback=case.account node={report.NODE} run={run} session={session} rejected=resource_account_missing'
stack = 'callback_worker_stack thread=asyncio_2 stack=/usr/local/lib/python3.12/threading.py:1030:run > /app/mino_nexus/loop/script_callback.py:100:_require'


def filtered(lines):
    out = []
    summary = report.filter_stream(io.BytesIO(('\n'.join(lines)+'\n').encode()), out.append)
    assert SECRET not in json.dumps([out, summary])
    return out, summary


def check_projection():
    out, summary = filtered([f'{STAMP} {rejection}',
        f'{STAMP} {rejection} password={SECRET} body={SECRET}',
        f'{STAMP} {stack} > /private/{SECRET}/fake.py:1:{SECRET}',
        f'{STAMP} worker_deadline pool=mcp-tools call={"a"*32} operation={SECRET} elapsed=1.25 stack=/usr/local/lib/python3.12/site-packages/sqlalchemy/engine/default.py:951:do_execute',
        f'{STAMP} database is locked SQL {SECRET}', f'{STAMP} callback timeout params={SECRET}'])
    assert [r['type'] for r in out] == ['callback_rejection', 'callback_worker_stack', 'worker_deadline']
    assert out[1]['locations'] == ['threading.py:1030:run','mino_nexus/loop/script_callback.py:100:_require']
    assert out[2]['pool'] == 'mcp-tools'
    assert summary['classification_counts'] == {'database_locked':1,'timeout':2}
    assert summary['unrecognized_or_capped_locations'] == 1
    for stamp in ['2026-12-08T10:11:39Z', report.END, '2026-12-08T10:13:01Z', 'invalid']:
        assert filtered([f'{stamp} {rejection}'])[0] == []
    assert filtered([f'{report.START} {rejection}'])[0]
    assert report.utc('2026-12-08T10:11:40.000000000Z') == report.utc(report.START)
    assert report.utc('2026-12-08T10:12:59.999999999Z') < report.utc(report.END)
    for bad in ['2026-02-30T08:05:00Z', '2026-12-08T24:05:00Z', '2026-12-08T08:05:60Z',
                '2026-12-08T08:05:00.1234567890Z', '2026-12-08T08:05:00.Z', '2026-12-08T08:05:00+00:00']:
        out, summary = filtered([f'{bad} {rejection}'])
        assert not out and summary['invalid_timestamp_lines'] == 1 and summary['status'] == 'incomplete'
    out, summary = filtered([f'{STAMP} {rejection}', f'bad {rejection}'])
    assert len(out) == 1 and summary['invalid_timestamp_lines'] == 1 and summary['status'] == 'incomplete'
    out, summary = filtered([f'2026-12-08T09:00:00Z {rejection}'])
    assert not out and summary['window_observation'] == 'not_observed' and summary['status'] == 'incomplete'
    quoted = [f'12-08 18:12:00.123  10  20 W OtherLogger: {rejection}',
              f'12-08 18:12:00.123  10  20 W OtherLogger: {stack}',
              'prefix ' + stack, stack + ' trailing body', rejection + ' trailing body',
              f'WARNING:other.logger:{stack}']
    for bad in quoted:
        assert not filtered([f'{STAMP} {bad}'])[0]
    assert filtered([f'{STAMP} WARNING:mino_nexus.core.bounded_workers:{stack}'])[0]
    for bad in [rejection.replace(report.NODE, 'foreign-node'), rejection.replace(run, 'foreign-run'),
                rejection.replace(session, 'foreign-session'), rejection.replace('ScriptCallback:', 'OtherScriptCallback:'),
                rejection+' rejected='+SECRET]:
        assert filtered([f'{STAMP} {bad}'])[0] == []
    out, _ = filtered([f'{STAMP} {rejection.replace("resource_account_missing", SECRET)}'])
    assert out[0]['rejected'] == 'unrecognized_code_omitted'
    assert filtered([f'{STAMP} callback_worker_stack thread={SECRET} stack={SECRET}'])[0] == []
    assert filtered([f'{STAMP} {SECRET}'])[1]['projection_status'] == 'no_match'
    frames = ' > '.join(f'/app/mino_nexus/loop/script_callback.py:{i}:_require' for i in range(1,11))
    out, summary = filtered([f'{STAMP} callback_worker_stack thread=asyncio_1 stack={frames}'])
    assert len(out[0]['locations']) == 3
    assert out[0]['locations'][-1].endswith(':10:_require') and summary['unrecognized_or_capped_locations'] == 7
    with patch.object(report, 'MAX_RECORDS', 2):
        out, summary = filtered([f'{STAMP} {rejection}'] * 5)
        assert len(out) == 2 and summary['truncated_or_tail_may_be_incomplete']
    with patch.object(report, 'MAX_LOG_LINES', 3):
        assert filtered([f'{STAMP} {rejection}'] * 3)[1]['truncated_or_tail_may_be_incomplete']
    with patch.object(report, 'MAX_INPUT_BYTES', 20):
        assert filtered([f'{STAMP} {rejection}'])[1]['truncated_or_tail_may_be_incomplete']
    with patch.object(report, 'MAX_LINE_BYTES', 64):
        out, summary = filtered([f'{STAMP} '+SECRET*20])
        assert not out and summary['truncated_or_tail_may_be_incomplete']
    class Counting(io.BytesIO):
        consumed = 0
        def readline(self, limit=-1):
            assert 0 < limit <= report.MAX_INPUT_BYTES - self.consumed
            value = super().readline(limit)
            self.consumed += len(value)
            return value
    for value in [b'x'*300, (f'{STAMP} {rejection}\n'*5).encode()]:
        with patch.object(report, 'MAX_INPUT_BYTES', 128), patch.object(report, 'MAX_LINE_BYTES', 32):
            stream = Counting(value); summary = report.filter_stream(stream, lambda row: None)
            assert stream.consumed <= 128 and summary['scanned_bytes'] == stream.consumed
            assert summary['status'] == 'incomplete'
    print('PASS V2: actual event envelopes, nine-digit UTC/calendar boundaries, invalid/mixed timestamp accounting, unknown history and exact byte caps')


def check_main():
    metadata = [dict(id='a'*64, image='registry.invalid/mino/nexus:0.1.188', status='running',health='healthy',started_at='2026-12-08T08:00:00.123456789Z',restarts=0),
                dict(name=report.CONTAINER,cpu='83.21%',memory='409.6MiB / 3.631GiB',tasks='17')]
    for log, code, expected in [(rejection,0,4),(SECRET,0,4),(rejection,124,2)]:
        commands=[]
        def run_command(args, **kwargs):
            commands.append(args)
            row=metadata[0 if args[1]=='inspect' else 1]
            return SimpleNamespace(stdout=json.dumps(row).encode())
        class Process:
            stdout=io.BytesIO(f'{STAMP} {log}\n'.encode())
            def wait(self,timeout): assert timeout==5;return code
        def popen(args,**kwargs):
            commands.append(args)
            assert args==['timeout','60s','docker','logs','--timestamps','--since',report.START,'--until',report.END,'--tail',str(report.MAX_LOG_LINES),report.CONTAINER]
            return Process()
        out=io.StringIO()
        with patch.object(report.subprocess,'run',side_effect=run_command),patch.object(report.subprocess,'Popen',side_effect=popen),patch.object(report.sys,'argv',['-']),redirect_stdout(out):
            assert report.main()==expected
        assert SECRET not in out.getvalue()
        assert len(commands)==3 and [c[1] for c in commands[:2]]==['inspect','stats']
        assert all(c[-1]==report.CONTAINER for c in commands)
        assert not any(x in {'exec','restart','pull','kill'} for c in commands for x in c)
    with patch.object(report.subprocess,'run',side_effect=RuntimeError(SECRET)),patch.object(report.subprocess,'Popen') as logs,patch.object(report.sys,'argv',['-']),redirect_stdout(io.StringIO()) as out:
        assert report.main()==2 and logs.call_count==0 and SECRET not in out.getvalue()
    print('PASS: exact read-only Docker allowlist; no-match/source failure nonzero; failures never fallback')


def check_runner():
    with tempfile.TemporaryDirectory(prefix='stall-report-runner-') as tmp:
        base=Path(tmp);home=base/'home';(home/'.ssh').mkdir(parents=True);bin=base/'bin';bin.mkdir()
        (bin/'ssh-keygen').write_text('#!/bin/bash\nprintf "256 %s fixture\\n" "$MOCK_FINGERPRINT"\n')
        (bin/'ssh').write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$MOCK_ARGS"\ncat > "$MOCK_CODE"\nexit "$MOCK_EXIT"\n')
        for f in bin.iterdir():f.chmod(0o700)
        env={**os.environ,'HOME':str(home),'PATH':str(bin)+':'+os.environ['PATH'],'TASK':'report','TENCENT_HOST':'fixture.invalid','TENCENT_USER':'fixture','HOST_FINGERPRINT':'SHA256:fixture','MOCK_FINGERPRINT':'SHA256:fixture','GITHUB_SHA':'a'*40,'MOCK_ARGS':str(base/'args'),'MOCK_CODE':str(base/'code'),'MOCK_EXIT':'0'}
        for failure in ['none','ssh','fingerprint','host','empty_user','wrong_mode','hash_fail','hash_invalid']:
            key=home/'.ssh/maintenance';known=home/'.ssh/known_hosts';key.write_text(SECRET);known.write_text('fixture')
            (base/'args').unlink(missing_ok=True);(base/'code').unlink(missing_ok=True)
            current=dict(env)
            (bin/'sha256sum').unlink(missing_ok=True)
            if failure in {'hash_fail','hash_invalid'}:
                (bin/'sha256sum').write_text('#!/bin/bash\nprintf "%s\\n" "' + ('a'*64 if failure=='hash_fail' else 'invalid') + '"\nexit ' + ('9' if failure=='hash_fail' else '0') + '\n')
                (bin/'sha256sum').chmod(0o700)
            if failure=='ssh':current['MOCK_EXIT']='19'
            if failure=='fingerprint':current['MOCK_FINGERPRINT']='SHA256:mismatch'
            if failure=='host':current['TENCENT_HOST']='fixture.invalid;'+SECRET
            if failure=='empty_user':current['TENCENT_USER']=''
            if failure=='wrong_mode':current['TASK']='restart-nexus'
            p=subprocess.run(['bash',str(ROOT/'scripts/run-mcp-stall-report.sh')],env=current,capture_output=True,text=True)
            assert (p.returncode==0)==(failure=='none'), (failure,p.returncode,p.stderr.replace(SECRET,'[fixture-redacted]'))
            assert not key.exists() and not known.exists()
            assert SECRET not in p.stdout+p.stderr
            if failure in {'none','ssh'}:
                args=(base/'args').read_text();assert 'IdentitiesOnly=yes' in args and 'StrictHostKeyChecking=yes' in args
                assert args.endswith('fixture@fixture.invalid\npython3 -B -u -\n')
                assert (base/'code').read_bytes()==(ROOT/'scripts/mcp-stall-report.py').read_bytes()
            else:assert not (base/'args').exists()
    print('PASS V2: fake SSH only, identity/pin guards, failing/invalid hash stops before SSH, all tested exits clean own credentials')


def check_workflow():
    import yaml
    current=(ROOT/'.github/workflows/mcp-stall-maintenance.yml').read_text()
    old=subprocess.check_output(['git','show','d87ac5a1fcca4b9bd6f0818f8b8cf4deacc77b30:.github/workflows/mcp-stall-maintenance.yml'],cwd=ROOT,text=True)
    a=yaml.load(current,Loader=yaml.BaseLoader);b=yaml.load(old,Loader=yaml.BaseLoader)
    for key in ['on','permissions','concurrency']:assert a[key]==b[key]
    steps=a['jobs']['maintenance']['steps'];oldsteps=b['jobs']['maintenance']['steps']
    assert steps[-1]==oldsteps[-1] and steps[-1]['if']=="inputs.task == 'restart-nexus'"
    changed=[s for s in steps if s not in oldsteps]
    for step in changed:
        if 'Configure' not in step['name']:assert "inputs.task == 'report'" in step['if']
    assert current.index('umask 077') < current.index('printf \'%s')
    assert 'urllib' not in current and 'PROFILER' not in current and 'py-spy' not in current and '/var/log/nginx' not in current
    print('PASS: manual events/permissions/concurrency unchanged; restart step byte-semantic unchanged; new steps report-only')


if __name__=='__main__':
    check_projection();check_main();check_runner();check_workflow()


def check_split_locations_and_dictionary():
    import ast
    import builtins
    import sqlalchemy.exc
    import inspect
    import re
    spec = spec_from_file_location('dictionary_generator', ROOT/'tools/generate_stall_projection_dictionary.py')
    generator=module_from_spec(spec);spec.loader.exec_module(generator)
    sample=ast.parse('raise ValueError("credentials")\nraise InternalError("short")\nraise ValueError("ordinary_marker")\nraise ScriptAbort("message_marker",reason_code="specific_denied")\nx={"reason_code":"dict_denied"}\nx="sensitive_arbitrary_token"\nf("sensitive_argument")')
    assert {v for v,_,_ in generator.literals(sample)}=={'specific_denied','dict_denied'}
    claim_sample=ast.parse('deny_claim("resource_busy","account_queue_ahead")')
    assert {v for v,_,_ in generator.literals(claim_sample,'mino_nexus/resources/pool_account_store.py')}=={'resource_busy','account_queue_ahead'}
    assert not list(generator.literals(claim_sample,'unverified_module.py'))
    manifest=json.loads((ROOT/'tools/stall_projection_dictionary_sources.json').read_text())
    assert manifest['source_sha']=='3c41746ba7f08555672cf236d8e9ed164e699d95'
    assert set(manifest['code_sources'])==report.CODES
    assert {'IntegrityError','OperationalError','PermissionError'} <= report.CODES
    for code in ['IntegrityError','OperationalError','PermissionError']:
        out,_=filtered([f'{STAMP} '+rejection.replace('resource_account_missing',code)])
        assert out[0]['rejected']==code
    for code, origins in manifest['code_sources'].items():
        assert origins and re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,119}',code)
        for origin in origins:
            if origin['kind']!='public_exception_class':
                assert origin['file'].startswith('mino_nexus/') and origin['line']>0
                assert re.fullmatch(r'[a-f0-9]{64}',origin['source_sha256'])
            else:
                module=builtins if origin['module']=='builtins' else sqlalchemy.exc
                assert inspect.isclass(getattr(module,code)) and issubclass(getattr(module,code),Exception)
    nexus=[f'/app/mino_nexus/casework/run_store.py:{i}:put' for i in range(1,6)]
    libs=[f'/usr/local/lib/python3.12/site-packages/sqlalchemy/engine/default.py:{i}:do_execute' for i in range(11,18)]
    for frames,expected,omitted in [(nexus+libs,nexus[-3:]+libs[-3:],6),(libs,libs[-3:],4),(nexus,nexus[-3:],2)]:
        out,summary=filtered([f'{STAMP} callback_worker_stack thread=asyncio_1 stack='+ ' > '.join(frames)])
        actual=out[0]['locations']
        assert actual==[x.replace('/app/','').replace('/usr/local/lib/python3.12/site-packages/','') for x in expected]
        assert len(actual)<=6 and summary['unrecognized_or_capped_locations']==omitted
    assert set(manifest['parent_nine_item_audit']) <= report.CODES
    assert {'callback_overloaded','callback_outcome_unknown'} <= report.CODES
    for code in manifest['parent_nine_item_audit']:
        out,_=filtered([f'{STAMP} '+rejection.replace('resource_account_missing',code)])
        assert out[0]['rejected']==code
    for token in ['credentials','short','ordinary_marker','message_marker','sensitive_arbitrary_token','private_token_123',SECRET]:
        out,_=filtered([f'{STAMP} '+rejection.replace('resource_account_missing',token)])
        assert out[0]['rejected']=='unrecognized_code_omitted' and token not in json.dumps(out)
    print('PASS: source-position machine-code dictionary; unknown sensitive tokens hidden; deepest3 Nexus + deepest3 library selectors')


if __name__=='__main__':check_split_locations_and_dictionary()
