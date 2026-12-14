from __future__ import annotations

import asyncio
import atexit
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

import mino_nexus.startup  # noqa: F401
from mino_nexus.api.client_gate import ClientGateMiddleware
from mino_nexus.core.log import SLog
from mino_nexus.core.paths import data_dir
from mino_nexus.core.version import VERSION as NEXUS_VERSION
from mino_nexus.api import (
    rAssets,
    rAssistant,
    rAuth,
    rCaseSources,
    rFabricRuns,
    rMcp,
    rMe,
    rOAuth,
    rPatrol,
    rProject,
    rProjectCases,
    rQuality,
    rRequirementBoard,
    rResourceView,
    rSettings,
    rSys,
)
from mino_nexus.api.ws import observers as ui_ws

TAG = "App"


@asynccontextmanager
async def lifespan(app: FastAPI):
    from mino_nexus.core.database import close_database_on_shutdown, ensure_db
    from mino_nexus.core.mdns import configure_proxy_bypass, register_beacon, unregister_beacon
    from mino_nexus.core.platform_runtime import file_lock

    ownership = file_lock(data_dir() / ".nexus-server.lock", blocking=False)
    try:
        ownership.__enter__()
    except BlockingIOError as exc:
        raise RuntimeError("另一个 Nexus 进程正在使用此数据目录，拒绝并发启动") from exc
    atexit.register(ownership.__exit__, None, None, None)

    ensure_db()
    from mino_nexus.assistant.agent_tasks import retire_server_calls
    from mino_nexus.assistant.assistant_receipts import retire_server_leases
    SLog.i(TAG, f"启动恢复：中断工具调用 {retire_server_calls()}，请求租约 {retire_server_leases()}")
    from mino_nexus.loop import fabric_dispatch, patrol_scheduler
    try:
        recovered = await asyncio.to_thread(fabric_dispatch.recover_in_flight_runs)
        fabric_dispatch.start_reconciler()
        patrol_scheduler.start_patrol_scheduler()
        SLog.i(TAG, f"启动恢复：Fabric 运行 {recovered} 条，7x24 巡检调度器已启动")
    except Exception as exc:
        SLog.w(TAG, f"Fabric recovery failed: {type(exc).__name__}")
    from mino_nexus.core.build_info import initialize_instance_id
    initialize_instance_id()
    from mino_nexus.platform.auth_store import ensure_seed_users

    ensure_seed_users()
    configure_proxy_bypass()
    loop = asyncio.get_running_loop()
    handle = await register_beacon()
    app.state.mdns = handle

    async def _assistant_delivery_loop() -> None:
        from mino_nexus.assistant import store as assistant_store
        from mino_nexus.platform import mcp_oauth
        from mino_nexus.resources import artifact_store

        jobs = (assistant_store.flush_token_usage, mcp_oauth.flush_token_usage,
                artifact_store.prune_remote_artifacts_if_due)
        while True:
            for job in jobs:
                try:
                    await asyncio.to_thread(job)
                except Exception as exc:
                    SLog.w(TAG, f"assistant maintenance {job.__module__}.{job.__name__}: {type(exc).__name__}")
            await asyncio.sleep(30)

    delivery_task = asyncio.create_task(_assistant_delivery_loop())
    from mino_nexus.assistant.agent_task_runtime import close_board_heartbeat, start_board_heartbeat
    start_board_heartbeat()
    ui_ws.set_loop(loop)
    try:
        yield
    finally:
        from mino_nexus.core.bounded_workers import drain_pools
        pools = (*rMcp.request_pools(), rOAuth.token_pool())
        drained = await drain_pools(pools)
        await ui_ws.stop()
        delivery_task.cancel()
        await asyncio.gather(delivery_task, return_exceptions=True)
        await asyncio.to_thread(patrol_scheduler.stop_patrol_scheduler)
        await asyncio.to_thread(fabric_dispatch.stop_reconciler)
        heartbeat_closed = await asyncio.to_thread(close_board_heartbeat)
        await unregister_beacon(handle)
        try:
            if not (drained or all(pool.drained for pool in pools)) or not heartbeat_closed:
                SLog.w(TAG, "Workers still draining; leaving SQLite and server lock to process exit")
            elif not await close_database_on_shutdown():
                SLog.w(TAG, "SQLite WAL checkpoint busy; keeping WAL for recovery")
        except Exception as exc:
            SLog.w(TAG, f"SQLite WAL checkpoint deferred: {type(exc).__name__}")


def create_app() -> FastAPI:
    app = FastAPI(title="MinoNexus", version=NEXUS_VERSION, lifespan=lifespan)

    from mino_nexus.api.middleware import ExecutionUserMiddleware

    app.add_middleware(ExecutionUserMiddleware)
    app.add_middleware(ClientGateMiddleware)

    from mino_nexus.core.browser_origins import browser_origins
    app.add_middleware(
        CORSMiddleware,
        allow_origins=browser_origins(),
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id"],
    )

    from mino_nexus.core.request_timing import RequestTimingMiddleware
    app.add_middleware(RequestTimingMiddleware)

    app.include_router(rCaseSources.router)
    app.include_router(rSys.router)
    app.include_router(rAuth.router)
    app.include_router(rMe.router)
    app.include_router(rFabricRuns.router)
    app.include_router(rRequirementBoard.router)
    app.include_router(rPatrol.router)
    app.include_router(rSettings.router)
    app.include_router(rProject.router)
    app.include_router(rProjectCases.router)
    app.include_router(rQuality.router)
    app.include_router(rResourceView.router)
    app.include_router(rAssets.router)
    app.include_router(rAssistant.router)
    app.include_router(rMcp.router)
    app.include_router(rOAuth.router)

    from mino_nexus.assistant.assistant_tools import bind_app
    bind_app(app)

    ui_ws.register_routes(app)

    uploads = data_dir() / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(uploads)), name="static")

    @app.get("/health")
    def health() -> dict[str, Any]:
        from mino_nexus.resources import ccg_fabric
        return {
            "ok": True,
            "nexus_version": NEXUS_VERSION,
            "fabric_enabled": ccg_fabric.is_configured(),
        }

    return app


app = create_app()
