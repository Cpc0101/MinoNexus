"""MCP 远程 HTTP 的 OAuth 2.1 授权服务器。

Nexus 同时是资源服务器和授权服务器。访问令牌的主人就是 Workbench 用户，
工具、模型密钥和审计沿用这个 user_id。刷新令牌只轮换一次；短窗口内同源
并发返回已提交的新令牌，窗口以外的复用吊销整组授权。
"""
from __future__ import annotations

import base64
from collections import OrderedDict
import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
from threading import Lock
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from mino_nexus.core.database import session_scope
from mino_nexus.core.token_usage import TokenUsage

SCOPE = "mcp"
ACCESS_PREFIX = "mino_oat_"
REFRESH_PREFIX = "mino_ort_"
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
# Cover a full token-worker attempt plus a bounded same-grant retry. Outside
# this window an already rotated predecessor still revokes its family.
REFRESH_REPLAY_SECONDS = 60
CODE_TTL = 60
REQUEST_TTL = 600
CLIENT_PREFIX = "mino_client_"
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
_CHALLENGE = re.compile(r"[A-Za-z0-9\-_]{43,128}")
_HIT_POLICY = {"register": (20, 3600), "authorize": (30, 60), "token": (60, 60)}
_HIT_KEYS_PER_OPERATION = 4096
_HITS: dict[str, OrderedDict[str, list[float]]] = {op: OrderedDict() for op in _HIT_POLICY}
_HITS_LOCK = Lock()
_CIMD: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
_CIMD_LOCK = Lock()
_CIMD_TTL = 600.0
_CIMD_MAX = 256
_token_usage = TokenUsage()


class OAuthPage(Exception):
    """错误只能显示在 Nexus 自己的页面上，不能跳到未核验的回调。"""

    def __init__(self, error: str, description: str, status: int = 400):
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status


class OAuthRedirect(Exception):
    def __init__(self, location: str):
        super().__init__(location)
        self.location = location


def _now() -> int:
    return int(time.time())


def _hash(value: str) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def public_origin(base_url: str) -> str:
    """Canonical public origin. Prefer MINO_NEXUS_PUBLIC_URL, otherwise the request.

    Tokens and public links use this portless origin. A client that opened the
    8443 alias still needs discovery documents to name that same URL; see
    client_origin. Token comparison treats the alias and 443 as one resource.
    """
    raw = str(base_url or "").rstrip("/")
    from mino_nexus.core.url_norm import canonical_origin

    configured = str(os.environ.get("MINO_NEXUS_PUBLIC_URL") or "")
    if configured:
        normalized = canonical_origin(configured)
        if not normalized:
            raise ValueError("invalid_nexus_public_url")
        return normalized
    return canonical_origin(raw)


def discovery_origin(base_url: str) -> str:
    """Discovery documents echo the legacy TLS alias when the client opened it.

    Strict MCP clients require both the authorization-server issuer and the
    protected-resource identifier to match the URL they requested. Answering a
    `https://<host>:8443/mcp` client with the portless origin makes it abort
    before consent. Stored tokens stay canonical because `_norm_resource`
    already treats 443 and 8443 as the same resource.
    """
    canonical = public_origin(base_url)
    try:
        parts = urlsplit(str(base_url or "").rstrip("/"))
        port = parts.port
    except (TypeError, ValueError):
        return canonical
    from mino_nexus.core.url_norm import LEGACY_HTTPS_PORTS

    if parts.scheme.lower() != "https" or port not in LEGACY_HTTPS_PORTS or not parts.hostname:
        return canonical
    host = parts.hostname.lower()
    if host != (urlsplit(canonical).hostname or "").lower():
        return canonical
    host = f"[{host}]" if ":" in host else host
    return f"https://{host}:{port}"


def canonical_resource(base_url: str) -> str:
    return public_origin(base_url) + "/mcp"


