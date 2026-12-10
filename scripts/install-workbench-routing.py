"""Migrate the two active TLS vhosts from release templates, then verify the switch."""

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

HOSTS = ("workbench.minocc.top", "nexus.minocc.top")
# Delimiters in strings, escaped tokens and variable expansions are not block boundaries.
TOKEN = re.compile(r"""\s+|\#[^\n]*|(?:\\.|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\$\{[^}]*\}|[^\s#;{}"'\\])+|[;{}]""")
PORT443 = re.compile(r"(?:(?:\*|[0-9.]+|\[[0-9a-fA-F:]+\]):)?443")


def statements(source):
    stack, words = [], []
    pos = 0
    for match in TOKEN.finditer(source):
        if match.start() != pos:
            raise ValueError("Unsupported nginx syntax")
        pos = match.end()
        token = match[0]
        if token.isspace() or token.startswith("#"):
            continue
        if token == "{":
            if not words:
                raise ValueError("Missing nginx block directive")
            stack.append((start, words))
            words = []
        elif token == "}":
            if words or not stack:
                raise ValueError("Unexpected nginx block end")
            begin, args = stack.pop()
            yield len(stack), begin, pos, args, True
        elif token == ";":
            if words:
                yield len(stack), start, pos, words, False
            words = []
        else:
            if not words:
                start = match.start()
            words.append(token)
    if stack or words or pos != len(source):
        raise ValueError("Incomplete nginx configuration")


def locations(block, name):
    return [(a, b, block[a:b]) for depth, a, b, args, nested in statements(block)
            if nested and depth == 1 and (args == ["location", name] or args == ["location", "^~", name])]


def directives(block, name):
    return [(a, b, args[1:]) for depth, a, b, args, nested in statements(block)
            if not nested and depth == 1 and args[0] == name]


def listeners(block):
    return [(a, b, args) for a, b, args in directives(block, "listen")
            if args and PORT443.fullmatch(args[0]) and "quic" not in args]


def render(active, templates):
    changes = {}
    counts = dict.fromkeys(HOSTS, 0)
    for path, original in active.items():
        text = original
        for _, lo, hi, args, nested in reversed(list(statements(original))):
            if not nested or args != ["server"]:
                continue
            block = original[lo:hi]
            if not listeners(block):
                continue
            names = [word for _, _, args in directives(block, "server_name") for word in args]
            hosts = [name for name in HOSTS if name in names]
            if not hosts:
                continue
            if len(hosts) != 1 or names != hosts:
                raise ValueError(f"Refusing shared TLS vhost in {path}")
            host = hosts[0]
            counts[host] += 1
            template = templates[host]
            if not listeners(template) or any("http2" not in args for _, _, args in listeners(template)):
                raise ValueError(f"Release template lacks HTTP/2 for {host}")
            http2 = [args for _, _, args in directives(block, "http2")]
            if http2 not in ([], [["on"]]):
                raise ValueError(f"Conflicting HTTP/2 directive in {path}")
            for a, b, args in reversed(listeners(block)):
                if "ssl" not in args:
                    raise ValueError(f"Non-TLS port 443 in {path}")
                if not http2 and "http2" not in args:
                    block = block[:b-1] + " http2" + block[b-1:]
            if host == HOSTS[1]:
                # This is the public edge. Do not forward a client-supplied XFF chain.
                expected = "proxy_set_header X-Forwarded-For $remote_addr;"
                if expected not in template:
                    raise ValueError("Nexus template lacks edge client address normalization")
                proxy, = locations(block, "/")
                a, b, body = proxy
                if len(directives(body, "proxy_pass")) != 1:
                    raise ValueError(f"Unexpected Nexus proxy in {path}")
                headers = directives(body, "proxy_set_header")
                xff = [(i, j) for i, j, args in headers if args and args[0].strip("\"'").lower() == "x-forwarded-for"]
                if directives(body, "include") or len(xff) > 1 or not headers:
                    # Adding the first local proxy_set_header drops all inherited headers.
                    raise ValueError(f"Cannot safely normalize inherited/included Nexus proxy headers in {path}")
                if xff:
                    i, j = xff[0]
                    body = body[:i] + expected + body[j:]
                else:
                    body = body[:-1] + "    " + expected + "\n    }"
                block = block[:a] + body + block[b:]
            if host == HOSTS[0]:
                if [args for _, _, args in directives(block, "root")] != [["/var/www/mino-workbench"]]:
                    raise ValueError(f"Unexpected Workbench root in {path}")
                for name in ("/assets/", "@workbench_previous_asset"):
                    old = locations(block, name)
                    target, = locations(template, name)
                    if len(old) > 1:
                        raise ValueError(f"Duplicate {name} locations in {path}")
                    if not old:
                        block = block[:-1] + "\n" + target[2] + "\n}"
                    elif name == "/assets/":
                        # Preserve extra security headers or access rules in the existing location.
                        a, b, body = old[0]
                        handlers = directives(body, "try_files")
                        if len(handlers) != 1 or handlers[0][2] not in (["$uri", "=404"], ["$uri", "@workbench_previous_asset"]):
                            raise ValueError(f"Unexpected /assets/ handler in {path}")
                        i, j, _ = handlers[0]
                        body = body[:i] + "try_files $uri @workbench_previous_asset;" + body[j:]
                        block = block[:a] + body + block[b:]
                    elif old[0][2].split() != target[2].split():
                        raise ValueError(f"Conflicting {name} location in {path}")
            text = text[:lo] + block + text[hi:]
        if text != original:
            changes[path] = text
    if any(n != 1 for n in counts.values()):
        raise ValueError(f"Expected exactly one active port 443 vhost per domain: {counts}")
    return changes


