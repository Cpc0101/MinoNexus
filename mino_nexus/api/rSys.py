from __future__ import annotations

from fastapi import APIRouter, Request

from mino_nexus.core.http_util import ok
from mino_nexus.core.mdns import mdns_status, public_urls
from mino_nexus.core.version import VERSION as NEXUS_VERSION
from mino_nexus.resources import ccg_fabric

router = APIRouter(tags=["Sys"])


@router.get("/sys/server_info")
def sys_server_info():
    from mino_nexus.core.deployment import identity
    urls = public_urls()
    return ok({
        **identity(),
        "service": "MinoNexus",
        "version": NEXUS_VERSION,
        **urls,
        "mdns": mdns_status(),
    })


@router.get("/sys/runtime")
def sys_runtime(request: Request):
    from mino_nexus.core.runtime_mode import is_development
    urls = public_urls()
    from mino_nexus.ai.job_store import startup_health

    jobs_health = startup_health()
    return ok({
        "electron": {"online": False, "pid": None, "version": None, "platform": "web"},
        "embeddedServer": {"running": True, "pid": None},
        "endpoints": [{"name": "nexus", "url": urls["http_url"], "online": True}] if urls["http_url"] else [],
        "isLocalGateway": is_development(),
        "lan_host": urls["lan_host"],
        "http_url": urls["http_url"],
        "mdns": mdns_status(),
        "fabric_enabled": ccg_fabric.is_configured(),
        "node": {
            "role": "nexus",
            "connected": True,
            "sn": "",
            "is_master": True,
            "candidates": [],
            "node_count": 0,
            "nodes_alive": 0,
        },
        "nodes": [],
        "node_count": 0,
        "nexus_version": NEXUS_VERSION,
        "jobs": jobs_health,
    })