def client_origin(base_url: str, forwarded_port: str = "") -> str:
    """Origin the client opened, including the 8443 alias behind the proxy.

    Nginx keeps `Host` portless and reports the accepted listener in
    `X-Forwarded-Port`. Direct `:8443` URLs are recognized the same way.
    """
    if str(forwarded_port or "").strip() == "8443":
        host = urlsplit(public_origin(base_url)).hostname or ""
        if host:
            literal = f"[{host}]" if ":" in host else host
            return discovery_origin(f"https://{literal}:8443")
    return discovery_origin(base_url)


def _norm_resource(value: str) -> str:
    try:
        parts = urlsplit(str(value or "").strip())
        port = parts.port
    except ValueError:
        return ""
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return ""
    if parts.username or parts.password or parts.query or parts.fragment:
        return ""
    host = parts.hostname.lower()
    # 8443 与 443 是同一 nginx 服务块的迁移别名，两边的既有令牌必须继续有效。
    if (parts.scheme == "https" and port in {443, 8443}) or (parts.scheme == "http" and port == 80):
        port = None
    path = (parts.path or "").rstrip("/")
    host = f"[{host}]" if ":" in host else host
    netloc = host if port is None else f"{host}:{port}"
    return f"{parts.scheme.lower()}://{netloc}{path}"


def same_resource(got: str, expected: str) -> bool:
    left = _norm_resource(got)
    right = _norm_resource(expected)
    return bool(left) and left == right


def _limit(operation: str, remote: str) -> None:
    limit, window = _HIT_POLICY[operation]
    with _HITS_LOCK:
        now = time.monotonic()
        cutoff = now - window
        buckets = _HITS[operation]
        while buckets and next(iter(buckets.values()))[-1] <= cutoff:
            buckets.popitem(last=False)
        previous = buckets.get(remote)
        if previous is None and len(buckets) >= _HIT_KEYS_PER_OPERATION:
            raise OAuthPage("too_many_requests", "请求过多，稍后再试", 429)
        rows = [item for item in previous or () if item > cutoff]
        if len(rows) >= limit:
            raise OAuthPage("too_many_requests", "请求过多，稍后再试", 429)
        rows.append(now)
        buckets[remote] = rows
        buckets.move_to_end(remote)


def _clean_name(value: str) -> str:
    name = " ".join(str(value or "").split())
    if not name or len(name) > 80:
        raise OAuthPage("invalid_client_metadata", "客户端名称无效")
    return name


def _loopback(hostname: str) -> bool:
    host = str(hostname or "").lower().strip("[]")
    return host in {"localhost", "127.0.0.1", "::1"}


def _public_ip(value: str) -> bool:
    try:
        return bool(ipaddress.ip_address(value).is_global)
    except ValueError:
        return False


def validate_redirect(uri: str) -> str:
    raw = str(uri or "").strip()
    parts = urlsplit(raw)
    if not raw or len(raw) > 500 or parts.fragment or parts.username or parts.password:
        raise OAuthPage("invalid_request", "回调地址无效")
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and host:
        return raw
    if parts.scheme == "http" and _loopback(host):
        return raw
    raise OAuthPage("invalid_request", "回调地址必须是 https，或这台电脑上的 http")


def _global_host(hostname: str) -> None:
    host = str(hostname or "").lower().strip("[]")
    if not host or host in {"localhost"} or host.endswith((".localhost", ".local", ".internal")):
        raise OAuthPage("invalid_client", "客户端登记地址不可用")
    try:
        if not ipaddress.ip_address(host).is_global:
            raise OAuthPage("invalid_client", "客户端登记地址不可用")
        return
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise OAuthPage("invalid_client", "读不到客户端登记") from exc
    addresses = [item[4][0] for item in infos]
    if not addresses or any(not _public_ip(item) for item in addresses):
        raise OAuthPage("invalid_client", "客户端登记地址不可用")


