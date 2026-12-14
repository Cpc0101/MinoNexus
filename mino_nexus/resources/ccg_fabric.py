from __future__ import annotations

import base64
import json
import os
import time
import uuid
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from mino_nexus.core.tls import ssl_context as _ssl_context

_NONCE_SIZE = 12
_E2EE_KEY_SIZE = 32
_REQUEST_TIMEOUT_S = 20


class FabricError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _file_env() -> dict[str, str]:
    path = os.environ.get("CCG_FABRIC_ENV_FILE", "").strip()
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
                if key.startswith("CCG_FABRIC_"):
                    result[key] = value.strip()
    except OSError:
        return {}
    return result


def _env(name: str, default: str = "") -> str:
    full = "CCG_FABRIC_" + name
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


def is_configured() -> bool:
    return bool(_env("URL"))


def is_e2ee_configured() -> bool:
    return bool(_env("E2EE_DEVICE_ID") and _env("E2EE_KEY"))


def _decode_e2ee_key(raw_key: str) -> bytes:
    cleaned = raw_key.strip()
    padded = cleaned + "=" * (-len(cleaned) % 4)
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            key = decoder(padded)
            if len(key) == _E2EE_KEY_SIZE:
                return key
        except ValueError:
            continue
    raise FabricError(503, "fabric_e2ee_key_invalid", "CCG_FABRIC_E2EE_KEY must decode to 32 bytes")


def _raise_http_error(status: int, raw: bytes, token: str) -> None:
    try:
        error = json.loads(raw) if raw else {}
    except ValueError:
        error = {}
    if not isinstance(error, dict):
        error = {}
    for key in ("error", "detail"):
        nested = error.get(key)
        if isinstance(nested, dict):
            error = {**error, **nested}
    code = error.get("code") or error.get("error")
    message = error.get("message") or error.get("detail") or error.get("error")
    code = code if isinstance(code, str) else "fabric_http_error"
    message = message if isinstance(message, str) else f"Fabric returned HTTP {status}"
    if token:
        code, message = (value.replace(token, "[redacted]") for value in (code, message))
    raise FabricError(status, code, message)


def _send_e2ee_rpc(base: str, scheme: str, method: str, inner_path: str, headers: dict[str, str], body: bytes | None, token: str) -> bytes:
    device_id = _env("E2EE_DEVICE_ID")
    key_bytes = _decode_e2ee_key(_env("E2EE_KEY"))
    aesgcm = AESGCM(key_bytes)
    inner_req: dict[str, object] = {
        "m": method,
        "p": inner_path,
        "h": headers,
        "ts": int(time.time() * 1000),
        "id": uuid.uuid4().hex,
    }
    if body is not None:
        inner_req["b"] = base64.b64encode(body).decode("ascii")
    plain = json.dumps(inner_req, separators=(",", ":")).encode("utf-8")
    nonce = os.urandom(_NONCE_SIZE)
    c2s_aad = f"mgy-e2ee-v1:{device_id}:c2s".encode("utf-8")
    frame = nonce + aesgcm.encrypt(nonce, plain, c2s_aad)

    rpc_headers = {
        "Content-Type": "application/octet-stream",
        "Accept": "application/octet-stream",
        "X-Mgy-E2EE-Device": device_id,
    }
    request = Request(f"{base}/api/v1/e2ee/rpc", data=frame, headers=rpc_headers, method="POST")
    handlers = [_NoRedirects()]
    if scheme == "https":
        handlers.append(HTTPSHandler(context=_ssl_context()))
    try:
        with build_opener(*handlers).open(request, timeout=_REQUEST_TIMEOUT_S) as response:
            enc_resp = response.read()
    except HTTPError as exc:
        with exc:
            err_raw = exc.read()
        _raise_http_error(exc.code, err_raw, token)
    except (OSError, HTTPException) as exc:
        raise FabricError(502, "fabric_unreachable", "Could not reach CCG Fabric") from exc

    if len(enc_resp) < _NONCE_SIZE + 16:
        raise FabricError(502, "fabric_e2ee_invalid", "Fabric E2EE response frame too short")
    s2c_aad = f"mgy-e2ee-v1:{device_id}:s2c".encode("utf-8")
    try:
        resp_plain = aesgcm.decrypt(enc_resp[:_NONCE_SIZE], enc_resp[_NONCE_SIZE:], s2c_aad)
    except InvalidTag as exc:
        raise FabricError(502, "fabric_e2ee_decrypt_failed", "Could not decrypt CCG Fabric E2EE response") from exc

    try:
        envelope = json.loads(resp_plain)
    except ValueError as exc:
        raise FabricError(502, "fabric_invalid_response", "Fabric E2EE envelope returned invalid JSON") from exc
    if not isinstance(envelope, dict) or not isinstance(envelope.get("s"), int):
        raise FabricError(502, "fabric_invalid_response", "Fabric E2EE envelope missing status")
    inner_status = int(envelope["s"])
    body_b64 = envelope.get("b") or ""
    try:
        inner_body = base64.b64decode(body_b64) if body_b64 else b""
    except ValueError as exc:
        raise FabricError(502, "fabric_invalid_response", "Fabric E2EE envelope returned invalid base64 body") from exc
    if inner_status >= 400:
        _raise_http_error(inner_status, inner_body, token)
    return inner_body


