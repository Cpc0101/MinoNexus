#!/usr/bin/env python3
"""Offline task projection contracts. Compare the printed digest to --legacy-root <old checkout>."""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 1, 1, tzinfo=timezone.utc)


def render(*, legacy: bool):
    from mino_nexus.casework import run_store
    from mino_nexus.platform.identity import current_user_id, execution_user
    from mino_nexus.resources import scout_record_store

    scope = dict(task_id="task", case_id="case", session_id="session", attempt_id="attempt",
                 revision="sha", source_hash="source")
    counts = {"total": 1, "pass": 1, "fail": 0, "unknown": 0}
    sealed = dict(scope, status="pass", record_source="scout", sealed=True, assertions=counts,
                  source_coverage={"expected": 1, "missing": []},
                  test_report={"counts": dict(counts, not_run=0), "context": scope})
    examples = [
        ({"status": "pass"}, "unverified"), (sealed, "passed"),
        (dict(sealed, resource_isolated=True), "unverified"),
        (dict(sealed, execution_started="unknown"), "unverified"),
        (dict(sealed, script_path="unbound.py"), "unverified"),
        ({"status": "running"}, "pending"), ({"status": "queued"}, "pending"),
        ({"status": "product_fail"}, "failed"), ({"status": "env_blocked"}, "blocked"),
        ({"status": "skip"}, "skipped"), ({"status": "cancelled"}, "cancelled"),
        ({"status": "declined"}, "declined"),
    ]
    calls = []

    def index(task):
        calls.append((current_user_id(), task))
        return [{"session_id": "session", "summary_version": 3, "updated_at": "2026-01-01",
                 "summary": {"detail_availability": "offline"}}]

    views = []
    with execution_user("owner"), patch.object(scout_record_store, "for_task", side_effect=index), \
            patch("mino_nexus.contract.case_receipts.datetime", Clock):
        try:
            run_store.to_task_json(dict(owner_user_id="foreign", run_id="task", cases=[sealed]))
        except PermissionError:
            assert not calls and current_user_id() == "owner"
        else:
            raise AssertionError("Foreign record read succeeded")
        for raw, expected in examples:
            case = dict(raw, case_id="case", name="用例", runtime_account_selectors={"private": True},
                        steps=["read", {"capability_id": "observe"}])
            doc = dict(run_id="task", app_id="a/b", project_id="p", app_name="fixture",
                       owner_user_id="owner", status="running" if expected == "pending" else "done", cases=[case])
            original = deepcopy(doc)
            for detail in (False, True):
                calls.clear()
                task = run_store.to_task_json(doc, include_cases=detail)
                row, = task["cases"]
                assert calls == ([("owner", "task")] if "record_source" in case else [])
                assert current_user_id() == "owner" and original == doc
                assert "runtime_account_selectors" not in row and row["status"] == raw["status"]
                assert ("observability" in task) == detail
                if not legacy:
                    assert row.pop("result_status") == expected
                    assert row["resource_isolated"] is bool(case.get("resource_isolated"))
                    if not detail or "resource_isolated" not in case:
                        del row["resource_isolated"]
                views.append(task)
            with patch.object(run_store, "list_runs", return_value=[doc]), patch.object(run_store, "_count_runs", return_value=1):
                views.extend(run_store.summary_for_apps(["a/b"]))
            assert original == doc and current_user_id() == "owner"
    return views


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy-root", type=Path, help="Prior checkout without the two new public fields")
    args = parser.parse_args()
    root = args.legacy_root or Path(__file__).resolve().parents[1]
    assert (root / "mino_nexus/casework/run_store.py").is_file()
    sys.path.insert(0, str(root.resolve()))
    with tempfile.TemporaryDirectory(prefix="nexus-run-view-") as folder:
        os.environ.update(MINO_NEXUS_DATA_DIR=folder, MINO_NEXUS_DEV_DATA_DIR=folder,
                          MINO_WORKBENCH_PUBLIC_URL="https://fixture.invalid")
        views = render(legacy=args.legacy_root is not None)
        digest = hashlib.sha256(json.dumps(views, sort_keys=True).encode()).hexdigest()
        print(f"{len(views)} views; existing fields SHA-256: {digest}")
