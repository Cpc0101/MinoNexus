"""FastAPI 应用。

UI（Console / Studio）只打这里。Scout 走 `WS /node`。
登录与运行态的契约见 `docs/接口/HTTP.md`。`/debug/*` 仍是脚手架。
"""
from __future__ import annotations

import asyncio
import atexit
from contextlib import asynccontextmanager
from typing import Any, Optional

from mino_nexus.api.deps import current_session
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import mino_nexus.startup  # noqa: F401 — 装配根：注册启动种子（必须先于 ensure_db）
from mino_nexus.core import protocol as P
from mino_nexus.catalog import registry as catalog
from mino_nexus.api.client_gate import ClientGateMiddleware
from mino_nexus.core.log import SLog
from mino_nexus.loop.router_proxy import RouterProxy, is_local_cap
from mino_nexus.resources.node_registry import get_registry

from mino_nexus.core.paths import data_dir
from mino_nexus.api import (
    rAssets,
    rAppAutomation,
    rAppIntel,
    rAssistant,
    rAuth,
    rCaseRunner,
    rDevice,
    rDocs,
    rFabricRuns,
    rFlowBlocks,
    rForward,
    rMcp,
    rOAuth,
    rMe,
    rNavFsm,
    rNavEntries,
    rObserve,
    rPacks,
    rProject,
    rProjectCases,
    rResourceView,
    rReleases,
    rRuntime,
    rSettings,
    rSys,
)
from mino_nexus.core.schemas import PlanEvent
from mino_nexus.api.ws import node as node_ws
from mino_nexus.api.ws import observers as ui_ws

TAG = "App"

NEXUS_VERSION = node_ws.NEXUS_VERSION


