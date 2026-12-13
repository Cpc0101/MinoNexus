"""Small SigV4 client for S3-compatible artifact stores."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import os
import re
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from html import unescape
from typing import BinaryIO
from urllib.parse import quote, urlsplit

from mino_nexus.core.tls import ssl_context as _ssl_context

UTC = timezone.utc

_ALGORITHM = "AWS4-HMAC-SHA256"
_EMPTY_HASH = hashlib.sha256(b"").hexdigest()
_CHUNK = 64 * 1024


def _file_env() -> dict[str, str]:
    path = os.environ.get("MINO_S3_ENV_FILE", "").strip()
    if not path:
        return {}
    result: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as stream:
            for raw in stream:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip().removeprefix("export ").strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                if key.startswith("MINO_S3_"):
                    result[key] = value.strip()
    except OSError:
        return {}
    return result


def _env(name: str, default: str = "") -> str:
    full = "MINO_S3_" + name
    if full in os.environ:
        direct = os.environ[full].strip()
        if direct:
            return direct
    file_vals = _file_env()
    if full in file_vals:
        return file_vals[full]
    if full in os.environ:
        return ""
    return default


def _secret_key() -> str:
    direct = _env("SECRET_KEY")
    if direct:
        return direct
    key_file = _env("SECRET_KEY_FILE")
    if key_file:
        try:
            return open(key_file, encoding="utf-8").read().strip()
        except OSError:
            return ""
    return ""


def is_configured() -> bool:
    return bool(_env("ENDPOINT") and _env("BUCKET") and _env("ACCESS_KEY") and _secret_key())


def allow_direct_client_access() -> bool:
    return _env("ALLOW_DIRECT_ACCESS", "false").lower() in ("true", "1", "yes")


def _is_tencent_cos(hostname: str) -> bool:
    lower = hostname.lower()
    return lower.endswith(".myqcloud.com") or lower.endswith(".tencentcos.cn")


def _resolved_region(hostname: str) -> str:
    explicit = _env("REGION")
    if explicit:
        return explicit
    match = re.search(r"(?:^|\.)cos\.([a-z0-9-]+)\.(?:myqcloud\.com|tencentcos\.cn)$", hostname.lower())
    return match.group(1) if match else "auto"


def _use_path_style(hostname: str) -> bool:
    explicit = _env("PATH_STYLE")
    if explicit:
        return explicit.lower() not in ("false", "0", "no")
    # Tencent Cloud COS buckets created after 2024 require virtual-hosted style.
    return not _is_tencent_cos(hostname)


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
    if not _use_path_style(endpoint.hostname):
        if not host.startswith(f"{bucket.lower()}."):
            host = f"{bucket}.{host}"
    else:
        path += "/" + bucket
    uri = quote(path + "/" + key, safe="/")
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    date, region = timestamp[:8], _resolved_region(endpoint.hostname)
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
    signing_key = ("AWS4" + _secret_key()).encode()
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
    if parsed.scheme == "https":
        return http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=timeout, context=_ssl_context())
    return http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)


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
        with response:
            body = response.read(2048).decode("utf-8", errors="replace")
        if response.status == 404 and method != "PUT":
            raise FileNotFoundError(key)
        fields = []
        for tag in ("Code", "Message"):
            match = re.search(fr"<{tag}>(.*?)</{tag}>", body, re.DOTALL)
            if match:
                fields.append(unescape(match[1]).strip())
        detail = ": ".join(fields) or unescape(body).strip()
        for credential in sorted((_secret_key(), _env("ACCESS_KEY")), key=len, reverse=True):
            if credential:
                detail = detail.replace(credential, "[redacted]")
        suffix = f" ({' '.join(detail.split())})" if detail else ""
        raise RuntimeError(f"S3 {method} returned HTTP {response.status}{suffix}")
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


def verify_connectivity() -> dict:
    """Round-trip PUT -> HEAD -> GET -> DELETE probe against the configured bucket."""
    import io
    import ipaddress
    import socket
    import time
    from uuid import uuid4

    if not is_configured():
        raise RuntimeError("S3 storage is not configured")
    endpoint = urlsplit(_env("ENDPOINT"))
    target_host = (endpoint.hostname or "").lower()
    bucket = _env("BUCKET")
    path_style = _use_path_style(target_host)
    if not path_style and not target_host.startswith(f"{bucket.lower()}."):
        target_host = f"{bucket}.{target_host}"
    resolved_ip = ""
    intranet = False
    try:
        resolved_ip = socket.getaddrinfo(target_host, None, type=socket.SOCK_STREAM)[0][4][0]
        addr = ipaddress.ip_address(resolved_ip)
        intranet = bool(addr.is_private or addr.is_link_local or addr.is_loopback)
    except (OSError, ValueError):
        pass
    key = object_key("_healthcheck", uuid4().hex, "probe.txt")
    payload = f"mino-cos-probe:{uuid4().hex}".encode()
    digest = hashlib.sha256(payload).hexdigest()
    started = time.monotonic()
    try:
        put_object(key, io.BytesIO(payload), len(payload), "text/plain", digest)
        head = head_object(key)
        if not head or head.get("content_length") != len(payload):
            raise RuntimeError("S3 HEAD size mismatch after PUT")
        with open_object(key) as stream:
            body = stream.read()
        if body != payload:
            raise RuntimeError("S3 GET body mismatch after PUT")
    finally:
        try:
            delete_object(key)
        except Exception:
            pass
    return {
        "backend": "s3",
        "relay_mode": "direct" if allow_direct_client_access() else "server_proxy",
        "bucket": bucket,
        "region": _resolved_region(endpoint.hostname or ""),
        "endpoint": _env("ENDPOINT"),
        "resolved_host": target_host,
        "resolved_ip": resolved_ip,
        "intranet": intranet,
        "path_style": path_style,
        "prefix": _env("PREFIX", "fabric-artifacts").strip("/"),
        "latency_ms": round((time.monotonic() - started) * 1000, 1),
    }