def _copy_cimd(document):
    redirects = document.get("redirect_uris")
    return {**document, "redirect_uris": list(redirects) if isinstance(redirects, list) else None}


def _fetch_cimd(url: str) -> dict[str, Any]:
    with _CIMD_LOCK:
        cached = _CIMD.get(url)
        if cached and cached[0] > time.monotonic():
            _CIMD.move_to_end(url)
            return _copy_cimd(cached[1])
        _CIMD.pop(url, None)
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or not parts.path or parts.path == "/" or parts.fragment or parts.username:
        raise OAuthPage("invalid_client", "客户端编号必须是带路径的 https 地址")
    _global_host(parts.hostname)
    try:
        with httpx.Client(timeout=5, follow_redirects=False, trust_env=False) as client:
            response = client.get(url, headers={"Accept": "application/json", "User-Agent": "MinoNexus"})
    except httpx.HTTPError as exc:
        raise OAuthPage("invalid_client", "读不到客户端登记") from exc
    if response.status_code != 200 or len(response.content) > 65536:
        raise OAuthPage("invalid_client", "读不到客户端登记")
    try:
        document = response.json()
    except json.JSONDecodeError as exc:
        raise OAuthPage("invalid_client", "客户端登记不是 JSON") from exc
    if not isinstance(document, dict) or document.get("client_id") != url:
        raise OAuthPage("invalid_client", "客户端登记与地址不一致")
    method = str(document.get("token_endpoint_auth_method") or "none")
    if method != "none":
        raise OAuthPage("invalid_client", "目前只接受不带客户端密钥的登记")
    redirects = document.get("redirect_uris")
    selected = {"client_id": url, "client_name": str(document.get("client_name") or ""),
                "token_endpoint_auth_method": method,
                "redirect_uris": [item for item in redirects if isinstance(item, str) and item]
                    if isinstance(redirects, list) else None}
    with _CIMD_LOCK:
        now = time.monotonic()
        cached = _CIMD.get(url)
        if cached and cached[0] > now:
            _CIMD.move_to_end(url)
            return _copy_cimd(cached[1])
        for expired in [key for key, (expiry, _) in _CIMD.items() if expiry <= now]:
            del _CIMD[expired]
        _CIMD[url] = (now + _CIMD_TTL, selected)
        while len(_CIMD) > _CIMD_MAX:
            _CIMD.popitem(last=False)
    return _copy_cimd(selected)


def _client_record(client_id: str) -> dict[str, Any]:
    raw = str(client_id or "").strip()
    if not raw or len(raw) > 500:
        raise OAuthPage("invalid_client", "缺少客户端")
    if raw.startswith("https://"):
        document = _fetch_cimd(raw)
        redirects = document.get("redirect_uris")
        if not isinstance(redirects, list):
            raise OAuthPage("invalid_client", "客户端登记缺少回调地址")
        name = " ".join(str(document.get("client_name") or "").split())
        if not name or len(name) > 80:
            raise OAuthPage("invalid_client", "客户端登记缺少名称")
        return {
            "client_id": raw,
            "client_name": name,
            "redirect_uris": [str(item) for item in redirects if isinstance(item, str) and item],
            "auth_method": "none",
            "secret_hash": "",
        }
    from mino_nexus.models.mcp_oauth import OauthClient

    with session_scope() as db:
        row = db.get(OauthClient, raw)
        if row is None or row.source != "dcr":
            raise OAuthPage("invalid_client", "客户端不存在")
        try:
            redirects = json.loads(row.redirect_uris or "[]")
        except json.JSONDecodeError as exc:
            raise OAuthPage("invalid_client", "客户端登记已损坏") from exc
        return {
            "client_id": row.client_id,
            "client_name": row.client_name,
            "redirect_uris": list(redirects),
            "auth_method": row.auth_method,
            "secret_hash": row.secret_hash,
        }