def active_sources():
    dump = subprocess.check_output(["nginx", "-T"], text=True)
    active = {}
    for raw in re.findall(r"(?m)^# configuration file (.+):$", dump):
        path = Path(raw).resolve(strict=True)
        text = path.read_text()
        if any(domain in text for domain in HOSTS):
            active[path] = text
    return active


def replace(path, text):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".mino-", delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
            stat = path.stat()
            os.chown(tmp, stat.st_uid, stat.st_gid)
            shutil.copystat(path, tmp)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def serving_workers(master):
    children = Path(f"/proc/{master}/task/{master}/children").read_text().split()
    serving = set()
    for child in children:
        try:
            command = Path(f"/proc/{child}/cmdline").read_bytes().rstrip(b"\x00")
        except FileNotFoundError:
            continue
        if command == b"nginx: worker process":
            serving.add(child)
    return serving


def reload():
    subprocess.run(["nginx", "-t"], check=True)
    master = int(subprocess.check_output(["systemctl", "show", "--property=MainPID", "--value", "nginx"], text=True))
    before = serving_workers(master)
    if not before:
        raise RuntimeError("Could not identify serving nginx workers")
    subprocess.run(["systemctl", "reload", "nginx"], check=True)
    # systemctl reload sends HUP asynchronously. Probing before old workers stop
    # accepting new connections can incorrectly certify a broken candidate.
    for _ in range(200):
        now = serving_workers(master)
        if now and not before.intersection(now):
            return
        time.sleep(.05)
    raise RuntimeError("New nginx worker generation did not take over")


def probe(host, uri, expected=None):
    with tempfile.TemporaryDirectory() as dest:
        body = Path(dest) / "body"
        for attempt in range(8):
            reply = subprocess.run(["curl", "--silent", "--show-error", "--noproxy", "*", "--http2",
                                    "--resolve", f"{host}:443:127.0.0.1", "--max-time", "10",
                                    "--output", str(body), "--write-out", "%{http_code} %{http_version}",
                                    f"https://{host}{uri}"], capture_output=True, text=True)
            if reply.returncode == 0 and reply.stdout == "200 2" and (expected is None or body.read_bytes() == expected):
                return
            if attempt != 7:
                time.sleep(1)
        raise RuntimeError(f"{host}{uri}: expected HTTP/2 200 and matching content, got {reply.stdout} {reply.stderr}")


def install(directory, root):
    templates = {host: (directory / f"mino-{host.split('.')[0]}.conf").read_text() for host in HOSTS}
    active = active_sources()
    changes = render(active, templates)
    restored = []
    try:
        for path, content in changes.items():
            replace(path, content)
            restored.append(path)
        reload()
        probe(HOSTS[0], "/BUILD.json", (root / "BUILD.json").read_bytes())
        probe(HOSTS[1], "/health")
        compat = Path(str(root) + "-compat") / "assets"
        if compat.parent.is_symlink() or compat.is_symlink():
            raise ValueError("Unsafe compat root")
        compat.mkdir(mode=0o755, parents=True, exist_ok=True)
        os.chmod(compat.parent, 0o755)
        os.chmod(compat, 0o755)
        with tempfile.NamedTemporaryFile(dir=compat, prefix="routing-probe-", suffix=".js") as sentinel:
            payload = f'/* {os.urandom(24).hex()} */'.encode()
            sentinel.write(payload)
            sentinel.flush()
            os.fchmod(sentinel.fileno(), 0o644)
            probe(HOSTS[0], "/assets/" + Path(sentinel.name).name, payload)
    except BaseException:
        for path in reversed(restored):
            replace(path, active[path])
        if restored:
            reload()
        raise


if __name__ == "__main__":
    install(Path(sys.argv[1]), Path(sys.argv[2]))
