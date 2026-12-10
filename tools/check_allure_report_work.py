#!/usr/bin/env python3
"""Durable Allure scheduler and publication with synthetic Scout receipts."""
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import sys
import tempfile
from threading import Event, enumerate as threads
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def check():
    from mino_nexus.core import protocol as P
    from mino_nexus.core.database import ensure_db, session_scope, engine
    from mino_nexus.casework import run_store
    from mino_nexus.resources import allure_report_work as work
    from mino_nexus.loop import allure_reports as reports
    from mino_nexus.models.allure_report_work import AllureReportWork
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.models.scout_record import ScoutRecord
    from mino_nexus.platform.identity import execution_user

    owner = "report-owner"
    data = b"immutable Scout bytes"
    digest = hashlib.sha256(data).hexdigest()
    seen = []
    entered, continue_build = Event(), Event()

    def seed(task_id, *, automatic=False, scoped=True):
        case = {"case_id": "C1", "session_id": "session-" + task_id, "attempt_id": "attempt-" + task_id,
                "execution_unit_id": "unit-"+task_id, "status": "fail"}
        with session_scope() as db:
            db.add(ScoutRecord(session_id=case["session_id"], attempt_id=case["attempt_id"], task_id=task_id,
                node_id="origin-"+task_id, owner_user_id=owner, sn="fixture-web", case_id="C1",
                status="fail", payload={}, context={"scoped_store": scoped, P.SCRIPT_STORE_KEY: "original-store"} if scoped else {},
                summary={"sealed": True}, summary_version=1, updated_at="fixture"))
            db.add(AppRegressionRun(run_id=task_id, owner_user_id=owner, status="running" if automatic else "done",
                payload={"owner_user_id": owner, "run_id": task_id, "status": "running" if automatic else "done",
                         "execution_kind": "case", "durable_reconciliation": automatic, "cases": [case]}))
        if automatic:
            with execution_user(owner):
                run_store.finish(task_id, status="done", release=False)
            with session_scope() as db:
                queued = db.get(AllureReportWork, task_id)
                assert queued is not None and queued.state == "pending" and queued.owner_user_id == owner

    fail_build = False

    def scout(record, cap, params=None, *, timeout):
        params = params or {}
        seen.append((record["task_id"], cap, params.get("report_id")))
        if cap == "report.source":
            return {**record, "report_id": "src-" + record["task_id"], "sealed": True,
                    "location": "scout_library", "sha256": digest, "size_bytes": len(data)}
        if cap == "report.file":
            return {"report_id": params["report_id"], "offset": 0, "filename": "source.zip", "total_size": len(data),
                    "bytes_read": len(data), "data_base64": base64.b64encode(data).decode(), "eof": True}
        if cap == "report.stage":
            return {"report_id": params["report_id"], "source_id": params["source_id"], "complete": True}
        assert cap == "report.build"
        if fail_build:
            raise reports.proxy.RecordReadError("evidence_temporarily_unavailable")
        if record["task_id"] == "worker-wait":
            entered.set()
            assert continue_build.wait(3)
        return {"report_id": params["report_id"], "task_id": record["task_id"], "location": "scout_library",
                "sealed": True, "kind": "allure_report", "allure_version": "3.33.0", "expected_count": 1,
                "missing_units": [], "source_count": 1, "html_sha256": digest, "html_size_bytes": len(data),
                "archive_sha256": digest, "archive_size_bytes": len(data)}

    ensure_db()
    with patch.object(reports.proxy, "_request", side_effect=scout):
        seed("persisted", automatic=True)
        with engine.connect() as conn:
            assert run_store._retention_refs(conn, ["persisted"]) == {"persisted"}
        with ThreadPoolExecutor(max_workers=6) as pool:
            old, = [x for x in pool.map(lambda _: work.claim(), range(6)) if x]
        fail_build = True
        with execution_user(owner):
            try:
                reports.generate("persisted", work=old)
            except reports.proxy.RecordReadError:
                pass
            else:
                raise AssertionError("Lost build reply became sealed publication")
            assert work.status("persisted", owner) == ({}, ("running", ""))
        assert work.retire_claims() == 1
        original_stages = len([entry for entry in seen if entry[1] == "report.stage"])
        newest = work.claim()
        assert newest["generation"] == old["generation"] and newest["lease_token"] != old["lease_token"]
        assert newest["plan"]["verified"] == ["src-persisted"]
        fail_build = False
        with execution_user(owner):
            try:
                reports.generate("persisted", work=old)
            except work.ReportClaimRetired:
                pass
            else:
                raise AssertionError("Retired Allure worker published")
            index = reports.generate("persisted", work=newest)
            assert index["sealed"] and index["report_id"] == newest["plan"]["report_id"]
            assert work.status("persisted", owner)[1] == ("done", "")
        assert len([entry for entry in seen if entry[1] == "report.stage"]) == original_stages
        with engine.connect() as conn:
            assert not run_store._retention_refs(conn, ["persisted"])
        print("PASS: terminal commit creates work, one claim wins; startup resumes same proven source/report ID and rejects retired publication")

        seed("different-store")
        assert work.backfill() == 1
        stale = work.claim()
        fail_build = True
        with execution_user(owner):
            try:
                reports.generate("different-store", work=stale)
            except reports.proxy.RecordReadError:
                pass
        assert work.retire_claims() == 1
        with session_scope() as db:
            row = db.get(ScoutRecord, "session-different-store")
            row.context = {**row.context, P.SCRIPT_STORE_KEY: "replacement-store"}
        newest = work.claim()
        with execution_user(owner):
            before = len(seen)
            try:
                reports.generate("different-store", work=newest)
            except reports.proxy.RecordReadError as exc:
                assert exc.reason_code == "record_store_changed"
                work.fail(newest, exc.reason_code, permanent=True)
            else:
                raise AssertionError("Replacement Scout store adopted old plan")
            assert len(seen) == before
        print("PASS: legacy backfill is finite and replacement source store cannot adopt existing report progress")

        seed("worker-wait")
        fail_build = False

        async def HTTP():
            from fastapi import FastAPI
            import httpx
            from mino_nexus.api import rCaseRunner

            app = FastAPI()
            app.include_router(rCaseRunner.router)
            app.dependency_overrides[rCaseRunner.current_session] = lambda: {"user_id": owner}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://fixture.invalid") as client:
                response = asyncio.create_task(client.post("/case-runner/tasks/worker-wait/allure"))
                try:
                    assert await asyncio.to_thread(entered.wait, 2)
                    for _ in range(200):
                        reports.recover_for_node("fixture-node", owner)
                    assert sum(thread.name == "allure-dispatch" for thread in threads()) == 1
                    app.dependency_overrides[rCaseRunner.current_session] = lambda: {"user_id": "foreign-owner"}
                    foreign = await client.post("/case-runner/tasks/worker-wait/allure")
                    assert foreign.status_code == 404
                finally:
                    continue_build.set()
                answer = await asyncio.wait_for(response, 3)
                assert answer.status_code == 200 and answer.json()["data"]["sealed"]
                assert reports._REPORT_WAIT_SIGNALS._active == 0

        scheduler = reports.ReportWorker().start()
        try:
            asyncio.run(HTTP())
        finally:
            continue_build.set()
            assert scheduler.close()
        print("PASS: reconnect storm only wakes one report worker; original HTTP wait returns sealed result; foreign owner denied")

        seed("http-pending")

        async def pending_HTTP():
            from fastapi import FastAPI
            import httpx
            from mino_nexus.api import rCaseRunner

            app = FastAPI()
            app.include_router(rCaseRunner.router)
            app.dependency_overrides[rCaseRunner.current_session] = lambda: {"user_id": owner}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://fixture.invalid") as client:
                with patch.object(reports, "_HTTP_WAIT_BUDGET", .03):
                    response = await client.post("/case-runner/tasks/http-pending/allure")
                assert response.status_code == 504 and response.json()["detail"] == "report_generation_pending"
                assert work.status("http-pending", owner) == ({}, ("pending", ""))
                assert reports._REPORT_WAIT_SIGNALS._active == 0

        asyncio.run(pending_HTTP())
        print("PASS: HTTP wait deadline leaves the durable report pending without returning fictitious sealed evidence")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mino-allure-report-work-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        check()
