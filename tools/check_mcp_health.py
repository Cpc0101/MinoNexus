#!/usr/bin/env python3
"""Bounded public readiness check. Never requests OAuth metadata or MCP tools."""
import argparse
import json
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


def check(url, *, attempts=3):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.port is not None or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path != '/health/mcp':
        raise ValueError('canonical_https_readiness_url_required')
    failures = []
    for attempt in range(attempts):
        started = time.monotonic()
        try:
            request = Request(url, headers={'Accept':'application/json','Cache-Control':'no-cache'})
            with urlopen(request,timeout=3,context=ssl.create_default_context()) as response:
                body = response.read(8193)
                if len(body) > 8192: raise ValueError('response_too_large')
                data = json.loads(body)
                if not isinstance(data, dict) or response.status != 200 or data.get('ok') is not True or data.get('component') != 'mcp_discovery' or data.get('metadata_valid') is not True or data.get('missing_routes') != []:
                    raise ValueError('readiness_invalid')
                return {'ok':True,'attempts':attempt+1,'elapsed_ms':round((time.monotonic()-started)*1000),'authentication_checked':False}
        except (HTTPError,URLError,TimeoutError,OSError,ValueError) as error:
            failures.append({'attempt':attempt+1,'error':type(error).__name__,'http_status':getattr(error,'code',None)})
        if attempt+1 < attempts: time.sleep(2**attempt)
    return {'ok':False,'failures':failures,'authentication_checked':False}

if __name__ == '__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--url',default='https://nexus.minocc.top/health/mcp')
    args=parser.parse_args();result=check(args.url);print(json.dumps(result));raise SystemExit(0 if result['ok'] else 1)