def _match_redirect(client: dict[str, Any], redirect_uri: str) -> str:
    uri = validate_redirect(redirect_uri)
    allowed = {str(item) for item in client["redirect_uris"]}
    if uri not in allowed:
        raise OAuthPage("invalid_request", "回调地址没有登记")
    return uri


def error_redirect(redirect_uri: str, error: str, description: str, state: str = "") -> str:
    query = {"error": error, "error_description": description}
    if state:
        query["state"] = state
    separator = "&" if "?" in redirect_uri else "?"
    return redirect_uri + separator + urlencode(query)


def metadata(base_url: str) -> dict[str, Any]:
    origin = discovery_origin(base_url)
    return {
        "issuer": origin,
        "authorization_endpoint": origin + "/oauth/authorize",
        "token_endpoint": origin + "/oauth/token",
        "registration_endpoint": origin + "/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
        "scopes_supported": [SCOPE],
        "client_id_metadata_document_supported": True,
    }


def resource_metadata(base_url: str) -> dict[str, Any]:
    origin = discovery_origin(base_url)
    return {
        "resource": origin + "/mcp",
        "authorization_servers": [origin],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
        "resource_name": "Mino",
    }


def _purge() -> None:
    from mino_nexus.models.mcp_oauth import OauthCode, OauthRequest, OauthToken

    now = _now()
    with session_scope() as db:
        db.query(OauthRequest).filter(OauthRequest.expires_at <= now).delete(synchronize_session=False)
        db.query(OauthCode).filter(OauthCode.expires_at <= now).delete(synchronize_session=False)
        db.query(OauthToken).filter(OauthToken.expires_at <= now - 86400).delete(synchronize_session=False)


def register_client(body: dict[str, Any], remote: str) -> dict[str, Any]:
    _limit("register", remote)
    _purge()
    if not isinstance(body, dict):
        raise OAuthPage("invalid_client_metadata", "登记内容无效")
    name = _clean_name(str(body.get("client_name") or "MCP 客户端"))
    redirects = body.get("redirect_uris")
    if not isinstance(redirects, list) or not redirects or len(redirects) > 8:
        raise OAuthPage("invalid_client_metadata", "需要 1 到 8 个回调地址")
    cleaned = [validate_redirect(str(item)) for item in redirects]
    method = str(body.get("token_endpoint_auth_method") or "none")
    if method not in {"none", "client_secret_post"}:
        raise OAuthPage("invalid_client_metadata", "不支持这种客户端认证方式")
    grants = body.get("grant_types") or ["authorization_code", "refresh_token"]
    responses = body.get("response_types") or ["code"]
    if not isinstance(grants, list) or "authorization_code" not in grants:
        raise OAuthPage("invalid_client_metadata", "需要 authorization_code")
    if not isinstance(responses, list) or "code" not in responses:
        raise OAuthPage("invalid_client_metadata", "需要 response_type=code")
    from mino_nexus.models.mcp_oauth import OauthClient

    client_id = CLIENT_PREFIX + secrets.token_urlsafe(18)
    secret = secrets.token_urlsafe(32) if method == "client_secret_post" else ""
    with session_scope() as db:
        db.add(OauthClient(
            client_id=client_id,
            client_name=name,
            redirect_uris=json.dumps(cleaned, ensure_ascii=False),
            auth_method=method,
            secret_hash=_hash(secret) if secret else "",
            source="dcr",
            created_at=_now(),
        ))
    out = {
        "client_id": client_id,
        "client_name": name,
        "redirect_uris": cleaned,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": method,
        "client_id_issued_at": _now(),
    }
    if secret:
        out["client_secret"] = secret
        out["client_secret_expires_at"] = 0
    return out


