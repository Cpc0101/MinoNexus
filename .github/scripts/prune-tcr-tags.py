#!/usr/bin/env python3
"""Keep TCR Personal Edition tag count below its 100-tag limit before pushing."""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

REGISTRY = "https://hkccr.ccs.tencentyun.com"
REPO = "mino/mino-nexus"
KEEP = int(os.environ.get("TCR_KEEP_TAGS", "50"))
THRESHOLD = int(os.environ.get("TCR_PRUNE_THRESHOLD", "85"))
SEMVER_TAG = re.compile(r"^(\d+)\.(\d+)\.(\d+)-[0-9a-f]{7,40}$")
ACCEPT_MANIFEST = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
])


def _request(url: str, *, method: str = "GET", headers: dict[str, str] | None = None):
    req = urllib.request.Request(url, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def _bearer_token(username: str, password: str, scope: str) -> str:
    basic = base64.b64encode(f"{username}:{password}".encode()).decode()
    query = urllib.parse.urlencode({"service": "token-service", "scope": scope})
    status, _, body = _request(
        f"{REGISTRY}/service/token?{query}",
        headers={"Authorization": f"Basic {basic}"},
    )
    if status != 200:
        raise RuntimeError(f"TCR token request failed (HTTP {status}): {body.decode(errors='replace')[:300]}")
    data = json.loads(body.decode())
    token = data.get("token") or data.get("access_token") or ""
    if not token:
        raise RuntimeError("TCR token response missing token")
    return token


def _sort_key(tag: str):
    match = SEMVER_TAG.match(tag)
    if match:
        return (1, int(match.group(1)), int(match.group(2)), int(match.group(3)), tag)
    return (0, 0, 0, 0, tag)


def _manifest_digest(token: str, tag: str) -> str:
    status, headers, _ = _request(
        f"{REGISTRY}/v2/{REPO}/manifests/{urllib.parse.quote(tag, safe='')}",
        method="HEAD",
        headers={"Authorization": f"Bearer {token}", "Accept": ACCEPT_MANIFEST},
    )
    if status != 200:
        return ""
    for key, value in headers.items():
        if key.lower() == "docker-content-digest":
            return value.strip()
    return ""


def main() -> int:
    username = os.environ.get("TCR_USERNAME", "").strip()
    password = os.environ.get("TCR_PASSWORD", "").strip()
    if not username or not password:
        print("TCR_USERNAME/TCR_PASSWORD not provided; skipping TCR tag retention check.", file=sys.stderr)
        return 0

    token = ""
    for scope in (f"repository:{REPO}:*", f"repository:{REPO}:pull,push,delete", f"repository:{REPO}:pull,push"):
        try:
            token = _bearer_token(username, password, scope)
            break
        except RuntimeError:
            continue
    if not token:
        print("Unable to obtain TCR bearer token.", file=sys.stderr)
        return 1

    status, _, body = _request(
        f"{REGISTRY}/v2/{REPO}/tags/list",
        headers={"Authorization": f"Bearer {token}"},
    )
    if status != 200:
        print(f"Unable to list TCR tags (HTTP {status}): {body.decode(errors='replace')[:300]}", file=sys.stderr)
        return 1

    tags = json.loads(body.decode()).get("tags") or []
    print(f"TCR repository {REPO} currently has {len(tags)} tags (threshold={THRESHOLD}, keep={KEEP}).")
    if len(tags) < THRESHOLD:
        return 0

    versioned = sorted((t for t in tags if SEMVER_TAG.match(t)), key=_sort_key)
    if len(versioned) <= KEEP:
        print(f"Only {len(versioned)} semver tags found; nothing to prune automatically.")
        return 0

    keep_tags = versioned[-KEEP:]
    prune_tags = versioned[:-KEEP]
    protected_digests = {d for d in (_manifest_digest(token, t) for t in keep_tags) if d}

    deleted = 0
    for tag in prune_tags:
        digest = _manifest_digest(token, tag)
        if not digest or digest in protected_digests:
            continue
        code, _, resp = _request(
            f"{REGISTRY}/v2/{REPO}/manifests/{urllib.parse.quote(digest, safe=':')}",
            method="DELETE",
            headers={"Authorization": f"Bearer {token}", "Accept": ACCEPT_MANIFEST},
        )
        if code in (200, 202, 404):
            deleted += 1
        else:
            detail = resp.decode(errors="replace")[:300]
            print(f"TCR Registry v2 DELETE failed for {tag} ({digest}): HTTP {code}: {detail}", file=sys.stderr)
            if len(tags) - deleted >= 100:
                print(
                    "Repository is still at the 100-tag Personal Edition cap; delete old tags in Tencent Cloud TCR Console.",
                    file=sys.stderr,
                )
                return 1
            break

    print(f"Pruned {deleted} old TCR manifests; estimated remaining tags: {len(tags) - deleted}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
