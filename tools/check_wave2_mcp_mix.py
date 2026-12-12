#!/usr/bin/env python3
"""One owner, independent MCP sessions, real task admission, waits, reads and cancellation."""
import asyncio
from collections import Counter
import json
import os
from statistics import quantiles
import tempfile
from time import monotonic

from capture_case_run_contract import capture


async def exercise(client, token, task):
    from mino_nexus.assistant import agent_tasks
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.run import AppRegressionRun

    headers = []
    for _ in range(32):
        h = {"Authorization": "Bearer " + token}
        reply = await client.post("/mcp", headers=h, json={"id": 1, "jsonrpc": "2.0", "method": "initialize"})
        reply.raise_for_status()
        headers.append({**h, "Mcp-Session-Id": reply.headers["Mcp-Session-Id"]})
    assert len({h["Mcp-Session-Id"] for h in headers}) == 32

    async def call(i, rid, name, args):
        started = monotonic()
        response = await client.post("/mcp", headers=headers[i], json={"id": rid, "jsonrpc": "2.0",
            "method": "tools/call", "params": {"name": name, "arguments": args}})
        response.raise_for_status()
        envelope = response.json()
        assert "result" in envelope, (name, envelope)
        result = envelope["result"]
        body = json.loads(result["content"][0]["text"])
        assert not result["isError"] and body["ok"], (name, body)
        return name, body["data"], (monotonic() - started) * 1000

    for n in (8, 16, 32):
        _, snapshot, _ = await call(0, 100+n, "task_snapshot", {"task_id": task, "view": "summary"})
        version = snapshot["version"]
        if n == 32:
            owner = "fixtureowner"
            original = agent_tasks.mutate(owner, "contract-board", "event",
                {"event_id": "pause", "summary": "Pause fixture", "status": "paused"})
            assert any(link['kind'] == 'execution' and link['id'] == task for link in original['links'])
            agent_tasks.create(owner, "other-board", "Unrelated board")
            agent_tasks.mutate(owner, "other-board", "event", {"event_id": "pause", "summary": "Pause fixture", "status": "paused"})
            unrelated = await client.post("/mcp", headers=headers[0], json={"id": "wrong-board", "jsonrpc": "2.0",
                "method": "tools/call", "params": {"name": "task_cancel", "arguments": {
                    "task_id": task, "agent_task_id": "other-board"}}})
            refused = json.loads(unrelated.json()["result"]["content"][0]["text"])
            assert refused["reason_code"] == "agent_task_stop_target_not_bound" and refused["operation_started"] is False
            with session_scope() as db:
                active = db.get(AppRegressionRun, task)
                assert not active.payload.get("cancel_requested") and active.status != "cancelled"
        requests = []
        for i in range(n):
            if i == n-1 and n == 32:
                name, args = "task_cancel", {"task_id": task, "agent_task_id": "contract-board"}
            elif i % 4 == 0:
                name, args = "task_snapshot", {"task_id": task, "view": "summary"}
            elif i % 4 == 1:
                name, args = "agent_task_inbox", {"task_id": "contract-board"}
            else:
                name, args = "task_wait", {"task_id": task, "after_version": version, "timeout_sec": .2}
            requests.append(call(i, n+1, name, args))
        results = await asyncio.gather(*requests, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        assert all(row.get("task_id", task) == task for name, row, _ in results if name != "agent_task_inbox")
        control = [ms for name, _, ms in results if name != "task_wait"]
        print(json.dumps({"concurrent_sessions": n, "calls": Counter(name for name, _, _ in results),
            "control_p99_ms": round(quantiles(control, n=100, method="inclusive")[98], 2)}))
    with session_scope() as db:
        run = db.get(AppRegressionRun, task)
        assert run and (run.status == "cancelled" or run.payload.get("cancel_requested")), run.status
        assert db.query(AppRegressionRun).count() == 1
    assert agent_tasks.get("fixtureowner", "contract-board")["lifecycle_status"] == "paused"
    other = agent_tasks.get("fixtureowner", "other-board")
    _, progress, _ = await call(0, "late-running", "agent_task_event", {
        "task_id": "other-board", "event_id": "late-running", "summary": "Late progress", "status": "running",
        "expected_revision": other["revision"]})
    assert progress["lifecycle_status"] == "paused"
    _, resumed, _ = await call(1, "resume-control", "agent_task_resume", {
        "task_id": "other-board", "event_id": "resume-control", "expected_revision": progress["revision"]})
    assert resumed["lifecycle_status"] == "running"
    print("PASS: matching-revision progress stays paused; dedicated MCP resume reopens original board")
    print("PASS: paused board can cancel only its original run; unrelated same-owner cancellation did not start")
    print("PASS: mixed real ASGI controls, one durable run and original cancellation; no device execution")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="nexus-mcp-mix-") as folder:
        os.environ.update(MINO_NEXUS_DATA_DIR=folder, MINO_NEXUS_DEV_DATA_DIR=folder,
                          MINO_WORKBENCH_PUBLIC_URL="https://fixture.invalid")
        asyncio.run(capture(exercise=exercise))
