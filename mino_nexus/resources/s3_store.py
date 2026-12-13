"""Small SigV4 client for S3-compatible artifact stores."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import os
import re
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import BinaryIO
from urllib.parse import quote, urlsplit

_ALGORITHM = "AWS4-HMAC-SHA256"
_EMPTY_HASH = hashlib.sha256(b"").hexdigest()
_CHUNK = 64 * 1024


def _env(name: str, default: str = "") -> str:
    return os.environ.get("MINO_S3_" + name, default).strip()


def is_configured() -> bool:
    return all(_env(name) for name in ("ENDPOINT", "BUCKET", "ACCESS_KEY", "SECRET_KEY"))


def _safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._ -]", "_", value).strip(". ") or "artifact"


def object_key(run_id: str, artifact_id: str, name: str) -> str:
    prefix = _env("PREFIX", "fabric-artifacts").strip("/")
    parts = [_safe_name(value) for value in (run_id, artifact_id, name)]
    return "/".join(([prefix] if prefix else []) + parts)


def content_disposition(filename: str, inline: bool) -> str:
    mode = "inline" if inline else "attachment"
    return f'{mode}; filename="{_safe_name(filename)}"'


def _query(params: dict) -> str:
    pairs = sorted((quote(k, safe=""), quote(v, safe="")) for k, v in params.items())
    return "&".join(f"{k}={v}" for k, v in pairs)


def _signed_request(method, key, payload_hash, *, params=None, ttl_seconds=None):
    if not is_configured():
        raise RuntimeError("S3 storage is not configured")
    endpoint = urlsplit(_env("ENDPOINT"))
    if (endpoint.scheme not in ("http", "https") or not endpoint.hostname
            or endpoint.username is not None or endpoint.query or endpoint.fragment):
        raise RuntimeError("Invalid S3 endpoint")
    host = endpoint.netloc.lower()
    if endpoint.port == (443 if endpoint.scheme == "https" else 80):
        host = host.rsplit(":", 1)[0]
    path = endpoint.path.rstrip("/")
    bucket = _env("BUCKET")
    if _env("PATH_STYLE", "true").lower() in ("false", "0", "no"):
        host = f"{bucket}.{host}"
    else:
        path += "/" + bucket
    uri = quote(path + "/" + key, safe="/")
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    date, region = timestamp[:8], _env("REGION") or "auto"
    scope = f"{date}/{region}/s3/aws4_request"
    credential = _env("ACCESS_KEY") + "/" + scope
    headers = {"host": host}
    query = ""
    if params is None:
        headers.update({"x-amz-content-sha256": payload_hash, "x-amz-date": timestamp})
    else:
        ttl = int(_env("PRESIGN_TTL") or "600") if ttl_seconds is None else ttl_seconds
        if not 1 <= ttl <= 604800:
            raise ValueError("S3 presign TTL must be between 1 and 604800 seconds")
        query = _query({
            **params, "X-Amz-Algorithm": _ALGORITHM, "X-Amz-Credential": credential,
            "X-Amz-Date": timestamp, "X-Amz-Expires": str(ttl), "X-Amz-SignedHeaders": "host",
        })

    names = ";".join(sorted(headers))
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted(headers))
    canonical = "\n".join((method, uri, query, canonical_headers, names, payload_hash))
    to_sign = "\n".join((_ALGORITHM, timestamp, scope, hashlib.sha256(canonical.encode()).hexdigest()))
    signing_key = ("AWS4" + _env("SECRET_KEY")).encode()
    for part in scope.split("/"):
        signing_key = hmac.digest(signing_key, part.encode(), "sha256")
    signature = hmac.new(signing_key, to_sign.encode(), hashlib.sha256).hexdigest()
    if params is None:
        headers["Authorization"] = (
            f"{_ALGORITHM} Credential={credential}, SignedHeaders={names}, Signature={signature}"
        )
    else:
        query += "&X-Amz-Signature=" + signature
    return endpoint._replace(netloc=host, path=uri, query=query), headers


def presign_put(key: str, content_type: str, ttl_seconds: int | None = None) -> dict:
    url, _ = _signed_request("PUT", key, "UNSIGNED-PAYLOAD", params={}, ttl_seconds=ttl_seconds)
    return {"url": url.geturl(), "headers": {"Content-Type": content_type}}


def presign_get(key: str, filename: str, inline: bool = False, ttl_seconds: int | None = None) -> str:
    params = {"response-content-disposition": content_disposition(filename, inline)}
    url, _ = _signed_request("GET", key, "UNSIGNED-PAYLOAD", params=params, ttl_seconds=ttl_seconds)
    return url.geturl()


def _open_connection(parsed, timeout):
    cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    return cls(parsed.hostname, parsed.port, timeout=timeout)


class _ObjectStream(AbstractContextManager):
    def __init__(self, connection, response):
        self.connection = connection
        self.response = response

    def read(self, size=-1):
        return self.response.read(size if size >= 0 else None)

    def close(self):
        try:
            self.response.close()
        finally:
            self.connection.close()

    def __exit__(self, *exc):
        self.close()


def _request(method, key, payload_hash=_EMPTY_HASH, *, stream=None, length=0, mime=""):
    url, headers = _signed_request(method, key, payload_hash)
    connection = _open_connection(url, timeout=60)
    try:
        if stream is not None:
            headers.update({"Content-Length": str(length), "Content-Type": mime})
        connection.request(method, url.path, headers=headers)
        while length > 0:
            chunk = stream.read(min(length, _CHUNK))
            if not chunk:
                raise RuntimeError("Incomplete S3 upload stream")
            connection.send(chunk)
            length -= len(chunk)
        response = connection.getresponse()
        if 200 <= response.status < 300:
            return _ObjectStream(connection, response)
        response.close()
        if response.status == 404 and method != "PUT":
            raise FileNotFoundError(key)
        raise RuntimeError(f"S3 {method} returned HTTP {response.status}")
    except (http.client.HTTPException, OSError) as exc:
        connection.close()
        if isinstance(exc, FileNotFoundError):
            raise
        raise RuntimeError(f"S3 {method} transport error") from exc
    except BaseException:
        connection.close()
        raise


def put_object(key: str, stream: BinaryIO, content_length: int, content_type: str, sha256_hex: str):
    with _request("PUT", key, sha256_hex, stream=stream, length=content_length, mime=content_type):
        pass


def head_object(key: str) -> dict | None:
    try:
        with _request("HEAD", key) as obj:
            headers = obj.response.headers
            return {"content_length": int(headers["Content-Length"]), "etag": headers.get("ETag", "")}
    except FileNotFoundError:
        return None


def open_object(key: str):
    return _request("GET", key)


def delete_object(key: str) -> bool:
    try:
        with _request("DELETE", key):
            return True
    except FileNotFoundError:
        return False
