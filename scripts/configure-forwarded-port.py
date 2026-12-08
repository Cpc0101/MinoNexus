"""Preserve live virtual hosts while forwarding the accepted TLS port."""
import datetime
import pathlib
import re
import shutil
import subprocess


def updated(text):
    host = re.compile(r'(?m)^\s*server_name\s+[^;]*\bnexus\.minocc\.top\b[^;]*;')
    if not host.search(text):
        return text
    pattern = re.compile(r'(?m)^(?P<indent>[ \t]*)proxy_set_header\s+X-Forwarded-Proto\s+https;[ \t]*$')
    # Existing port directives are normalized rather than duplicated.
    text = re.sub(r'(?m)^[ \t]*proxy_set_header\s+X-Forwarded-Port\s+[^;]+;[ \t]*\n?', '', text)
    result, count = pattern.subn(lambda m: m.group(0) + '\n' + m['indent'] +
                                'proxy_set_header X-Forwarded-Port $server_port;', text)
    if not count:
        raise ValueError('Nexus HTTPS proxy header anchor missing')
    return result


def main():
    output = subprocess.run(['nginx', '-T'], check=True, capture_output=True, text=True).stdout
    paths = {pathlib.Path(p).resolve() for p in re.findall(r'^# configuration file (.+):$', output, re.M)}
    changes = [(p, updated(p.read_text())) for p in paths if p.is_file()]
    changes = [(p, value) for p, value in changes if value != p.read_text()]
    if not any('server_name nexus.minocc.top;' in p.read_text() for p in paths if p.is_file()):
        raise ValueError('Nexus virtual host not found')
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    backups = []
    try:
        for path, value in changes:
            backup = path.with_name(path.name + '.mino-backup-' + stamp)
            shutil.copy2(path, backup)
            backups.append((path, backup))
            path.write_text(value)
        subprocess.run(['nginx', '-t'], check=True)
        if changes:
            subprocess.run(['systemctl', 'reload', 'nginx'], check=True)
    except BaseException:
        for path, backup in backups:
            shutil.copy2(backup, path)
        subprocess.run(['nginx', '-t'], check=True)
        subprocess.run(['systemctl', 'reload', 'nginx'], check=True)
        raise
    print('Updated Nexus forwarded-port configuration files:', len(changes))


if __name__ == '__main__':
    main()
