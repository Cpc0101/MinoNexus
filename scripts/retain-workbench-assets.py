"""Retain superseded fingerprinted Vite assets outside immutable releases."""

import filecmp
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time


FINGERPRINTED = re.compile(r".+-[A-Za-z0-9_-]{8,}\.[A-Za-z0-9]+$")
RETENTION_SECONDS = 7 * 24 * 60 * 60


def asset_files(directory):
    if directory.is_symlink():
        raise ValueError(f"Unsafe asset directory: {directory}")
    for root, dirs, files in os.walk(directory):
        dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
        for name in files:
            path = Path(root) / name
            if FINGERPRINTED.fullmatch(name) and not path.is_symlink() and path.is_file():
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
    for path in asset_files(source):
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
    for path in asset_files(destination):
        if now - path.stat().st_mtime > RETENTION_SECONDS:
            path.unlink()


if __name__ == "__main__":
    try:
        retain(*map(Path, sys.argv[1:]))
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from None