def _request(method: str, path: str, payload: dict | None = None):
    base = _env("URL").rstrip("/")
    if not base:
        raise FabricError(503, "fabric_disabled", "CCG Fabric is not configured")
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    token = _env("TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(payload).encode() if payload is not None else None
    try:
        parsed = urlsplit(base)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.query or parsed.fragment):
            raise ValueError
    except ValueError:
        raise FabricError(503, "fabric_url_invalid", "CCG_FABRIC_URL is invalid") from None

    inner_path = f"/api/v1/fabric{path}"
    if is_e2ee_configured():
        raw = _send_e2ee_rpc(base, parsed.scheme, method, inner_path, headers, body, token)
    else:
        request = Request(f"{base}{inner_path}", data=body, headers=headers, method=method)
        try:
            handlers = [_NoRedirects()]
            if parsed.scheme == "https":
                handlers.append(HTTPSHandler(context=_ssl_context()))
            with build_opener(*handlers).open(request, timeout=_REQUEST_TIMEOUT_S) as response:
                raw = response.read()
        except HTTPError as exc:
            with exc:
                err_raw = exc.read()
            _raise_http_error(exc.code, err_raw, token)
        except (OSError, HTTPException) as exc:
            raise FabricError(502, "fabric_unreachable", "Could not reach CCG Fabric") from exc

    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise FabricError(502, "fabric_invalid_response", "Fabric returned invalid JSON") from exc


def list_devices() -> list:
    response = _request("GET", "/devices")
    devices = response.get("devices") if isinstance(response, dict) else response
    if not isinstance(devices, list):
        raise FabricError(502, "fabric_invalid_response", "Fabric response is missing devices")
    return devices


def acquire_lease(device_id, owner, ttl_seconds, client_request_id):
    return _request("POST", "/leases", {
        "device_id": device_id, "owner": owner, "ttl_seconds": ttl_seconds,
        "client_request_id": client_request_id,
    })


def renew_lease(lease_id, ttl_seconds):
    return _request("POST", f"/leases/{quote(lease_id, safe='')}/renew", {
        "ttl_seconds": ttl_seconds,
    })


def release_lease(lease_id):
    return _request("DELETE", f"/leases/{quote(lease_id, safe='')}")


def start_job(lease_id, client_request_id, env, timeout_seconds, *, template=None, params=None, argv=None):
    body = {"lease_id": lease_id, "client_request_id": client_request_id,
            "env": env, "timeout_seconds": timeout_seconds}
    if template:
        body.update(template=template, params=params or {})
    if argv:
        body["argv"] = argv
    return _request("POST", "/jobs", body)


def get_job(job_id):
    return _request("GET", f"/jobs/{quote(job_id, safe='')}")


def cancel_job(job_id):
    return _request("POST", f"/jobs/{quote(job_id, safe='')}/cancel")