def begin_authorization(params: dict[str, str], resource_expected: str, remote: str) -> str:
    _limit("authorize", remote)
    _purge()
    client_id = str(params.get("client_id") or "")
    state = str(params.get("state") or "")
    if len(state) > 512 or any(ord(ch) < 32 for ch in state):
        raise OAuthPage("invalid_request", "state 无效")
    client = _client_record(client_id)
    redirect_uri = _match_redirect(client, str(params.get("redirect_uri") or ""))

    def fail(error: str, description: str) -> None:
        raise OAuthRedirect(error_redirect(redirect_uri, error, description, state))

    if str(params.get("response_type") or "") != "code":
        fail("unsupported_response_type", "只支持授权码")
    if not state:
        fail("invalid_request", "缺少 state")
    if str(params.get("code_challenge_method") or "") != "S256" or not _CHALLENGE.fullmatch(str(params.get("code_challenge") or "")):
        fail("invalid_request", "需要 S256 PKCE")
    scope = str(params.get("scope") or SCOPE).strip()
    if scope != SCOPE:
        fail("invalid_scope", "只提供 mcp")
    resource = str(params.get("resource") or "")
    if not same_resource(resource, resource_expected):
        fail("invalid_target", "resource 必须是这个 MCP 地址")
    from mino_nexus.models.mcp_oauth import OauthRequest

    txn = secrets.token_urlsafe(32)
    now = _now()
    with session_scope() as db:
        db.add(OauthRequest(
            txn=txn,
            client_id=client["client_id"],
            client_name=client["client_name"],
            redirect_uri=redirect_uri,
            code_challenge=str(params.get("code_challenge") or ""),
            resource=_norm_resource(resource),
            scope=SCOPE,
            state=state,
            expires_at=now + REQUEST_TTL,
            created_at=now,
        ))
    return txn


def consent_target(base_url: str) -> str:
    """同意页放在用户已经登录的 Workbench 上：开发是另一个端口，生产是另一个域名。"""
    from mino_nexus.core.browser_origins import browser_origins

    def key(origin: str) -> tuple[str, int | None]:
        parts = urlsplit(origin)
        return ((parts.hostname or "").lower(), parts.port)

    base = public_origin(base_url)
    base_host, _base_port = key(base)
    origins = [origin for origin in browser_origins() if key(origin) != key(base)]
    same_host = [origin for origin in origins if key(origin)[0] == base_host]
    if same_host:
        return same_host[0]
    other_host = [origin for origin in origins if key(origin)[0] != base_host]
    if other_host:
        portless = [origin for origin in other_host if key(origin)[1] in (None, 443)]
        return (portless or other_host)[0]
    return base


def request_view(txn: str) -> dict[str, Any]:
    from mino_nexus.models.mcp_oauth import OauthRequest

    with session_scope() as db:
        row = db.get(OauthRequest, str(txn or ""))
        if row is None or int(row.expires_at or 0) <= _now():
            return {}
        host = (urlsplit(row.redirect_uri).hostname or "").lower()
        return {
            "client_name": row.client_name,
            "redirect_uri": row.redirect_uri,
            "localhost": _loopback(host),
            "scope": row.scope,
        }


def _pkce(verifier: str, challenge: str) -> bool:
    if not _VERIFIER.fullmatch(verifier or "") or not _CHALLENGE.fullmatch(challenge or ""):
        return False
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return secrets.compare_digest(computed, challenge)


def _token_response(access, refresh, expires_in=ACCESS_TTL):
    return {"access_token": access, "token_type": "Bearer", "expires_in": expires_in,
            "refresh_token": refresh, "scope": SCOPE}