@asynccontextmanager
async def lifespan(app: FastAPI):
    from mino_nexus.core.database import close_database_on_shutdown, ensure_db
    from mino_nexus.core.mdns import configure_proxy_bypass, register_beacon, unregister_beacon
    from mino_nexus.core.platform_runtime import file_lock

    # A cancelled await does not kill its worker. Keep the OS lock until process
    # exit so a successor cannot retire claims while an old worker still runs.
    ownership = file_lock(data_dir() / ".nexus-server.lock", blocking=False)
    try:
        ownership.__enter__()
    except BlockingIOError as exc:
        raise RuntimeError("另一个 Nexus 进程正在使用此数据目录，拒绝并发启动") from exc
    atexit.register(ownership.__exit__, None, None, None)

    ensure_db()
    SLog.i(TAG, f"能力目录: {catalog.health_summary()}")
    for error in catalog.list_load_errors():
        SLog.e(TAG, f"目录加载错误 {error.kind} {error.path}: {error.message}")
    from mino_nexus.assistant.agent_tasks import retire_server_calls
    from mino_nexus.assistant.assistant_receipts import retire_server_leases
    from mino_nexus.resources.run_reconciliation import retire_server_claims
    from mino_nexus.resources.allure_report_work import retire_claims as retire_reports
    SLog.i(TAG, f"启动恢复：协调器认领 {retire_server_claims()}，"
                f"中断工具调用 {retire_server_calls()}，请求租约 {retire_server_leases()}，报告认领 {retire_reports()}")
    from mino_nexus.loop import fabric_dispatch
    try:
        recovered = await asyncio.to_thread(fabric_dispatch.recover_in_flight_runs)
        SLog.i(TAG, f"启动恢复：Fabric 运行 {recovered} 条")
    except Exception as exc:
        SLog.w(TAG, f"Fabric recovery failed: {type(exc).__name__}")
    from mino_nexus.core.build_info import initialize_instance_id
    initialize_instance_id()
    from mino_nexus.platform.auth_store import ensure_seed_users

    ensure_seed_users()
    from mino_nexus.resources.device_resource_lease import purge_expired_device_leases

    purged = purge_expired_device_leases()
    if purged:
        SLog.i(TAG, f"清扫过期设备租约 {purged} 条")
    configure_proxy_bypass()
    loop = asyncio.get_running_loop()
    from mino_nexus.loop.router_proxy import set_main_loop

    set_main_loop(loop)
    handle = await register_beacon()
    app.state.mdns = handle

    async def _assistant_delivery_loop() -> None:
        from mino_nexus.assistant import store as assistant_store
        from mino_nexus.assistant.testing_notifications import tick as notification_tick
        from mino_nexus.platform import mcp_oauth

        jobs = (notification_tick, assistant_store.flush_token_usage, mcp_oauth.flush_token_usage)
        while True:
            for job in jobs:
                try:
                    await asyncio.to_thread(job)
                except Exception as exc:
                    SLog.w(TAG, f"assistant maintenance {job.__module__}.{job.__name__}: {type(exc).__name__}")
            await asyncio.sleep(30)

    delivery_task = asyncio.create_task(_assistant_delivery_loop())
    from mino_nexus.assistant.assistant_notify import NotificationWorker
    notification_worker = NotificationWorker().start()
    from mino_nexus.loop.allure_reports import ReportWorker
    report_worker = ReportWorker().start()
    from mino_nexus.resources.scout_updates import UPDATE_DB_WORKERS, worker as scout_update_worker
    scout_update_task = asyncio.create_task(scout_update_worker())
    from mino_nexus.loop.run_recovery import start_recovered_runs
    start_recovered_runs()
    from mino_nexus.loop.run_reconciler import RunReconciler
    from mino_nexus.casework.execution_resources import close_renewal_worker, start_renewal_worker
    from mino_nexus.assistant.agent_task_runtime import close_board_heartbeat, start_board_heartbeat
    start_renewal_worker()
    start_board_heartbeat()
    run_reconciler = RunReconciler().start()

    async def execution_policy_worker():
        from mino_nexus.casework.execution_policy import expire_runs
        from mino_nexus.loop.lease_reaper import reap_expired_account_leases
        from mino_nexus.loop.scout_resource_resolution import repair_terminal_resources
        from mino_nexus.casework.run_store import trim_history
        while True:
            try:
                await asyncio.to_thread(expire_runs)
                # Reclaim expired terminal holdings with persisted stop proofs
                # before fetching slower missing evidence from Scout.
                await asyncio.to_thread(reap_expired_account_leases)
                await asyncio.to_thread(repair_terminal_resources)
                from mino_nexus.loop.workflow_wakes import tick
                await asyncio.to_thread(tick)
                from mino_nexus.loop.testing_managed import tick as testing_tick
                await asyncio.to_thread(testing_tick)
                await asyncio.to_thread(trim_history)
            except Exception as exc:
                SLog.w(TAG, f"execution policy tick: {type(exc).__name__}")
            await asyncio.sleep(2)
    policy_task = asyncio.create_task(execution_policy_worker())
    ui_ws.set_loop(loop)
    try:
        yield
    finally:
        from mino_nexus.core.bounded_workers import drain_pools
        scout_update_task.cancel()
        pools = (*rMcp.request_pools(), rOAuth.token_pool(), UPDATE_DB_WORKERS)
        drained = await drain_pools(pools)
        await ui_ws.stop()
        for task in (policy_task, delivery_task):
            task.cancel()
        await asyncio.gather(policy_task, delivery_task, return_exceptions=True)
        await asyncio.wait((scout_update_task,), timeout=1.0)
        if scout_update_task.done() and not scout_update_task.cancelled() and scout_update_task.exception():
            SLog.w(TAG, "Scout update scheduler exited with an error; preserving durable operations")
        notification_closed = await asyncio.to_thread(notification_worker.close)
        if not notification_closed:
            SLog.w(TAG, "IM outbox is draining an unconfirmed send; preserve its claim for recovery")
        report_closed = await asyncio.to_thread(report_worker.close)
        if not report_closed:
            SLog.w(TAG, "Allure worker is draining; preserve its original generation for recovery")
        reconciler_closed = await asyncio.to_thread(run_reconciler.close)
        deadlines_closed = await asyncio.gather(asyncio.to_thread(close_renewal_worker), asyncio.to_thread(close_board_heartbeat))
        await unregister_beacon(handle)
        try:
            if (not (drained or all(pool.drained for pool in pools))
                    or not all([scout_update_task.done(), notification_closed, report_closed, reconciler_closed, *deadlines_closed])):
                SLog.w(TAG, "Workers still draining; leaving SQLite and server lock to process exit")
            elif not await close_database_on_shutdown():
                SLog.w(TAG, "SQLite WAL checkpoint busy; keeping WAL for recovery")
        except Exception as exc:
            SLog.w(TAG, f"SQLite WAL checkpoint deferred: {type(exc).__name__}")


