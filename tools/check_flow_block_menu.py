#!/usr/bin/env python3
"""Offline check of block menus, scope guards and metrics; compare digest with --legacy-root."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch


def seed():
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.case import ProjectCase
    from mino_nexus.models.nav_flow_block_catalog import GLOBAL_APP_ID, NavFlowBlockCatalog
    from mino_nexus.models.nav_fsm import NavFsm, NavFsmState

    with session_scope() as db:
        # Replace bootstrap rows only in the verified disposable database.
        db.query(NavFlowBlockCatalog).delete()
        for app, bid, enabled, steps in (
            (GLOBAL_APP_ID, "fb.global.login", 1, ["base"]),
            (GLOBAL_APP_ID, "hidden", 1, ["skip"]),
            ("a", "private", 1, ["own"]),
            ("a", "disabled", 0, ["off"]),
            ("a", "empty", 1, []),
            ("b", "foreign", 1, ["other"]),
        ):
            db.add(NavFlowBlockCatalog(app_id=app, block_id=bid, enabled=enabled,
                                       steps_json=[{"id": sid} for sid in steps]))
        for version in ("v1", "draft"):
            fsm = NavFsm(app_id="a", project_id="p", version=version, meta={
                "hierarchy_calibration": {"account_id": "fixture"},
                "flow_block_overrides": [
                    {"global_block_id": "fb.global.login", "steps": [{"id": version}]},
                    {"global_block_id": "hidden", "skip_step_ids": ["skip"]},
                ]})
            db.add(fsm)
            db.flush()
            db.add(NavFsmState(fsm_id=fsm.id, state_id="page.1",
                               identify={"required": [{"any": ["50%"]}]}))
        db.add(NavFsm(app_id="uncalibrated", project_id="p", meta={"label": "__CALIBRATE__"}))
        steps = [{"block_id": "private", "exec_caps": ["x", "y"]}, {"cap": "x"}, {"cap": "y"}]
        for index, (project, app) in enumerate((("p", "a"), ("other", "a"), ("p", "a"), ("p", "b"))):
            db.add(ProjectCase(case_id=f"c{index}", project_id=project, sort_index=-index,
                               requirement_id=f"req{index}", extra={
                                   "app_id": app, "tags": ["Smoke", "Smoke"],
                                   "meta": {"step_program_keys": {"plan": {"do_program_plan": {"steps": steps}}}}}))


def snapshot():
    from mino_nexus.casework import case_store, private_blocks
    from mino_nexus.catalog import registry
    from mino_nexus.catalog.flow_block_seed import verify_referenced_blocks
    from mino_nexus.contract.binding import CONTRACT
    from mino_nexus.core.database import session_scope
    from mino_nexus.knowledge import intent_graph
    from mino_nexus.loop.block_dispatch import dispatchable_block_ids, resolve_block_steps
    from mino_nexus.models.nav_fsm import NavFsm
    from mino_nexus.navigation.atlas import nav_flow_block_catalog as blocks, nav_fsm_store as store
    from mino_nexus.resources import project_store
    from mino_nexus.runtime.menu import available_menu_brief, recovery_menu_brief

    assert store.load("a")["states"] == [] and store.read_raw("a")["states"]
    assert store.load("uncalibrated") is None and store.load("a", expected_account_id="wrong") is None
    with patch.object(project_store, "find_app", return_value={"project_id": "other"}):
        assert store.load("a") is None
    assert dispatchable_block_ids(app_id="a") == ["fb.global.login", "private"]
    assert dispatchable_block_ids(app_id="b") == ["fb.global.login", "foreign", "hidden"]
    assert resolve_block_steps("login", app_id="a") == [{"id": "base"}]
    assert resolve_block_steps("fb.global.login", app_id="a") == [{"id": "draft"}]
    refs = ["private", "empty", "disabled", "hidden", "hidden", "foreign"]
    assert verify_referenced_blocks(refs, app_id="a") == ["empty", "disabled", "hidden", "foreign"]
    ctx = SimpleNamespace(app_id="a", platform="android", connectivity_flags={})
    rules = [SimpleNamespace(platforms=["android"])]
    with patch.object(registry, "filter_capabilities", return_value=[]), \
            patch.object(registry, "list_recovery_rules", return_value=rules):
        menus = [available_menu_brief(ctx, phase=phase) for phase in ("prep", "do", "check")]
        menus.append(recovery_menu_brief(ctx))
        assert all(len(rows) == 1 and rows[0]["id"] == "run_flow_block"
                   and "fb.global.login / private" in rows[0]["summary"] for rows in menus)
        assert not available_menu_brief(ctx, kind="other") and not recovery_menu_brief(ctx, platform="ios")
        ctx.execution_contract_version = CONTRACT
        ctx.execution_binding = {"bound": True}
        ctx.execution_binding_menu = lambda phase: ["other"]
        assert available_menu_brief(ctx) == menus[0] and not recovery_menu_brief(ctx)
    cases = case_store.list_cases("p", "req2")
    assert [c["case_id"] for c in cases] == ["c2"]
    candidates = private_blocks.mine_private_blocks("p", "a")["candidates"]
    assert len(candidates) == 1 and candidates[0]["case_ids"] == ["c2", "c0"]
    intent = intent_graph.intent_for_block("private", app_id="a", project_id="p")
    assert intent["case_ids"] == ["c2", "c0"] and intent["branch_points"] == intent["executions"] == 2
    with session_scope() as db:
        db.query(NavFsm).filter_by(app_id="a", version="draft").delete()
    published = blocks.resolve_effective_steps(app_id="a", block_id="fb.global.login")
    assert published == [{"id": "v1"}]
    return [menus, cases, candidates, intent, published, blocks.list_catalog(app_id="a")]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy-root", type=Path, help="Compare with an earlier Nexus checkout")
    source = parser.parse_args().legacy_root or Path(__file__).resolve().parents[1]
    assert (source / "mino_nexus/runtime/menu.py").is_file()
    sys.path.insert(0, str(source.resolve()))
    with tempfile.TemporaryDirectory(prefix="nexus-block-menu-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup  # noqa: F401
        from mino_nexus.core import database

        if database.DB_PATH.resolve().parent != Path(root).resolve():
            raise RuntimeError("refusing non-fixture database")
        database.ensure_db()
        seed()
        digest = hashlib.sha256(json.dumps(snapshot(), sort_keys=True).encode()).hexdigest()
        print("Flow block menus, scopes and private metrics SHA-256:", digest)