def _add_tokens(db, user_id: str, client_id: str, client_name: str, resource: str,
                family_id: str = "", family_created: int = 0, *, pair=None, issued_at=None) -> dict[str, Any]:
    from mino_nexus.models.mcp_oauth import OauthToken

    now = _now() if issued_at is None else issued_at
    family_id = family_id or secrets.token_urlsafe(18)
    family_created = family_created or now
    access, refresh = pair or (ACCESS_PREFIX + secrets.token_urlsafe(32), REFRESH_PREFIX + secrets.token_urlsafe(32))
    db.add(OauthToken(
        family_id=family_id, user_id=user_id, client_id=client_id, client_name=client_name,
        kind="access", token_hash=_hash(access), prefix=access[:16], resource=resource, scope=SCOPE,
        expires_at=now + ACCESS_TTL, family_created=family_created, created_at=now,
    ))
    db.add(OauthToken(
        family_id=family_id, user_id=user_id, client_id=client_id, client_name=client_name,
        kind="refresh", token_hash=_hash(refresh), prefix=refresh[:16], resource=resource, scope=SCOPE,
        expires_at=now + REFRESH_TTL, family_created=family_created, created_at=now,
    ))
    return _token_response(access, refresh)


def decide(txn: str, user_id: str, allow: bool) -> str:
    from mino_nexus.models.mcp_oauth import OauthCode, OauthRequest

    uid = str(user_id or "").strip()
    if not uid:
        raise OAuthPage("access_denied", "请先登录", 401)
    with session_scope(immediate=True) as db:
        row = db.get(OauthRequest, str(txn or ""))
        if row is None or int(row.expires_at or 0) <= _now():
            raise OAuthPage("invalid_request", "这次授权已经失效，回到客户端重新连接", 404)
        redirect_uri = row.redirect_uri
        state = row.state
        if not allow:
            db.delete(row)
            return error_redirect(redirect_uri, "access_denied", "已拒绝", state)
        code = secrets.token_urlsafe(32)
        db.add(OauthCode(
            code_hash=_hash(code), user_id=uid, client_id=row.client_id, client_name=row.client_name,
            redirect_uri=redirect_uri, code_challenge=row.code_challenge, resource=row.resource,
            scope=row.scope, state=state, expires_at=_now() + CODE_TTL, used=False,
        ))
        db.delete(row)
    return redirect_uri + ("&" if "?" in redirect_uri else "?") + urlencode({"code": code, "state": state})


def _check_secret(client: dict[str, Any], presented: str) -> None:
    method = client["auth_method"]
    secret = str(presented or "")
    if method == "none":
        if secret:
            raise OAuthPage("invalid_client", "这个客户端不使用密钥", 401)
        return
    if not secret or not secrets.compare_digest(_hash(secret), str(client["secret_hash"] or "")):
        raise OAuthPage("invalid_client", "客户端密钥不正确", 401)


def _revoke_family(db, family_id: str) -> None:
    from mino_nexus.models.mcp_oauth import OauthToken

    db.query(OauthToken).filter(OauthToken.family_id == family_id).update(
        {"revoked": True}, synchronize_session=False)


def exchange(form: dict[str, str], resource_expected: str, remote: str) -> dict[str, Any]:
    _limit("token", remote)
    grant = str(form.get("grant_type") or "")
    client = _client_record(str(form.get("client_id") or ""))
    _check_secret(client, str(form.get("client_secret") or ""))
    resource = str(form.get("resource") or "").strip()
    # RFC 8707 §2.2: omitting `resource` on refresh_token retains the bound resource.
    if grant == "refresh_token" and not resource:
        resource = resource_expected
    if not same_resource(resource, resource_expected):
        raise OAuthPage("invalid_target", "resource 必须是这个 MCP 地址")
    if grant == "authorization_code":
        return _exchange_code(form, client, _norm_resource(resource))
    if grant == "refresh_token":
        return _exchange_refresh(form, client, _norm_resource(resource))
    raise OAuthPage("unsupported_grant_type", "不支持这种授权方式")