# ---------------- 请求模型 ----------------
# 必须**模块级**定义。本文件有 `from __future__ import annotations`，函数注解是字符串，
# FastAPI 拿模块 globals 去 eval —— 定义在 create_app() 内部会 NameError，
# 整个服务起不来。
# 别再挪回函数里。


class ObserveBody(BaseModel):
    sn: str
    kind: str = "screenshot"
    prefer: Optional[list[str]] = None
    timeout_sec: float = 15.0
    compress_ratio: float = 2.0


class ExecuteBody(BaseModel):
    sn: str
    capability_id: str
    params: dict[str, Any] = {}
    expected_executor: str = ""
    fallback_executors: list[str] = []
    step_idx: int = 1
    # 每次调用换一个 run_id：Scout 对 (run_id, step_idx) 做幂等，
    # 固定值会让第二次起全部命中缓存、回上一次的结果。
    run_id: str = ""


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
    from mino_nexus.api import rCaseSources
    app.include_router(rCaseSources.router)
    from mino_nexus.api import rExecutionResources
    app.include_router(rExecutionResources.router)
    app.include_router(rSys.router)
    app.include_router(rAuth.router)
    app.include_router(rMe.router)
    from mino_nexus.api import rDevelopmentEvidence
    app.include_router(rDevelopmentEvidence.router)
    app.include_router(rRuntime.router)
    app.include_router(rReleases.router)
    app.include_router(rDevice.router)
    app.include_router(rForward.router)
    app.include_router(rCaseRunner.router)
    app.include_router(rFabricRuns.router)
    app.include_router(rObserve.router)
    app.include_router(rSettings.router)
    app.include_router(rDocs.router)
    app.include_router(rPacks.router)
    app.include_router(rProject.router)
    app.include_router(rProjectCases.router)
    from mino_nexus.api import rQuality
    app.include_router(rQuality.router)
    app.include_router(rResourceView.router)
    app.include_router(rAssets.router)
    from mino_nexus.api import rApplicationUnderstanding
    app.include_router(rApplicationUnderstanding.router)
    app.include_router(rApplicationUnderstanding.resource_router)
    app.include_router(rAppAutomation.router)
    app.include_router(rNavFsm.router)
    app.include_router(rNavEntries.router)
    app.include_router(rFlowBlocks.router)
    app.include_router(rAppIntel.router)
    app.include_router(rAssistant.router)
    app.include_router(rMcp.router)
    app.include_router(rOAuth.router)
    from mino_nexus.assistant.assistant_tools import bind_app

    bind_app(app)

    node_ws.register_routes(app)
    ui_ws.register_routes(app)

    uploads = data_dir() / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(uploads)), name="static")

    @app.get("/health")
    def health() -> dict[str, Any]:
        """无 Scout 也必须能起、能答（ARCHITECTURE.md §6）。"""
        cat = catalog.health_summary()
        nodes = get_registry().nodes()
        return {
            "ok": True,
            "nexus_version": NEXUS_VERSION,
            "protocol_version": P.PROTOCOL_VERSION,
            "catalog": cat,
            "nodes": len(nodes),
            "nodes_alive": sum(1 for n in nodes if n.alive),
        }

    @app.get("/nodes")
    def nodes(sess: dict = Depends(current_session)) -> dict[str, Any]:
        from mino_nexus.resources.node_store import filter_nodes
        return {"nodes": filter_nodes([n.brief() for n in get_registry().nodes()], sess)}

    @app.get("/devices")
    def devices(sess: dict = Depends(current_session)) -> dict[str, Any]:
        """连通性来自 Scout 上报，不是 Nexus 自己探的（CLAUDE.md §6）。"""
        from mino_nexus.resources.ui_devices import ui_devices
        return {"devices": ui_devices()}

    @app.get("/capabilities")
    def capabilities(sn: str = "", sess: dict = Depends(current_session)) -> dict[str, Any]:
        """能力菜单 = Nexus 目录 ∩ 该节点上报的 executor。

        不带 sn 时返回目录全集；带 sn 时返回这台设备实际能干什么。
        """
        caps = catalog.list_capabilities()
        if not sn:
            return {
                "scope": "catalog",
                "capabilities": [
                    {"id": c.id, "kind": c.kind, "executors": sorted({i.executor for i in c.implementations})}
                    for c in caps
                ],
            }
        from mino_nexus.resources.access_scope import require_owned_device
        require_owned_device(sn)
        node, why = get_registry().resolve(sn)
        if node is None:
            raise HTTPException(status_code=409, detail=why)
        from mino_nexus.loop.router_proxy import executors_for_device

        avail = set(executors_for_device(sn, node))
        out = []
        for c in caps:
            usable = [i.executor for i in c.implementations if i.executor in avail]
            if usable or not c.implementations:
                out.append({"id": c.id, "kind": c.kind, "executors": sorted(set(usable))})
        return {
            "scope": f"node={node.node_id} sn={sn}",
            "node_executors": sorted(avail),
            "capabilities": out,
            "count": len(out),
            "catalog_total": len(caps),
        }

    # ---------------- 调试脚手架 ----------------

    @app.post("/debug/observe")
    async def debug_observe(body: ObserveBody) -> dict[str, Any]:
        proxy = RouterProxy(body.sn, run_id="debug")
        shot = await proxy.observe_async(
            body.kind,
            prefer=tuple(body.prefer) if body.prefer else None,
            timeout_sec=body.timeout_sec,
            compress_ratio=body.compress_ratio,
        )
        return {
            "ok": shot.ok,
            "source": shot.source,
            "width": shot.width,
            "height": shot.height,
            "mime": shot.image_mime,
            "bytes_b64": len(shot.image_base64),
            "elapsed_ms": shot.elapsed_ms,
            "error": shot.error,
            "extra": shot.remote_detail,
        }

    @app.post("/debug/screenshot")
    async def debug_screenshot(body: ObserveBody) -> Any:
        from fastapi.responses import Response

        proxy = RouterProxy(body.sn, run_id="debug")
        shot = await proxy.observe_async("screenshot", compress_ratio=body.compress_ratio)
        if not shot.has_image():
            raise HTTPException(status_code=409, detail=shot.error or "抓图失败")
        import base64

        return Response(content=base64.b64decode(shot.image_base64), media_type=shot.image_mime)

    @app.post("/debug/execute")
    async def debug_execute(body: ExecuteBody) -> dict[str, Any]:
        if is_local_cap(body.capability_id):
            raise HTTPException(
                status_code=400,
                detail=f"cap={body.capability_id} 属于 Nexus 本地 executor（问人 / 视觉断言 / "
                       "拟人化 / 等待），不经 Scout。local_executors 尚未搬迁",
            )
        event = PlanEvent(
            seq=body.step_idx,
            capability_id=body.capability_id,
            params=body.params,
            expected_executor=body.expected_executor,
            fallback_executors=body.fallback_executors,
            ai_reasoning="debug 手动下发",
        )
        from mino_nexus.core.ids import prefixed
        run_id = body.run_id or prefixed("debug", 8)
        proxy = RouterProxy(body.sn, run_id=run_id)
        res = await proxy.dispatch_async(event, run_id=run_id, step_idx=body.step_idx)
        return {
            "status": res.status.value,
            "executor_used": res.executor_used,
            "summary": res.summary,
            "error": res.error,
            "elapsed_ms": res.elapsed_ms,
            "attempts": res.attempts,
            "raw": res.raw_response,
        }

    return app


app = create_app()
