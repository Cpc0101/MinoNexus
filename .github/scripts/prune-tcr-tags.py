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


def _list_tags(token: str) -> list[str]:
    tags: list[str] = []
    url = f"{REGISTRY}/v2/{REPO}/tags/list?n=1000"
    while url:
        status, headers, body = _request(url, headers={"Authorization": f"Bearer {token}"})
        if status != 200:
            raise RuntimeError(f"Unable to list TCR tags (HTTP {status}): {body.decode(errors='replace')[:300]}")
        tags.extend(json.loads(body.decode()).get("tags") or [])
        link = next((v for k, v in headers.items() if k.lower() == "link"), "")
        match = re.search(r'<([^>]+)>;\s*rel="next"', link)
        url = urllib.parse.urljoin(REGISTRY, match.group(1)) if match else ""
    return tags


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

    tags = _list_tags(token)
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
    for idx, tag in enumerate(prune_tags):
        digest = _manifest_digest(token, tag)
        if not digest or digest in protected_digests:
            continue
        code, _, resp = _request(
            f"{REGISTRY}/v2/{REPO}/manifests/{urllib.parse.quote(digest, safe=':')}",
            method="DELETE",
            headers={"Authorization": f"Bearer {token}", "Accept": ACCEPT_MANIFEST},
        )
        if idx == 0:
            print(f"First DELETE by digest {tag} -> HTTP {code}: {resp.decode(errors='replace')[:200]}")
        if code in (200, 202):
            deleted += 1
        else:
            # Some registries only delete tag references by tag name rather than digest.
            code_tag, _, resp_tag = _request(
                f"{REGISTRY}/v2/{REPO}/manifests/{urllib.parse.quote(tag, safe='')}",
                method="DELETE",
                headers={"Authorization": f"Bearer {token}", "Accept": ACCEPT_MANIFEST},
            )
            if idx == 0:
                print(f"First DELETE by tag {tag} -> HTTP {code_tag}: {resp_tag.decode(errors='replace')[:200]}")
            if code_tag in (200, 202):
                deleted += 1
            else:
                print(
                    f"TCR Registry v2 DELETE unsupported/failed (digest HTTP {code}, tag HTTP {code_tag}).",
                    file=sys.stderr,
                )
                break

    after_tags = _list_tags(token)
    print(f"Deleted={deleted}; actual remaining TCR tags={len(after_tags)} (before={len(tags)}).")
    if len(after_tags) >= 100:
        print(
            "TCR repository is still at the 100-tag Personal Edition limit; "
            "prune old tags in Tencent Cloud TCR Console or via Tencent Cloud DeleteImagePersonal API.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