def _exchange_code(form: dict[str, str], client: dict[str, Any], resource: str) -> dict[str, Any]:
    from mino_nexus.models.mcp_oauth import OauthCode

    code = str(form.get("code") or "")
    redirect_uri = str(form.get("redirect_uri") or "")
    verifier = str(form.get("code_verifier") or "")
    if not code or not redirect_uri or not verifier:
        raise OAuthPage("invalid_request", "授权码、回调和 code_verifier 都要带上")
    failure = ""
    tokens: dict[str, Any] = {}
    with session_scope() as db:
        updated = db.query(OauthCode).filter(
            OauthCode.code_hash == _hash(code),
            OauthCode.used.is_(False),
            OauthCode.expires_at > _now(),
        ).update({"used": True}, synchronize_session=False)
        row = db.query(OauthCode).filter(OauthCode.code_hash == _hash(code)).one_or_none()
        if updated != 1 or row is None:
            failure = "授权码无效或已使用"
        elif row.client_id != client["client_id"] or row.redirect_uri != redirect_uri or row.resource != resource:
            failure = "授权码与这次请求不一致"
        elif not _pkce(verifier, row.code_challenge):
            failure = "PKCE 校验失败"
        else:
            tokens = _add_tokens(db, row.user_id, row.client_id, row.client_name, resource)
    if failure:
        raise OAuthPage("invalid_grant", failure)
    return tokens


def _exchange_refresh(form: dict[str, str], client: dict[str, Any], resource: str) -> dict[str, Any]:
    from sqlalchemy import select, text
    from mino_nexus.core.mcp_secret import field_authenticator
    from mino_nexus.models.mcp_oauth import OauthRefreshRotation, OauthToken

    presented = str(form.get("refresh_token") or "")
    scope = str(form.get("scope") or SCOPE).strip()
    if scope != SCOPE:
        raise OAuthPage("invalid_scope", "不能扩大权限")
    if not presented.startswith(REFRESH_PREFIX) or len(presented) > 128:
        raise OAuthPage("invalid_grant", "刷新令牌无效")
    try:
        sign = field_authenticator()
    except (OSError, RuntimeError, ValueError):
        raise OAuthPage("temporarily_unavailable", "令牌服务暂不可用", 503) from None
    digest = _hash(presented)
    failure = "刷新令牌无效或已轮换"
    tokens: dict[str, Any] = {}
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        now = _now()  # Measure the window after acquiring the writer, not before waiting.
        row = db.query(OauthToken).filter_by(token_hash=digest, kind="refresh").one_or_none()
        if row is not None and not row.revoked:
            if row.client_id != client["client_id"] or row.resource != resource:
                if row.replaced or row.expires_at > now:
                    _revoke_family(db, row.family_id)
                failure = "刷新令牌与这个客户端不一致"
            elif row.replaced:
                receipt = db.get(OauthRefreshRotation, digest)
                if (receipt is None or not receipt.rotated_at <= now < receipt.expires_at
                        or row.expires_at <= now):
                    _revoke_family(db, row.family_id)
                else:
                    tokens = _refresh_replay(db, sign, presented, row, receipt, now)
                    failure = "刷新令牌的后继状态已变化，请使用客户端当前的授权"
            elif row.expires_at > now:
                nonce = secrets.token_urlsafe(18)
                pair = _rotation_pair(sign, presented, row, nonce)
                row.replaced = True
                tokens = _add_tokens(db, row.user_id, row.client_id, row.client_name, resource,
                    row.family_id, int(row.family_created or row.created_at or now), pair=pair, issued_at=now)
                db.add(OauthRefreshRotation(predecessor_hash=digest, nonce=nonce, rotated_at=now,
                    expires_at=min(now + REFRESH_REPLAY_SECONDS, row.expires_at),
                    access_hash=_hash(pair[0]), refresh_hash=_hash(pair[1])))
                expired = select(OauthRefreshRotation.predecessor_hash).where(
                    OauthRefreshRotation.expires_at <= now).limit(128)
                db.query(OauthRefreshRotation).filter(OauthRefreshRotation.predecessor_hash.in_(expired)).delete(
                    synchronize_session=False)
    if not tokens:
        raise OAuthPage("invalid_grant", failure)
    return tokens


