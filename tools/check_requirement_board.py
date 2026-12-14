#!/usr/bin/env python3
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _ok_data(response):
    assert response.status_code == 200, (response.status_code, response.text)
    payload = response.json()
    assert payload.get("ok") is True and payload.get("code") == 200, payload
    return payload["data"]


def _assert_no_per_case_data(obj, path="root"):
    forbidden_keys = {"cases", "case_ids", "case_id", "project_cases"}
    if isinstance(obj, dict):
        for key, value in obj.items():
            assert key not in forbidden_keys, f"Forbidden per-case key '{key}' found at {path}.{key}"
            _assert_no_per_case_data(value, f"{path}.{key}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_per_case_data(item, f"{path}[{idx}]")


class _MockHttpResponse(io.BytesIO):
    def __init__(self, body: bytes = b'{"StatusCode":0,"StatusMessage":"success"}'):
        super().__init__(body)
        self.status = 200

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def _seed_fabric_run(
    owner_user_id: str,
    project_id: str,
    run_id: str,
    *,
    status: str,
    framework_status: str,
    passed: int,
    failed: int,
    total: int,
    platform: str = "web",
    revision: str = "",
) -> dict:
    from mino_nexus.casework import fabric_run_store as store

    sha = revision or ("a1b2c3d4" * 5)
    token_hash = hashlib.sha256(f"tok-{run_id}".encode()).hexdigest()
    req_digest = hashlib.sha256(f"dig-{run_id}".encode()).hexdigest()
    payload = {
        "client_request_id": f"cr-{run_id}",
        "project_id": project_id,
        "app_id": "app-demo",
        "env_name": "staging",
        "repo_url": "https://example.test/qa-scripts.git",
        "revision": sha,
        "platform": platform,
        "device_id": "local:web-1",
        "cases": [f"CASE-{i}" for i in range(1, max(1, total) + 1)],
        "notify_lark": False,
    }
    created, inserted = store.create_run(run_id, owner_user_id, req_digest, token_hash, payload)
    assert inserted, f"Expected fresh run {run_id}"
    updated = store.update_run(
        run_id,
        expected_status="starting",
        status=status,
        framework_status=framework_status,
        summary={"passed": passed, "failed": failed, "error": 0, "skipped": 0, "total": total},
        result={"cases": [{"case_id": f"CASE-{i}", "status": "passed"} for i in range(1, total + 1)]},
        finished_at=store.now(),
    )
    assert updated is not None and updated["status"] == status
    return updated


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="mino-req-board-") as temp:
        os.environ["MINO_NEXUS_DATA_DIR"] = temp
        os.environ["MINO_NEXUS_DEV_DATA_DIR"] = temp
        for key in (
            "MINO_DATABASE_URL",
            "DATABASE_URL",
            "MINO_LARK_WEBHOOK_URL",
            "MINO_LARK_WEBHOOK_SECRET",
            "MINO_WORKBENCH_PUBLIC_URL",
            "MINO_NEXUS_PUBLIC_URL",
            "MINO_PUBLIC_URL",
        ):
            os.environ.pop(key, None)

        from fastapi.testclient import TestClient
        from mino_nexus.app import create_app
        from mino_nexus.core.database import DB_PATH, close_database, ensure_db, session_scope
        from mino_nexus.platform.auth_store import create_local_user, login
        from mino_nexus.resources.project_store import create_project

        assert DB_PATH == Path(temp).resolve() / "mino.db"

        # Initialize core DB BEFORE importing requirement_delivery / requirement_board
        # to verify ensure_store_schema works cleanly on an existing DB without SQLite lock deadlock.
        ensure_db()

        from mino_nexus.api import rRequirementBoard
        from mino_nexus.casework import requirement_board
        from mino_nexus.models.requirement_delivery import RequirementStageState

        def _make_session(username: str, email: str = ""):
            password = "board-test-password"
            create_local_user(username=username, password=password, email=email)
            logged = login(username=username, password=password)
            return {"Authorization": "Bearer " + logged["token"]}, logged

        owner_headers, owner_actor = _make_session("board-owner", email="board-owner@example.test")
        outsider_headers, _outsider_actor = _make_session("board-outsider", email="board-outsider@example.test")
        project_id = create_project("Delivery Board Fixture", owner=owner_actor)["id"]

        app = create_app()
        app.include_router(rRequirementBoard.router)

        try:
            with closing(TestClient(app)) as client:
                # 1. Auth & access isolation
                assert client.get(f"/delivery-board/projects/{project_id}").status_code == 401
                assert client.get(f"/delivery-board/projects/{project_id}", headers=outsider_headers).status_code == 404

                empty_board = _ok_data(client.get(f"/delivery-board/projects/{project_id}", headers=owner_headers))
                assert len(empty_board["stages"]) == 10
                assert [s["key"] for s in empty_board["stages"]] == [
                    "kickoff", "tech_review", "case_ready", "handover", "testing",
                    "result_review", "bug_verify", "retest", "report", "release_verify",
                ]
                assert empty_board["summary"] == {
                    "total": 0,
                    "awaiting_handover": 0,
                    "in_testing": 0,
                    "blocked_bugs": 0,
                    "awaiting_release_verify": 0,
                    "completed": 0,
                }
                assert empty_board["items"] == []

                # 2. Creating a requirement auto-initializes all 10 stages
                created = _ok_data(
                    client.post(
                        f"/delivery-board/projects/{project_id}/requirements",
                        json={
                            "title": "订单支付风控升级",
                            "requirement_id": "REQ-PAY-001",
                            "source_url": "https://docs.example.test/prd/pay-001",
                            "cases_url": "https://docs.example.test/cases/pay-001",
                            "owner": "Alice",
                        },
                        headers=owner_headers,
                    )
                )
                _assert_no_per_case_data(created, "created")
                req_uid = created["requirement"]["uid"]
                assert req_uid.startswith("rq")
                assert len(created["stages"]) == 10
                assert created["stages_map"]["kickoff"]["status"] == "active"
                assert all(
                    created["stages_map"][k]["status"] == "pending"
                    for k in requirement_board.STAGE_KEYS
                    if k != "kickoff"
                )
                assert created["stages_map"]["handover"]["sub_state"] == {"reject_count": 0}
                assert created["stages_map"]["release_verify"]["sub_state"] == {
                    "pre": {"status": "pending"},
                    "prod": {"status": "pending"},
                }
                assert len(created["events"]) == 1

                # Duplicate requirement_id -> 409
                dup_resp = client.post(
                    f"/delivery-board/projects/{project_id}/requirements",
                    json={"title": "Duplicate", "requirement_id": "REQ-PAY-001"},
                    headers=owner_headers,
                )
                assert dup_resp.status_code == 409

                # 3. Updating stages + handover rejection counter
                for st_key in ("kickoff", "tech_review", "case_ready"):
                    res = _ok_data(
                        client.put(
                            f"/delivery-board/projects/{project_id}/requirements/{req_uid}/stages/{st_key}",
                            json={"status": "passed", "note": f"{st_key} 完成"},
                            headers=owner_headers,
                        )
                    )
                    assert res["stage"]["status"] == "passed"

                rej1 = _ok_data(
                    client.put(
                        f"/delivery-board/projects/{project_id}/requirements/{req_uid}/stages/handover",
                        json={"reject_handover": True, "note": "冒烟失败：下单接口500"},
                        headers=owner_headers,
                    )
                )
                assert rej1["stage"]["status"] == "blocked"
                assert rej1["stage"]["sub_state"]["reject_count"] == 1

                rej2 = _ok_data(
                    client.put(
                        f"/delivery-board/projects/{project_id}/requirements/{req_uid}/stages/handover",
                        json={"reject_handover": True, "note": "二次提测仍缺配置"},
                        headers=owner_headers,
                    )
                )
                assert rej2["stage"]["status"] == "blocked"
                assert rej2["stage"]["sub_state"]["reject_count"] == 2

                handover_ok = _ok_data(
                    client.put(
                        f"/delivery-board/projects/{project_id}/requirements/{req_uid}/stages/handover",
                        json={"status": "passed", "note": "第三次提测通过准入"},
                        headers=owner_headers,
                    )
                )
                assert handover_ok["stage"]["status"] == "passed"
                assert handover_ok["stage"]["sub_state"]["reject_count"] == 2

                # 4. Honest PASS rejection (400 when automated=passed without a real passed FabricRun)
                bad_testing = client.put(
                    f"/delivery-board/projects/{project_id}/requirements/{req_uid}/stages/testing",
                    json={"status": "passed", "verification_mode": "automated"},
                    headers=owner_headers,
                )
                assert bad_testing.status_code == 400, bad_testing.text
                assert bad_testing.json()["detail"] == "automated_stage_requires_passed_fabric_run"

                # Failed FabricRun MUST ALSO be rejected by Honest PASS
                failed_run = _seed_fabric_run(
                    owner_actor["user_id"],
                    project_id,
                    "run-testing-fail-1",
                    status="failed",
                    framework_status="completed",
                    passed=3,
                    failed=2,
                    total=5,
                )
                bad_testing_failed_run = client.put(
                    f"/delivery-board/projects/{project_id}/requirements/{req_uid}/stages/testing",
                    json={
                        "status": "passed",
                        "verification_mode": "automated",
                        "evidence_run_id": failed_run["run_id"],
                    },
                    headers=owner_headers,
                )
                assert bad_testing_failed_run.status_code == 400
                assert bad_testing_failed_run.json()["detail"] == "automated_stage_requires_passed_fabric_run"

                # Honest PASS rejection on release_verify.pre automated=passed without real passed run
                bad_pre = client.put(
                    f"/delivery-board/projects/{project_id}/requirements/{req_uid}/stages/release_verify",
                    json={
                        "sub_state": {
                            "pre": {"status": "passed", "verification_mode": "automated"},
                        },
                    },
                    headers=owner_headers,
                )
                assert bad_pre.status_code == 400, bad_pre.text
                assert bad_pre.json()["detail"] == "automated_stage_requires_passed_fabric_run"

                # Honest PASS rejection on retest automated=passed without real passed run
                bad_retest = client.put(
                    f"/delivery-board/projects/{project_id}/requirements/{req_uid}/stages/retest",
                    json={"status": "passed", "verification_mode": "automated"},
                    headers=owner_headers,
                )
                assert bad_retest.status_code == 400
                assert bad_retest.json()["detail"] == "automated_stage_requires_passed_fabric_run"

                # 5. record_fabric_run_settlement auto-advancing testing, retest, pre, prod
                settled_fail = requirement_board.record_fabric_run_settlement({
                    **failed_run,
                    "requirement_uid": req_uid,
                    "stage_tag": "testing",
                })
                assert settled_fail is not None
                assert settled_fail["stage"]["status"] == "blocked"
                assert failed_run["run_id"] in settled_fail["stage"]["evidence_run_ids"]

                passed_testing_run = _seed_fabric_run(
                    owner_actor["user_id"],
                    project_id,
                    "run-testing-pass-1",
                    status="passed",
                    framework_status="completed",
                    passed=8,
                    failed=0,
                    total=8,
                    platform="web",
                )
                settled_pass = requirement_board.record_fabric_run_settlement({
                    **passed_testing_run,
                    "requirement_uid": req_uid,
                    "stage_tag": "testing",
                })
                assert settled_pass is not None
                assert settled_pass["stage"]["status"] == "passed"
                assert settled_pass["stage"]["verification_mode"] == "automated"
                assert passed_testing_run["run_id"] in settled_pass["stage"]["evidence_run_ids"]
                assert settled_pass["event"]["event_type"] == "fabric_run"
                assert settled_pass["event"]["source_ref"]["passed"] == 8
                assert settled_pass["event"]["source_ref"]["total"] == 8

                # Pass result_review manually
                _ok_data(
                    client.put(
                        f"/delivery-board/projects/{project_id}/requirements/{req_uid}/stages/result_review",
                        json={"status": "passed", "verification_mode": "manual", "note": "结果已复核"},
                        headers=owner_headers,
                    )
                )

                # 6. Bug creation -> P0 blocks bug_verify -> verified clears blocker
                p0_res = _ok_data(
                    client.post(
                        f"/delivery-board/projects/{project_id}/requirements/{req_uid}/bugs",
                        json={
                            "title": "高额订单风控拦截失效",
                            "severity": "P0",
                            "assignee": "Bob",
                            "external_url": "https://meegle.example.test/bug/1001",
                        },
                        headers=owner_headers,
                    )
                )
                p0_id = p0_res["bug"]["id"]
                assert p0_res["bug_verify_stage"]["status"] == "blocked"
                assert p0_res["blocker_bug_count"] == 1
                assert p0_res["open_bug_count"] == 1

                p2_res = _ok_data(
                    client.post(
                        f"/delivery-board/projects/{project_id}/requirements/{req_uid}/bugs",
                        json={"title": "风控提示文案轻微截断", "severity": "P2", "assignee": "Carol"},
                        headers=owner_headers,
                    )
                )
                p2_id = p2_res["bug"]["id"]
                assert p2_res["bug_verify_stage"]["status"] == "blocked"
                assert p2_res["blocker_bug_count"] == 1
                assert p2_res["open_bug_count"] == 2

                # Generate Report v1 while P0 is open -> auto verdict MUST be no_go!
                rep_v1_res = _ok_data(
                    client.post(
                        f"/delivery-board/projects/{project_id}/requirements/{req_uid}/reports",
                        json={
                            "summary_note": "首轮回归发现 P0 阻塞缺陷",
                            "residual_risks": ["P0 风控漏洞待修复"],
                            "push_lark": False,
                        },
                        headers=owner_headers,
                    )
                )
                rep_v1 = rep_v1_res["report"]
                assert rep_v1["version"] == 1
                assert rep_v1["verdict"] == "no_go"
                assert rep_v1["lark_pushed"] is False
                assert rep_v1["snapshot"]["bug_summary"]["blocker_open"] == 1
                assert rep_v1["snapshot"]["handover_reject_count"] == 2
                _assert_no_per_case_data(rep_v1, "report_v1")

                # Verify P0 -> blocker clears, P2 still open -> bug_verify becomes active
                p0_ver = _ok_data(
                    client.patch(
                        f"/delivery-board/projects/{project_id}/requirements/{req_uid}/bugs/{p0_id}",
                        json={"status": "verified", "note": "热修已验证通过"},
                        headers=owner_headers,
                    )
                )
                assert p0_ver["blocker_bug_count"] == 0
                assert p0_ver["open_bug_count"] == 1
                assert p0_ver["bug_verify_stage"]["status"] == "active"

                # Direct list_bugs helper check
                listed_bugs = requirement_board.list_bugs(project_id, req_uid)
                assert len(listed_bugs) == 2 and listed_bugs[0]["id"] == p2_id

                # Best-effort push_lark when webhook fails / unconfigured MUST NOT fail report creation
                # Also verifies auto-verdict == "conditional" when only P2/P3 bug is open!
                rep_cond_res = _ok_data(
                    client.post(
                        f"/delivery-board/projects/{project_id}/requirements/{req_uid}/reports",
                        json={"summary_note": "仅剩 P2 轻微文案问题", "push_lark": True},
                        headers=owner_headers,
                    )
                )
                assert rep_cond_res["report"]["version"] == 2
                assert rep_cond_res["report"]["verdict"] == "conditional"
                assert rep_cond_res["lark_pushed"] is False
                assert rep_cond_res["lark_push_error"] == "lark_webhook_not_configured"

                # Close P2 -> bug_verify becomes passed
                p2_closed = _ok_data(
                    client.patch(
                        f"/delivery-board/projects/{project_id}/requirements/{req_uid}/bugs/{p2_id}",
                        json={"status": "closed"},
                        headers=owner_headers,
                    )
                )
                assert p2_closed["blocker_bug_count"] == 0
                assert p2_closed["open_bug_count"] == 0
                assert p2_closed["bug_verify_stage"]["status"] == "passed"

                # Append a Feishu message event
                ev_res = _ok_data(
                    client.post(
                        f"/delivery-board/projects/{project_id}/requirements/{req_uid}/events",
                        json={
                            "event_type": "feishu_msg",
                            "stage_key": "retest",
                            "actor_name": "Dev-Bob",
                            "actor_role": "RD",
                            "summary": "补测分支已合入预发环境",
                            "source_ref": {"message_id": "om_123456"},
                        },
                        headers=owner_headers,
                    )
                )
                assert ev_res["event"]["event_type"] == "feishu_msg"

                # Retest settlement
                retest_run = _seed_fabric_run(
                    owner_actor["user_id"],
                    project_id,
                    "run-retest-pass-1",
                    status="passed",
                    framework_status="completed",
                    passed=4,
                    failed=0,
                    total=4,
                    platform="ios",
                )
                settled_retest = requirement_board.record_fabric_run_settlement({
                    **retest_run,
                    "workflow_binding": {"requirement_uid": req_uid, "stage_tag": "retest"},
                })
                assert settled_retest is not None
                assert settled_retest["stage"]["status"] == "passed"
                assert settled_retest["stage"]["verification_mode"] == "automated"

                # 7. Generate Report v3 with mocked Lark push
                captured_lark: list[dict] = []

                def _fake_urlopen(req, **kwargs):
                    captured_lark.append({
                        "url": req.full_url,
                        "body": json.loads(req.data.decode("utf-8")),
                        "timeout": kwargs.get("timeout"),
                    })
                    return _MockHttpResponse()

                with patch.dict(
                    os.environ,
                    {
                        "MINO_LARK_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook",
                        "MINO_LARK_WEBHOOK_SECRET": "test-secret-key",
                        "MINO_WORKBENCH_PUBLIC_URL": "https://workbench.example.test",
                    },
                ), patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                    rep_v3_res = _ok_data(
                        client.post(
                            f"/delivery-board/projects/{project_id}/requirements/{req_uid}/reports",
                            json={
                                "summary_note": "全部缺陷闭环，自动化回归通过",
                                "residual_risks": [],
                                "push_lark": True,
                            },
                            headers=owner_headers,
                        )
                    )
                rep_v3 = rep_v3_res["report"]
                assert rep_v3["version"] == 3
                assert rep_v3["verdict"] == "go"
                assert rep_v3["lark_pushed"] is True
                assert rep_v3_res["lark_pushed"] is True
                assert rep_v3_res["lark_push_error"] == ""
                assert len(captured_lark) == 1
                lark_body = captured_lark[0]["body"]
                assert lark_body["msg_type"] == "interactive"
                assert lark_body["timestamp"] and lark_body["sign"]
                assert lark_body["card"]["header"]["template"] == "green"
                assert "v3" in lark_body["card"]["header"]["title"]["content"]
                _assert_no_per_case_data(rep_v3, "report_v3")

                # Verify GET /delivery-board/reports/{id} & immutability of v1
                fetched_v1 = _ok_data(client.get(f"/delivery-board/reports/{rep_v1['id']}", headers=owner_headers))["report"]
                assert fetched_v1["version"] == 1
                assert fetched_v1["verdict"] == "no_go"
                assert fetched_v1["snapshot"]["bug_summary"]["blocker_open"] == 1

                fetched_v3 = _ok_data(client.get(f"/delivery-board/reports/{rep_v3['id']}", headers=owner_headers))["report"]
                assert fetched_v3["version"] == 3
                assert fetched_v3["verdict"] == "go"
                assert fetched_v3["lark_pushed"] is True

                # Outsider cannot read report
                assert client.get(f"/delivery-board/reports/{rep_v3['id']}", headers=outsider_headers).status_code == 404

                # Pre & Prod settlement on release_verify
                pre_run = _seed_fabric_run(
                    owner_actor["user_id"],
                    project_id,
                    "run-pre-pass-1",
                    status="passed",
                    framework_status="completed",
                    passed=6,
                    failed=0,
                    total=6,
                    platform="web",
                )
                settled_pre = requirement_board.record_fabric_run_settlement({
                    **pre_run,
                    "requirement_uid": req_uid,
                    "stage_tag": "pre",
                })
                assert settled_pre is not None
                assert settled_pre["stage_key"] == "release_verify"
                assert settled_pre["stage"]["sub_state"]["pre"]["status"] == "passed"
                assert settled_pre["stage"]["sub_state"]["prod"]["status"] == "pending"
                assert settled_pre["stage"]["status"] == "active"

                # Prod automated=passed without its own run_id MUST still be rejected even after pre passed!
                bad_prod = client.put(
                    f"/delivery-board/projects/{project_id}/requirements/{req_uid}/stages/release_verify",
                    json={"sub_state": {"prod": {"status": "passed", "verification_mode": "automated"}}},
                    headers=owner_headers,
                )
                assert bad_prod.status_code == 400
                assert bad_prod.json()["detail"] == "automated_stage_requires_passed_fabric_run"

                prod_run = _seed_fabric_run(
                    owner_actor["user_id"],
                    project_id,
                    "run-prod-pass-1",
                    status="passed",
                    framework_status="completed",
                    passed=6,
                    failed=0,
                    total=6,
                    platform="web",
                )
                settled_prod = requirement_board.record_fabric_run_settlement({
                    **prod_run,
                    "requirement_uid": req_uid,
                    "stage_tag": "prod",
                })
                assert settled_prod is not None
                assert settled_prod["stage"]["sub_state"]["prod"]["status"] == "passed"
                assert settled_prod["stage"]["status"] == "passed"
                assert pre_run["run_id"] in settled_prod["stage"]["evidence_run_ids"]
                assert prod_run["run_id"] in settled_prod["stage"]["evidence_run_ids"]

                # Verify requirement detail resolves all 5 runs newest-first with zero per-case data
                detail = _ok_data(
                    client.get(f"/delivery-board/projects/{project_id}/requirements/{req_uid}", headers=owner_headers)
                )
                _assert_no_per_case_data(detail, "detail")
                assert detail["requirement"]["completed"] is True
                assert detail["requirement"]["current_stage"] == "release_verify"
                assert detail["requirement"]["handover_reject_count"] == 2
                assert len(detail["runs"]) == 5
                assert len(detail["reports"]) == 3
                assert len(detail["bugs"]) == 2
                assert len(detail["events"]) >= 11

                # Verify empty stage_tag defaults to "testing" in record_fabric_run_settlement
                default_tag_run = _seed_fabric_run(
                    owner_actor["user_id"],
                    project_id,
                    "run-default-tag-1",
                    status="passed",
                    framework_status="completed",
                    passed=2,
                    failed=0,
                    total=2,
                )
                settled_default = requirement_board.record_fabric_run_settlement({
                    **default_tag_run,
                    "requirement_uid": req_uid,
                    "stage_tag": "",
                })
                assert settled_default is not None
                assert settled_default["stage_key"] == "testing"
                assert default_tag_run["run_id"] in settled_default["stage"]["evidence_run_ids"]

                # Verify ensure_requirement_stages is idempotent
                ensured = requirement_board.ensure_requirement_stages(project_id, req_uid)
                assert len(ensured) == 10

                # 8. Board summary counts & dwell_hours across multiple lifecycle states
                # Req 2: awaiting_handover (kickoff active, backdated 5 hours to check dwell_hours)
                req2 = _ok_data(
                    client.post(
                        f"/delivery-board/projects/{project_id}/requirements",
                        json={"title": "会员等级重构", "owner": "David"},
                        headers=owner_headers,
                    )
                )
                req2_uid = req2["requirement"]["uid"]
                five_hours_ago = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
                with session_scope(immediate=True) as db:
                    row = (
                        db.query(RequirementStageState)
                        .filter_by(requirement_uid=req2_uid, stage_key="kickoff")
                        .one()
                    )
                    row.entered_at = five_hours_ago

                # Req 3: in_testing + blocked_bugs (P1 open)
                req3 = _ok_data(
                    client.post(
                        f"/delivery-board/projects/{project_id}/requirements",
                        json={"title": "优惠券叠加逻辑"},
                        headers=owner_headers,
                    )
                )
                req3_uid = req3["requirement"]["uid"]
                for st_key in ("kickoff", "tech_review", "case_ready", "handover"):
                    _ok_data(
                        client.put(
                            f"/delivery-board/projects/{project_id}/requirements/{req3_uid}/stages/{st_key}",
                            json={"status": "passed"},
                            headers=owner_headers,
                        )
                    )
                _ok_data(
                    client.post(
                        f"/delivery-board/projects/{project_id}/requirements/{req3_uid}/bugs",
                        json={"title": "满减券重复抵扣", "severity": "P1"},
                        headers=owner_headers,
                    )
                )

                # Req 4: awaiting_release_verify (stages 1..9 done, release_verify pending)
                req4 = _ok_data(
                    client.post(
                        f"/delivery-board/projects/{project_id}/requirements",
                        json={"title": "账单导出异步化"},
                        headers=owner_headers,
                    )
                )
                req4_uid = req4["requirement"]["uid"]
                for st_key in (
                    "kickoff", "tech_review", "case_ready", "handover",
                    "testing", "result_review", "bug_verify", "retest", "report",
                ):
                    _ok_data(
                        client.put(
                            f"/delivery-board/projects/{project_id}/requirements/{req4_uid}/stages/{st_key}",
                            json={"status": "passed", "verification_mode": "manual"},
                            headers=owner_headers,
                        )
                    )

                board = _ok_data(client.get(f"/delivery-board/projects/{project_id}", headers=owner_headers))
                _assert_no_per_case_data(board, "board")
                assert board["summary"] == {
                    "total": 4,
                    "awaiting_handover": 1,
                    "in_testing": 1,
                    "blocked_bugs": 1,
                    "awaiting_release_verify": 1,
                    "completed": 1,
                }
                by_uid = {item["requirement_uid"]: item for item in board["items"]}
                assert 4.8 <= by_uid[req2_uid]["dwell_hours"] <= 5.5, by_uid[req2_uid]["dwell_hours"]
                assert by_uid[req3_uid]["blocker_bug_count"] == 1
                assert by_uid[req3_uid]["current_stage"] == "testing"
                assert by_uid[req4_uid]["current_stage"] == "release_verify"
                assert by_uid[req_uid]["completed"] is True
                assert by_uid[req_uid]["latest_run"]["run_id"] == default_tag_run["run_id"]
        finally:
            close_database()

    print("[OK] Requirement 10-stage delivery board contract checks passed")


if __name__ == "__main__":
    main()
