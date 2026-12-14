#!/usr/bin/env python3
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

EXPECTED_GOLDEN_ORDER = [
    "agent_guide",
    "project_list",
    "fabric_devices",
    "fabric_run",
    "fabric_run_status",
    "fabric_runs_list",
    "fabric_run_cancel",
    "resource_account_list",
    "resource_account_otp",
]


def _assert_ascii(value, label: str) -> None:
    assert json.dumps(value, ensure_ascii=False).isascii(), f"Non-ASCII content in {label}"


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="mino-golden-primitives-") as root:
        os.environ["MINO_NEXUS_DATA_DIR"] = root
        os.environ["MINO_NEXUS_DEV_DATA_DIR"] = root
        os.environ.pop("MINO_MCP_TOOL_MODE", None)

        import mino_nexus.startup  # noqa: F401
        from mino_nexus.core.database import DB_PATH, ensure_db

        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()

        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from mino_nexus.api import rMcp
        from mino_nexus.assistant.agent_contract import AGENT_INSTRUCTIONS
        from mino_nexus.assistant.agent_guide import GUIDE_SECTIONS, agent_guide
        from mino_nexus.assistant.tool_discovery import (
            CORE_TOOLS,
            GOLDEN_TOOL_ORDER,
            GOLDEN_TOOLS,
            entry_tools,
            resolve_mcp_tool_mode,
        )
        from mino_nexus.platform.llm.repo import load_all

        load_all()

        # 1. Mode resolver contract
        assert list(GOLDEN_TOOL_ORDER) == EXPECTED_GOLDEN_ORDER
        assert GOLDEN_TOOLS == frozenset(EXPECTED_GOLDEN_ORDER)
        assert len(GOLDEN_TOOLS) == 9
        assert resolve_mcp_tool_mode() == "golden"
        assert resolve_mcp_tool_mode("") == "golden"
        assert resolve_mcp_tool_mode("unknown-mode") == "golden"
        assert resolve_mcp_tool_mode("GOLDEN") == "golden"
        assert resolve_mcp_tool_mode("progressive") == "progressive"
        assert resolve_mcp_tool_mode("FULL") == "full"

        # 2. Control-plane fast dispatch includes project_list and resource_account_list
        assert {"project_list", "resource_account_list"} <= rMcp._CONTROL_TOOLS

        # 3. Default (golden) mode _tools_payload()
        catalog = rMcp._catalog_payload()
        assert len(catalog) > 9
        _assert_ascii(catalog, "full MCP catalog")

        golden_payload = rMcp._tools_payload()
        golden_names = [row["name"] for row in golden_payload]
        assert golden_names == EXPECTED_GOLDEN_ORDER, golden_names
        assert len(golden_payload) == 9
        assert "tool_search" not in golden_names and "tool_invoke" not in golden_names
        _assert_ascii(golden_payload, "default golden MCP tools/list")

        for row in golden_payload:
            schema = row["inputSchema"]
            props = schema.get("properties") or {}
            req = schema.get("required") or []
            assert "agent_task_id" not in props, f"unexpected agent_task_id on {row['name']}"
            assert "agent_task_id" not in req, f"unexpected required agent_task_id on {row['name']}"

        # Ensure requires_task=True still keeps agent_task_id even when include_optional_task=False
        wf_init_spec = rMcp.tool_by_function_name("agent_workflow_init")
        assert wf_init_spec is not None
        wf_schema = rMcp._task_schema(wf_init_spec, include_optional_task=False)
        assert "agent_task_id" in (wf_schema.get("properties") or {})
        assert "agent_task_id" in (wf_schema.get("required") or [])

        # Unknown MINO_MCP_TOOL_MODE falls back to golden
        with patch.dict(os.environ, {"MINO_MCP_TOOL_MODE": "bogus"}):
            assert resolve_mcp_tool_mode() == "golden"
            assert [row["name"] for row in rMcp._tools_payload()] == EXPECTED_GOLDEN_ORDER

        # 4. Progressive mode returns CORE_TOOLS + entry_tools()
        entry_names = [row["name"] for row in entry_tools()]
        with patch.dict(os.environ, {"MINO_MCP_TOOL_MODE": "progressive"}):
            assert resolve_mcp_tool_mode() == "progressive"
            prog_payload = rMcp._tools_payload()
            prog_names = [row["name"] for row in prog_payload]
            assert set(prog_names) == set(CORE_TOOLS) | set(entry_names)
            assert prog_names[-len(entry_names):] == entry_names
            by_name = {row["name"]: row for row in prog_payload}
            assert "agent_task_id" in by_name["fabric_run"]["inputSchema"]["properties"]
            _assert_ascii(prog_payload, "progressive MCP tools/list")

        # 5. Full mode returns full catalog + entry_tools()
        with patch.dict(os.environ, {"MINO_MCP_TOOL_MODE": "full"}):
            assert resolve_mcp_tool_mode() == "full"
            full_payload = rMcp._tools_payload()
            assert len(full_payload) == len(catalog) + len(entry_names)
            assert [row["name"] for row in full_payload[-len(entry_names):]] == entry_names
            _assert_ascii(full_payload, "full MCP tools/list")

        # 6. agent_guide(detail="brief") & section="readiness" & full backwards compatibility
        brief = agent_guide(detail="brief")
        assert brief["detail"] == "brief"
        assert brief["mcp_tool_mode"] == "golden"
        assert list(brief["golden_tools"].keys()) == EXPECTED_GOLDEN_ORDER
        assert all(isinstance(v, str) and v.strip() for v in brief["golden_tools"].values())
        assert isinstance(brief["quick_start"], list) and len(brief["quick_start"]) == 3
        qs_text = json.dumps(brief["quick_start"], ensure_ascii=False)
        for token in ("fabric_devices", "@mino/test", "fabric_run", "fabric_run_status"):
            assert token in qs_text, f"missing {token} in quick_start"
        assert brief["fabric_tools"] == [
            "fabric_devices",
            "fabric_run",
            "fabric_run_status",
            "fabric_runs_list",
            "fabric_run_cancel",
        ]
        for preserved_key in (
            "workbench",
            "environment_boundary",
            "fabric_tools",
            "detail",
            "sections",
            "knowledge_capabilities",
        ):
            assert preserved_key in brief, f"missing preserved key {preserved_key}"
        assert set(GUIDE_SECTIONS) <= set(brief["sections"])
        brief_json = json.dumps(brief, ensure_ascii=False)
        for legacy_noise in ("agent_task_start", "agent_workflow_init", "tool_search", "Scout"):
            assert legacy_noise not in brief_json, f"unexpected legacy bureaucracy {legacy_noise} in brief guide"
        assert "MINO_MCP_TOOL_MODE=progressive" in brief["advanced_mode"]

        with patch.dict(os.environ, {"MINO_MCP_TOOL_MODE": "progressive"}):
            assert agent_guide(detail="brief")["mcp_tool_mode"] == "progressive"

        readiness = agent_guide(section="readiness")
        assert readiness["section"] == "readiness"
        assert "fabric_devices" in readiness and "open_agent_tasks" in readiness and "workbench" in readiness

        full_guide = agent_guide(detail="full")
        assert "agent_workflow" in full_guide and "testing_extensions" in full_guide
        routing_sec = agent_guide(section="routing")
        assert routing_sec["section"] == "routing" and "routing_decision" in routing_sec

        # 7. Direct MCP JSON-RPC initialize & tools/list (golden vs progressive)
        init_golden = rMcp._handle("fixture-owner", {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert init_golden is not None and "result" in init_golden
        golden_instr = init_golden["result"]["instructions"]
        _assert_ascii(golden_instr, "golden initialize instructions")
        assert "@mino/test" in golden_instr and "fabric_run" in golden_instr and "resource_account_otp" in golden_instr

        with patch.dict(os.environ, {"MINO_MCP_TOOL_MODE": "progressive"}):
            init_prog = rMcp._handle("fixture-owner", {"jsonrpc": "2.0", "id": 2, "method": "initialize"})
            assert init_prog is not None and init_prog["result"]["instructions"] == AGENT_INSTRUCTIONS

        rpc_list = rMcp._handle("fixture-owner", {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        assert rpc_list is not None
        rpc_tools = rpc_list["result"]["tools"]
        assert len(rpc_tools) == 9
        assert [row["name"] for row in rpc_tools] == EXPECTED_GOLDEN_ORDER

        # Also exercise real FastAPI /mcp endpoint with isolated fixture auth
        app = FastAPI()
        app.include_router(rMcp.router)
        headers = {"Authorization": "Bearer mino_mcp_golden_fixture"}
        with (
            patch.object(rMcp.assistant_store, "resolve_probe_token", return_value=False),
            patch.object(rMcp.assistant_store, "resolve_mcp_token", return_value="fixture-owner"),
            TestClient(app) as client,
        ):
            init_resp = client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 10, "method": "initialize"},
            )
            assert init_resp.status_code == 200, init_resp.text
            session_id = init_resp.headers["Mcp-Session-Id"]
            list_resp = client.post(
                "/mcp",
                headers={**headers, "Mcp-Session-Id": session_id},
                json={"jsonrpc": "2.0", "id": 11, "method": "tools/list"},
            )
            assert list_resp.status_code == 200, list_resp.text
            http_tools = list_resp.json()["result"]["tools"]
            assert len(http_tools) == 9
            assert [row["name"] for row in http_tools] == EXPECTED_GOLDEN_ORDER
            _assert_ascii(http_tools, "HTTP /mcp tools/list in golden mode")

        print(
            "PASS: default golden mode exposes exact 9 ASCII-English primitives without agent_task_id/discovery noise; "
            "progressive/full modes preserved; brief agent_guide & section=readiness verified; "
            "JSON-RPC + HTTP /mcp tools/list returns 9 tools."
        )
        print("Disposable temp dir fixtures only; no real mino.db, cloud, or device side effects.")


if __name__ == "__main__":
    main()
