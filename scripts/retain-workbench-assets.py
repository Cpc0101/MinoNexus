"""Retain superseded fingerprinted Vite assets outside immutable releases."""

import json
import filecmp
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time


FINGERPRINTED = re.compile(r".+-[A-Za-z0-9_-]{8}\.[A-Za-z0-9]+$")
RETENTION_SECONDS = 7 * 24 * 60 * 60


def asset_files(directory, pattern=FINGERPRINTED):
    if directory.is_symlink():
        raise ValueError(f"Unsafe asset directory: {directory}")
    for root, dirs, files in os.walk(directory):
        dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
        for name in files:
            path = Path(root) / name
            if pattern.fullmatch(name) and not path.is_symlink() and path.is_file():
                yield path


def retain(previous_root, compatibility_root):
    source = previous_root / "assets"
    destination = compatibility_root / "assets"
    for directory in (compatibility_root, destination):
        if directory.is_symlink():
            raise ValueError(f"Unsafe compatibility directory: {directory}")
        directory.mkdir(exist_ok=True)
        directory.chmod(0o755)
    now = time.time()
    build = previous_root / 'BUILD.json'
    manifest = json.loads(build.read_text()) if build.is_file() else {}
    immutable = manifest.get('immutable_assets')
    if immutable is not None:
        if not isinstance(immutable, list) or any(not isinstance(name, str) or name not in manifest.get('sha256', {}) for name in immutable):
            raise ValueError("Invalid immutable asset manifest")
        immutable = set(immutable)
    for path in asset_files(source):
        if immutable is not None and path.relative_to(previous_root).as_posix() not in immutable:
            continue
        relative = path.relative_to(source)
        parent = destination
        for name in relative.parts[:-1]:
            parent /= name
            if parent.is_symlink():
                raise ValueError(f"Unsafe compatibility directory: {parent}")
            parent.mkdir(exist_ok=True)
            parent.chmod(0o755)
        target = destination / relative
        if target.is_symlink():
            raise ValueError(f"Unsafe compatibility asset: {target}")
        if target.exists():
            if not target.is_file() or not filecmp.cmp(path, target, shallow=False):
                raise ValueError(f"Fingerprint collision: {relative}")
        else:
            fd, temp = tempfile.mkstemp(dir=parent, prefix=".asset-")
            try:
                with os.fdopen(fd, "wb") as output, path.open("rb") as content:
                    shutil.copyfileobj(content, output)
                os.chmod(temp, 0o644)
                os.replace(temp, target)
            finally:
                Path(temp).unlink(missing_ok=True)
        os.utime(target, (now, now))
    # Also age out files admitted by the legacy (8-or-more) suffix heuristic.
    for path in asset_files(destination, re.compile(r".+-[A-Za-z0-9_-]{8,}\.[A-Za-z0-9]+$")):
        if now - path.stat().st_mtime > RETENTION_SECONDS:
            path.unlink()


def prune_releases(directory, current, previous):
    protected = {path.resolve() for path in (current, previous) if path is not None}
    now = time.time()
    for path in directory.iterdir():
        if not re.fullmatch(r"\d+\.\d+\.\d+", path.name) or path.is_symlink() or not path.is_dir() or path.resolve() in protected:
            continue
        build = path / "BUILD.json"
        if not build.is_file() or build.is_symlink() or now - max(path.stat().st_mtime, build.stat().st_mtime) <= RETENTION_SECONDS:
            continue
        payload = json.loads(build.read_text())
        commit = payload.get("source_commit", "")
        if (payload.get("version") == path.name and isinstance(commit, str) and re.fullmatch(r'[0-9a-f]{40}', commit)
                and payload.get("build_id") == f"workbench-{path.name}-{commit}"):
            shutil.rmtree(path)


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--prune":
            releases, current = map(Path, sys.argv[2:4])
            previous = Path(sys.argv[4]) if sys.argv[4] else None
            prune_releases(releases, current, previous)
        else:
            retain(*map(Path, sys.argv[1:]))
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from None