def _rotation_pair(sign, presented, row, nonce):
    bound = (presented, row.user_id, row.family_id, row.client_id, row.resource, nonce)

    def derive(kind):
        return base64.urlsafe_b64encode(sign("oauth-refresh-successor-v1", kind, *bound)).rstrip(b"=").decode("ascii")

    return ACCESS_PREFIX + derive("access"), REFRESH_PREFIX + derive("refresh")


def _refresh_replay(db, sign, presented, predecessor, receipt, now):
    from mino_nexus.models.mcp_oauth import OauthToken

    pair = _rotation_pair(sign, presented, predecessor, receipt.nonce)
    if not (secrets.compare_digest(_hash(pair[0]), receipt.access_hash)
            and secrets.compare_digest(_hash(pair[1]), receipt.refresh_hash)):
        return {}  # Key mismatch must not mint or disclose a different successor.
    successors = db.query(OauthToken).filter(OauthToken.token_hash.in_((receipt.access_hash, receipt.refresh_hash)),
        OauthToken.family_id == predecessor.family_id, OauthToken.user_id == predecessor.user_id,
        OauthToken.client_id == predecessor.client_id, OauthToken.resource == predecessor.resource,
        OauthToken.revoked.is_(False), OauthToken.replaced.is_(False), OauthToken.expires_at > now).all()
    active = {row.token_hash: row for row in successors}
    access, refresh = active.get(receipt.access_hash), active.get(receipt.refresh_hash)
    if access is None or access.kind != "access" or refresh is None or refresh.kind != "refresh":
        return {}
    return _token_response(*pair, expires_in=access.expires_at - now)


def resolve_access_token_identity(token: str, resource_expected: str) -> tuple[str, str]:
    """Return the authenticated owner and stable OAuth family across rotations."""
    raw = str(token or "")
    if not raw.startswith(ACCESS_PREFIX):
        return "", ""
    from mino_nexus.models.mcp_oauth import OauthToken

    with session_scope() as db:
        row = db.query(OauthToken).filter(OauthToken.token_hash == _hash(raw), OauthToken.kind == "access").one_or_none()
        if row is None or row.revoked or int(row.expires_at or 0) <= _now() or not same_resource(row.resource, resource_expected):
            raise OAuthPage("invalid_token", "访问令牌无效或已过期", 401)
        _token_usage.observe(row.token_hash, row.last_used_at, _now())
        return row.user_id, row.family_id


def resolve_access_token(token: str, resource_expected: str) -> str:
    return resolve_access_token_identity(token, resource_expected)[0]


def flush_token_usage():
    from mino_nexus.models.mcp_oauth import OauthToken

    _token_usage.flush(OauthToken.__table__)


def list_grants(user_id: str) -> list[dict[str, Any]]:
    from mino_nexus.models.mcp_oauth import OauthToken

    with session_scope() as db:
        rows = db.query(OauthToken).filter(
            OauthToken.user_id == user_id, OauthToken.kind == "refresh", OauthToken.replaced.is_(False),
        ).order_by(OauthToken.id.desc()).all()
        families = [row.family_id for row in rows]
        used: dict[str, int] = {}
        if families:
            for item in db.query(OauthToken).filter(OauthToken.family_id.in_(families)).all():
                used[item.family_id] = max(used.get(item.family_id, 0), int(item.last_used_at or 0))
        return [
            {
                "family_id": row.family_id,
                "client_name": row.client_name,
                "prefix": row.prefix,
                "created_at": int(row.family_created or row.created_at or 0),
                "last_used_at": used.get(row.family_id, 0),
                "revoked": bool(row.revoked),
            }
            for row in rows
        ]


def revoke_grant(user_id: str, family_id: str) -> bool:
    from mino_nexus.models.mcp_oauth import OauthToken

    with session_scope() as db:
        changed = db.query(OauthToken).filter(
            OauthToken.user_id == user_id, OauthToken.family_id == str(family_id or ""),
        ).update({"revoked": True}, synchronize_session=False)
        return bool(changed)
