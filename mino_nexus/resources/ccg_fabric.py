"""Client for the CCG Fabric device, lease and job API."""
from __future__ import annotations

import json
import os
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from mino_nexus.core.tls import ssl_context as _ssl_context


class FabricError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def is_configured() -> bool:
    return bool(os.environ.get("CCG_FABRIC_URL", "").strip())


def _request(method: str, path: str, payload: dict | None = None):
    base = os.environ.get("CCG_FABRIC_URL", "").strip().rstrip("/")
    if not base:
        raise FabricError(503, "fabric_disabled", "CCG Fabric is not configured")
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    token = os.environ.get("CCG_FABRIC_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(payload).encode() if payload is not None else None
    try:
        parsed = urlsplit(base)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.query or parsed.fragment):
            raise ValueError
        request = Request(f"{base}/api/v1/fabric{path}", data=body, headers=headers, method=method)
    except ValueError:
        raise FabricError(503, "fabric_url_invalid", "CCG_FABRIC_URL is invalid") from None

    try:
        handlers = [_NoRedirects()]
        if parsed.scheme == "https":
            handlers.append(HTTPSHandler(context=_ssl_context()))
        with build_opener(*handlers).open(request, timeout=10) as response:
            raw = response.read()
    except HTTPError as exc:
        with exc:
            try:
                error = json.load(exc)
            except (ValueError, OSError, HTTPException):
                error = {}
        if not isinstance(error, dict):
            error = {}
        for key in ("error", "detail"):
            nested = error.get(key)
            if isinstance(nested, dict):
                error = {**error, **nested}
        code = error.get("code")
        message = error.get("message") or error.get("detail") or error.get("error")
        code = code if isinstance(code, str) else "fabric_http_error"
        message = message if isinstance(message, str) else f"Fabric returned HTTP {exc.code}"
        if token:
            code, message = (value.replace(token, "[redacted]") for value in (code, message))
        raise FabricError(exc.code, code, message) from None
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


def start_job(lease_id, client_request_id, argv, env, timeout_seconds):
    return _request("POST", "/jobs", {
        "lease_id": lease_id, "client_request_id": client_request_id, "argv": argv,
        "env": env, "timeout_seconds": timeout_seconds,
    })


def get_job(job_id):
    return _request("GET", f"/jobs/{quote(job_id, safe='')}")


def cancel_job(job_id):
    return _request("POST", f"/jobs/{quote(job_id, safe='')}/cancel")
