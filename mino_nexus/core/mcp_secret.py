"""Service-local authentication key for MCP response and session bindings."""
from functools import lru_cache
import hmac
import json
import os
import secrets
import stat

from mino_nexus.core.paths import data_dir
from mino_nexus.core.platform_runtime import file_lock, sync_directory


@lru_cache(maxsize=4)
def _load_key(root):
    directory = root / "secrets"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise RuntimeError("mcp_key_directory_invalid")
    path = directory / "mcp-protocol.key"
    with file_lock(directory / ".mcp-protocol.lock"):
        flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        if not path.exists() and not path.is_symlink():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | flags, 0o600)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(secrets.token_bytes(32))
                    stream.flush()
                    os.fsync(stream.fileno())
                sync_directory(directory)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        if path.is_symlink():
            raise RuntimeError("mcp_key_file_invalid")
        fd = os.open(path, os.O_RDONLY | flags | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and info.st_mode & 0o077):
                raise RuntimeError("mcp_key_file_invalid")
            key = stream.read(33)
        if len(key) != 32:
            raise RuntimeError("mcp_key_file_invalid")
        return key


def field_authenticator():
    key = _load_key(data_dir())

    def authenticate(domain, *fields):
        framed = json.dumps([domain, *fields], ensure_ascii=True, separators=(",", ":")).encode("ascii")
        return hmac.digest(key, framed, "sha256")

    return authenticate
