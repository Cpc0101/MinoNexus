#!/usr/bin/env python3
"""Capture a genuine MCP CallToolResult after durable admission in a disposable Nexus.

Only device/catalog/preflight inputs are synthetic. Both HTTP routes, mutation
receipts, the actual case runner, database commit and MCP projection are real.
No server socket or Scout execution is started.
"""
import argparse
import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def capture(*, exercise=None):
    import httpx
    from mino_nexus.app import app
    from mino_nexus.assistant import agent_tasks, assistant_tools, store
    from mino_nexus.core.async_util import set_main_loop
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.project import Project, App
    from mino_nexus.models.auth import User
    from mino_nexus.models.run import AppRegressionRun

    owner, project, aid, sn = "fixtureowner", "contract-project", "contract-app", "deviceA"
    with session_scope() as db:
        db.add_all([User(user_id=owner, username=owner),
                    Project(id=project, name=project, created_by=owner),
                    App(id=aid, project_id=project, name=aid, platforms="android")])
    token = store.create_mcp_token(owner, "contract fixture")["token"]
    agent_tasks.create(owner, "contract-board", "Case receipt contract", project, source="nexus_agent")
    assistant_tools.bind_app(app)
    set_main_loop(asyncio.get_running_loop())
    roster = [{"sn": sn, "platform": "android", "status": "online", "executable": True,
               "node_id": "fixturescout", "owner_user_id": owner, "node_alive": True}]
    node = SimpleNamespace(node_id="fixturescout", owner_user_id=owner, devices={sn: object()})
    cases = [{"case_id": "CASE-1", "name": "Receipt contract"}]
    with ExitStack() as stack:
        def fixture(name, **kwargs):
            stack.enter_context(patch("mino_nexus." + name, **kwargs))
        fixture("resources.node_registry.get_registry", return_value=SimpleNamespace(resolve=lambda _: (node, "")))
        fixture("resources.ui_devices.ui_devices", return_value=roster)
        fixture("resources.access_scope.require_owned_device")
        fixture("assistant.assistant_tools.resolve_args", side_effect=lambda _, args, **kw: (args, "", [], []))
        fixture("assistant.assistant_scope.resolve", side_effect=lambda args: (args, "", []))
        fixture("assistant.assistant_tools._visible_devices", return_value=roster)
        fixture("assistant.assistant_targets.compatible_devices", return_value=roster)
        fixture("casework.case_preflight.preflight", return_value={"runnable": ["CASE-1"], "blocked": []})
        fixture("casework.case_preflight.prepare_cases_for_execution", return_value=(cases, {"blocked": []}))
        fixture("resources.app_automation.list_app_cases", return_value=cases)
        fixture("resources.app_automation.get_automation_config", return_value={"env_profile": "test"})
        fixture("resources.app_automation.get_playbook", return_value={})
        fixture("resources.app_automation.package_for_app", return_value="com.example.fixture")
        fixture("platform.llm.client.resolve_regression_provider", return_value=({}, {}))
        fixture("casework.script_workspace.get_repo", return_value={})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://fixture.invalid") as client:
            headers = {"Authorization": "Bearer " + token}
            initialized = await client.post("/mcp", headers=headers,
                json={"id": 1, "jsonrpc": "2.0", "method": "initialize"})
            initialized.raise_for_status()
            headers["Mcp-Session-Id"] = initialized.headers["Mcp-Session-Id"]
            response = await client.post("/mcp", headers=headers, json={"id": 2, "jsonrpc": "2.0",
                "method": "tools/call", "params": {"name": "case_run", "arguments": {
                    "agent_task_id": "contract-board", "app_id": aid, "sn": sn,
                    "case_ids": ["CASE-1"], "client_request_id": "case-contract-request"}}})
            response.raise_for_status()
            result = response.json()["result"]
            body = json.loads(result["content"][0]["text"])
            assert not result["isError"] and body["ok"], body
            task = body["data"]["task_id"]
            with session_scope() as db:
                row = db.get(AppRegressionRun, task)
                assert row and row.owner_user_id == owner and row.run_id == body["data"]["run_id"]
            if exercise is not None:
                await exercise(client, token, task)
            return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="nexus-receipt-") as folder:
        os.environ.update(MINO_NEXUS_DATA_DIR=folder, MINO_NEXUS_DEV_DATA_DIR=folder,
                          MINO_WORKBENCH_PUBLIC_URL="https://fixture.invalid")
        result = asyncio.run(capture())
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
