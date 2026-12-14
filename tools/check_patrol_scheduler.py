#!/usr/bin/env python3
from __future__ import annotations

import base64
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _ok_data(response):
    assert response.status_code == 200, (response.status_code, response.text)
    payload = response.json()
    assert payload["ok"] and payload["code"] == 200, payload
    return payload["data"]


def _wait_for(predicate, description: str, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for {description}")


class _FakeHttpResponse:
    def __init__(self, body: bytes = b'{"code":0}'):
        self._buf = io.BytesIO(body)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _exercise_cron_and_intervals():
    from mino_nexus.casework import patrol_store

    base = datetime(2026, 12, 14, 8, 10, 30, tzinfo=UTC)
    assert patrol_store.compute_next_run_at(base, interval_sec=0, cron_expr="*/15 * * * *") == "2026-12-14T08:15:00+00:00"

    exact = datetime(2026, 12, 14, 8, 45, 0, tzinfo=UTC)
    assert patrol_store.compute_next_run_at(exact, interval_sec=0, cron_expr="*/15 * * * *") == "2026-12-14T09:00:00+00:00"

    assert patrol_store.compute_next_run_at(base, interval_sec=0, cron_expr="30 8 * * *") == "2026-12-14T08:30:00+00:00"
    at_target = datetime(2026, 12, 14, 8, 30, 0, tzinfo=UTC)
    assert patrol_store.compute_next_run_at(at_target, interval_sec=0, cron_expr="30 8 * * *") == "2026-12-15T08:30:00+00:00"

    # Ranges, comma lists, stepped ranges, Sunday 0 vs 7, and local timezone conversion
    assert patrol_store.compute_next_run_at(base, interval_sec=0, cron_expr="0,20,40 8-10 * * 1-5") == "2026-12-14T08:20:00+00:00"
    assert patrol_store.compute_next_run_at(base, interval_sec=0, cron_expr="10-50/20 8 * * *") == "2026-12-14T08:30:00+00:00"
    sun_0 = patrol_store.compute_next_run_at(base, interval_sec=0, cron_expr="0 9 * * 0")
    sun_7 = patrol_store.compute_next_run_at(base, interval_sec=0, cron_expr="0 9 * * 7")
    assert sun_0 == sun_7 == "2026-12-20T09:00:00+00:00"

    local_plus8 = datetime(2026, 12, 14, 8, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    assert patrol_store.compute_next_run_at(local_plus8, interval_sec=0, cron_expr="30 8 * * *") == "2026-12-14T00:30:00+00:00"

    # Interval scheduling
    assert patrol_store.compute_next_run_at(base, interval_sec=1800, cron_expr="") == "2026-12-14T08:40:30+00:00"

    # Invalid cron / interval rejections
    invalid_cases = [
        (0, ""),
        (-60, ""),
        (0, "* * *"),
        (0, "* * * * * *"),
        (0, "60 * * * *"),
        (0, "* 24 * * *"),
        (0, "* * 0 * *"),
        (0, "* * 32 * *"),
        (0, "* * * 13 *"),
        (0, "* * * * 8"),
        (0, "*/0 * * * *"),
        (0, "*/-5 * * * *"),
        (0, "10-5 * * * *"),
        (0, "1,,2 * * * *"),
        (0, "abc * * * *"),
        (0, "0 0 31 2 *"),
    ]
    for interval_sec, expr in invalid_cases:
        try:
            patrol_store.compute_next_run_at(base, interval_sec=interval_sec, cron_expr=expr)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected ValueError for interval_sec={interval_sec}, cron_expr={expr!r}")


def _exercise_http_crud_overlap_and_triage(client, owner, outsider, project_id):
    from mino_nexus.casework import fabric_run_store, patrol_store
    from mino_nexus.loop import fabric_dispatch, patrol_scheduler
    from mino_nexus.resources import ccg_fabric

    # Auth guard
    assert client.get("/patrol/schedules").status_code == 401
    assert client.get("/patrol/schedules", params={"project_id": project_id}, headers=outsider).status_code == 404

    base_template = {
        "repo_url": "https://example.test/patrol-repo.git",
        "revision": "a1" * 20,
        "platform": "android",
        "device_id": "dev-android-01",
        "cases": ["smoke_login", "smoke_checkout"],
        "timeout_seconds": 600,
    }

    # Reject invalid cron via HTTP API
    bad_resp = client.post(
        "/patrol/schedules",
        headers=owner,
        json={
            "project_id": project_id,
            "name": "Bad Cron",
            "cron_expr": "99 * * * *",
            "run_template": base_template,
        },
    )
    assert bad_resp.status_code == 400, (bad_resp.status_code, bad_resp.text)

    # Create schedule via HTTP API
    created = _ok_data(client.post(
        "/patrol/schedules",
        headers=owner,
        json={
            "project_id": project_id,
            "requirement_uid": "req_patrol_01",
            "stage_tag": "prod",
            "name": "Core Checkout Patrol",
            "cron_expr": "*/15 * * * *",
            "interval_sec": 900,
            "run_template": base_template,
            "alert_policy": {
                "fail_threshold": 2,
                "notify_recovery": True,
                "webhook_url": "https://open.feishu.test/open-apis/bot/v2/hook/patrol",
                "webhook_secret": "patrol-hmac-secret",
            },
        },
    ))["schedule"]
    sid = created["id"]
    assert created["interval_sec"] == 0
    assert created["cron_expr"] == "*/15 * * * *"
    assert created["stage_tag"] == "prod"
    assert created["requirement_uid"] == "req_patrol_01"
    assert created["enabled"] is True
    assert created["last_status"] == "idle"
    assert created["alert_state"] == "ok"
    assert created["next_run_at"]

    # List schedules (both filtered and unfiltered)
    listed = _ok_data(client.get("/patrol/schedules", params={"project_id": project_id}, headers=owner))["schedules"]
    assert len(listed) == 1 and listed[0]["id"] == sid and listed[0]["recent_runs"] == []
    all_mine = _ok_data(client.get("/patrol/schedules", headers=owner))["schedules"]
    assert [s["id"] for s in all_mine] == [sid]
    assert _ok_data(client.get("/patrol/schedules", headers=outsider))["schedules"] == []

    # Update schedule (and outsider protection)
    assert client.put(f"/patrol/schedules/{sid}", headers=outsider, json={"name": "Hijack"}).status_code == 404
    updated = _ok_data(client.put(
        f"/patrol/schedules/{sid}",
        headers=owner,
        json={"name": "Core Checkout Patrol v2", "cron_expr": "", "interval_sec": 1200},
    ))["schedule"]
    assert updated["name"] == "Core Checkout Patrol v2"
    assert updated["cron_expr"] == "" and updated["interval_sec"] == 1200

    # Manual trigger + Overlap guard test
    dispatched_payloads: list[dict] = []

    def fake_start_run(owner_uid: str, payload: dict, public_base_url: str) -> dict:
        dispatched_payloads.append(dict(payload))
        run_id = f"run_{len(dispatched_payloads):03d}"
        run, _ = fabric_run_store.create_run(
            run_id,
            owner_uid,
            hashlib.sha256(payload["client_request_id"].encode()).hexdigest(),
            hashlib.sha256(b"tok").hexdigest(),
            payload,
        )
        running = fabric_run_store.update_run(run_id, expected_status="starting", status="running")
        assert running is not None
        return running

    with (
        patch.object(ccg_fabric, "is_configured", return_value=True),
        patch.object(ccg_fabric, "list_devices", return_value=[{"device_id": "dev-android-01", "platform": "android", "online": True}]),
        patch.object(fabric_dispatch, "start_run", side_effect=fake_start_run),
    ):
        first = _ok_data(client.post(f"/patrol/schedules/{sid}/trigger", headers=owner))
        assert first["dispatched"] is True
        assert first["status"] == "dispatched"
        run1 = first["run"]
        assert run1["run_id"] == "run_001"
        assert len(dispatched_payloads) == 1
        assert dispatched_payloads[0]["notify_lark"] is False
        assert dispatched_payloads[0]["client_request_id"].startswith(f"patrol-{sid}-")
        assert dispatched_payloads[0]["requirement_uid"] == "req_patrol_01"
        assert dispatched_payloads[0]["stage_tag"] == "prod"

        # Trigger again while run_001 is still running -> overlap guard triggers!
        overlap = _ok_data(client.post(f"/patrol/schedules/{sid}/trigger", headers=owner))
        assert overlap["dispatched"] is False
        assert overlap["status"] == "skipped_overlap"
        assert "Previous patrol run still active" in overlap["log"]["summary"]
        assert len(dispatched_payloads) == 1

    # Verify history & recent_runs
    history = _ok_data(client.get(f"/patrol/schedules/{sid}/history", headers=owner))["history"]
    assert len(history) == 2
    assert {item["status"] for item in history} == {"dispatched", "skipped_overlap"}
    assert client.get(f"/patrol/schedules/{sid}/history", headers=outsider).status_code == 404

    listed_after = _ok_data(client.get("/patrol/schedules", params={"project_id": project_id}, headers=owner))["schedules"]
    assert len(listed_after[0]["recent_runs"]) == 2

    # Finish run_001 so active_run_id clears cleanly, then test offline device pre-triage
    fabric_run_store.update_run("run_001", expected_status="running", status="passed", finished_at=patrol_store.now_iso())
    patrol_scheduler.on_patrol_run_settled(fabric_run_store.get_run("run_001"))

    captured_cards: list[dict] = []

    def fake_urlopen(req, **kwargs):
        captured_cards.append(json.loads(req.data.decode("utf-8")))
        return _FakeHttpResponse()

    with (
        patch.object(ccg_fabric, "is_configured", return_value=True),
        patch.object(ccg_fabric, "list_devices", return_value=[{"device_id": "other-device", "online": True}]),
        patch.object(fabric_dispatch, "start_run", side_effect=AssertionError("start_run must not be called when device is offline")),
        patch.object(patrol_scheduler, "urlopen", side_effect=fake_urlopen),
    ):
        offline_res = _ok_data(client.post(f"/patrol/schedules/{sid}/trigger", headers=owner))
        assert offline_res["dispatched"] is False
        assert offline_res["status"] == "infra_offline"
        assert offline_res["alert_sent"] is True
        assert offline_res["schedule"]["last_status"] == "infra_offline"
        assert offline_res["schedule"]["consecutive_failures"] == 0
        assert offline_res["schedule"]["alert_state"] == "ok"

    assert len(captured_cards) == 1
    infra_card = captured_cards[0]
    assert infra_card["card"]["header"]["template"] == "yellow"
    assert "7×24 巡检设备离线" in infra_card["card"]["header"]["title"]["content"]
    # Verify HMAC signature on webhook payload
    expected_sign = base64.b64encode(
        hmac.new(f"{infra_card['timestamp']}\npatrol-hmac-secret".encode("utf-8"), digestmod=hashlib.sha256).digest()
    ).decode("ascii")
    assert infra_card["sign"] == expected_sign

    # Auto-pool device bypasses offline device probe cleanly
    auto_sched = _ok_data(client.post(
        "/patrol/schedules",
        headers=owner,
        json={
            "project_id": project_id,
            "name": "Web Auto Pool Patrol",
            "interval_sec": 300,
            "run_template": {**base_template, "platform": "web", "device_id": "local:web-auto"},
        },
    ))["schedule"]
    with (
        patch.object(ccg_fabric, "is_configured", return_value=True),
        patch.object(ccg_fabric, "list_devices", return_value=[]),
        patch.object(fabric_dispatch, "start_run", side_effect=fake_start_run),
    ):
        auto_res = _ok_data(client.post(f"/patrol/schedules/{auto_sched['id']}/trigger", headers=owner))
        assert auto_res["dispatched"] is True

    # Delete auto schedule via API
    assert client.delete(f"/patrol/schedules/{auto_sched['id']}", headers=outsider).status_code == 404
    deleted = _ok_data(client.delete(f"/patrol/schedules/{auto_sched['id']}", headers=owner))
    assert deleted["deleted"] is True
    assert client.delete(f"/patrol/schedules/{auto_sched['id']}", headers=owner).status_code == 404

    return sid


def _exercise_threshold_recovery_and_quiet_hours(actor_id: str, project_id: str):
    from mino_nexus.casework import patrol_store
    from mino_nexus.loop import patrol_scheduler

    sched = patrol_store.create_schedule(
        actor_id,
        {
            "project_id": project_id,
            "name": "Threshold & Recovery Patrol",
            "interval_sec": 600,
            "run_template": {"platform": "web", "device_id": "local:web-auto"},
            "alert_policy": {
                "fail_threshold": 2,
                "notify_recovery": True,
                "webhook_url": "https://open.feishu.test/open-apis/bot/v2/hook/threshold",
                "webhook_secret": "threshold-secret",
            },
        },
    )
    sid = sched["id"]
    sent_cards: list[dict] = []

    def fake_urlopen(req, **kwargs):
        sent_cards.append(json.loads(req.data.decode("utf-8")))
        return _FakeHttpResponse()

    daytime = datetime(2026, 12, 14, 14, 0, 0, tzinfo=UTC)
    with (
        patch.dict(os.environ, {"MINO_WORKBENCH_PUBLIC_URL": "https://workbench.example.test"}),
        patch.object(patrol_scheduler, "urlopen", side_effect=fake_urlopen),
    ):
        # 1st failure -> suppressed because fail_threshold == 2
        patrol_store.update_schedule_runtime(sid, active_run_id="r_fail_1", last_run_id="r_fail_1", last_status="running")
        patrol_store.record_execution_log(sid, project_id, run_id="r_fail_1", status="dispatched")
        res1 = patrol_scheduler.on_patrol_run_settled(
            {
                "run_id": "r_fail_1",
                "client_request_id": f"patrol-{sid}-001",
                "status": "failed",
                "platform": "web",
                "device_id": "local:web-auto",
                "summary": {"passed": 1, "failed": 1, "total": 2},
                "error_message": "Checkout button assertion failed",
            },
            now_dt=daytime,
        )
        assert res1 is not None
        assert res1["consecutive_failures"] == 1
        assert res1["alert_state"] == "ok"
        assert res1["alert_sent"] is False
        assert res1["alert_action"] == "suppressed_threshold"
        assert len(sent_cards) == 0

        # 2nd consecutive failure -> triggers RED Feishu alert!
        patrol_store.update_schedule_runtime(sid, active_run_id="r_fail_2", last_run_id="r_fail_2", last_status="running")
        patrol_store.record_execution_log(sid, project_id, run_id="r_fail_2", status="dispatched")
        res2 = patrol_scheduler.on_patrol_run_settled(
            {
                "run_id": "r_fail_2",
                "client_request_id": f"patrol-{sid}-002",
                "status": "timed_out",
                "platform": "web",
                "device_id": "local:web-auto",
                "summary": {"passed": 0, "failed": 2, "total": 2},
                "error_message": "Job timed out",
            },
            now_dt=daytime,
        )
        assert res2 is not None
        assert res2["consecutive_failures"] == 2
        assert res2["alert_state"] == "alerting"
        assert res2["alert_sent"] is True
        assert res2["alert_action"] == "failure_alert"
        assert len(sent_cards) == 1
        red_card = sent_cards[0]["card"]
        assert red_card["header"]["template"] == "red"
        assert "7×24 巡检失败告警" in red_card["header"]["title"]["content"]
        assert "连续失败 2 次" in red_card["elements"][0]["text"]["content"]
        assert "https://workbench.example.test/testing/fabric/runs/r_fail_2" in red_card["elements"][0]["text"]["content"]

        # Duplicate settlement of r_fail_2 is idempotent (no double-count or duplicate alert)
        dup_res = patrol_scheduler.on_patrol_run_settled(
            {
                "run_id": "r_fail_2",
                "client_request_id": f"patrol-{sid}-002",
                "status": "timed_out",
            },
            now_dt=daytime,
        )
        assert dup_res is None
        assert len(sent_cards) == 1
        assert patrol_store.get_schedule(sid)["consecutive_failures"] == 2

        # Subsequent pass -> sends GREEN recovery card & resets counter!
        patrol_store.update_schedule_runtime(sid, active_run_id="r_pass_3", last_run_id="r_pass_3", last_status="running")
        patrol_store.record_execution_log(sid, project_id, run_id="r_pass_3", status="dispatched")
        res3 = patrol_scheduler.on_patrol_run_settled(
            {
                "run_id": "r_pass_3",
                "client_request_id": f"patrol-{sid}-003",
                "status": "passed",
                "platform": "web",
                "device_id": "local:web-auto",
                "summary": {"passed": 2, "failed": 0, "total": 2},
            },
            now_dt=daytime,
        )
        assert res3 is not None
        assert res3["consecutive_failures"] == 0
        assert res3["alert_state"] == "ok"
        assert res3["alert_sent"] is True
        assert res3["alert_action"] == "recovery"
        assert len(sent_cards) == 2
        green_card = sent_cards[1]["card"]
        assert green_card["header"]["template"] == "green"
        assert "7×24 巡检已恢复" in green_card["header"]["title"]["content"]

        # Another pass while already ok -> no duplicate recovery card
        res4 = patrol_scheduler.on_patrol_run_settled(
            {
                "run_id": "r_pass_4",
                "client_request_id": f"patrol-{sid}-004",
                "status": "passed",
                "summary": {"passed": 2, "failed": 0, "total": 2},
            },
            now_dt=daytime,
        )
        assert res4 is not None and res4["alert_sent"] is False
        assert len(sent_cards) == 2

    # Quiet hours suppression + p0_bypass_quiet=True override
    quiet_sched = patrol_store.create_schedule(
        actor_id,
        {
            "project_id": project_id,
            "name": "Quiet Hours Patrol",
            "interval_sec": 600,
            "run_template": {"platform": "ios", "device_id": "ios-01"},
            "alert_policy": {
                "fail_threshold": 1,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "p0_bypass_quiet": False,
                "webhook_url": "https://open.feishu.test/open-apis/bot/v2/hook/quiet",
            },
        },
    )
    qsid = quiet_sched["id"]
    quiet_cards: list[dict] = []

    def capture_quiet(req, **kwargs):
        quiet_cards.append(json.loads(req.data.decode("utf-8")))
        return _FakeHttpResponse()

    night_dt = datetime(2026, 12, 14, 2, 30, 0, tzinfo=UTC)
    morning_dt = datetime(2026, 12, 14, 10, 0, 0, tzinfo=UTC)
    assert patrol_scheduler.is_quiet_hours(quiet_sched["alert_policy"], night_dt) is True
    assert patrol_scheduler.is_quiet_hours(quiet_sched["alert_policy"], morning_dt) is False

    with patch.object(patrol_scheduler, "urlopen", side_effect=capture_quiet):
        # Suppressed during quiet hours (02:30 UTC in 23:00..08:00)
        q_sup = patrol_scheduler.on_patrol_run_settled(
            {"run_id": "q_fail_1", "client_request_id": f"patrol-{qsid}-1", "status": "failed"},
            now_dt=night_dt,
        )
        assert q_sup is not None
        assert q_sup["alert_sent"] is False
        assert q_sup["alert_action"] == "suppressed_quiet_hours"
        assert q_sup["alert_state"] == "ok"
        assert len(quiet_cards) == 0

        # Enable p0_bypass_quiet -> bypasses quiet hours and fires red alert!
        patrol_store.update_schedule(
            qsid,
            {
                "alert_policy": {
                    **quiet_sched["alert_policy"],
                    "p0_bypass_quiet": True,
                },
            },
        )
        q_bypass = patrol_scheduler.on_patrol_run_settled(
            {"run_id": "q_fail_2", "client_request_id": f"patrol-{qsid}-2", "status": "failed"},
            now_dt=night_dt,
        )
        assert q_bypass is not None
        assert q_bypass["alert_sent"] is True
        assert q_bypass["alert_action"] == "failure_alert"
        assert q_bypass["alert_state"] == "alerting"
        assert len(quiet_cards) == 1
        assert quiet_cards[0]["card"]["header"]["template"] == "red"


def _exercise_atomic_claim_and_daemon(actor_id: str, project_id: str):
    from mino_nexus.casework import fabric_run_store, patrol_store
    from mino_nexus.loop import fabric_dispatch, patrol_scheduler
    from mino_nexus.resources import ccg_fabric

    past_iso = patrol_store.format_utc(datetime.now(UTC) - timedelta(seconds=60))
    sched = patrol_store.create_schedule(
        actor_id,
        {
            "project_id": project_id,
            "name": "Atomic Claim Patrol",
            "interval_sec": 300,
            "next_run_at": past_iso,
            "run_template": {
                "repo_url": "https://example.test/patrol.git",
                "revision": "b2" * 20,
                "platform": "web",
                "device_id": "local:web-auto",
                "cases": ["smoke_home"],
                "public_base_url": "https://nexus.example.test",
            },
        },
    )
    sid = sched["id"]

    # Atomic claim_schedule_tick prevents double-firing on same due timestamp
    now_str = patrol_store.now_iso()
    new_next = patrol_store.compute_next_run_at(now_str, interval_sec=300, cron_expr="")
    assert patrol_store.claim_schedule_tick(sid, past_iso, new_next, now_str) is True
    assert patrol_store.claim_schedule_tick(sid, past_iso, new_next, now_str) is False

    # Now arm it due in the past and verify the daemon picks it up and stops cleanly without leaking threads
    due_past = patrol_store.format_utc(datetime.now(UTC) - timedelta(seconds=5))
    patrol_store.update_schedule(sid, {"next_run_at": due_past})

    daemon_calls: list[dict] = []

    def fake_daemon_start_run(owner_uid: str, payload: dict, public_base_url: str) -> dict:
        daemon_calls.append(dict(payload))
        run_id = f"daemon_run_{len(daemon_calls)}"
        run, _ = fabric_run_store.create_run(
            run_id,
            owner_uid,
            hashlib.sha256(payload["client_request_id"].encode()).hexdigest(),
            hashlib.sha256(b"tok").hexdigest(),
            payload,
        )
        return fabric_run_store.update_run(run_id, expected_status="starting", status="running") or run

    with (
        patch.object(ccg_fabric, "is_configured", return_value=True),
        patch.object(fabric_dispatch, "start_run", side_effect=fake_daemon_start_run),
    ):
        patrol_scheduler.start_patrol_scheduler(poll_interval=0.05)
        try:
            _wait_for(lambda: len(daemon_calls) >= 1, "daemon tick to dispatch due patrol schedule")
            stats = patrol_scheduler.patrol_scheduler_stats()
            assert stats["running"] is True
            assert stats["thread_alive"] is True
            assert stats["ticks"] >= 1
        finally:
            patrol_scheduler.stop_patrol_scheduler(timeout=3.0)

    after_stats = patrol_scheduler.patrol_scheduler_stats()
    assert after_stats["running"] is False
    assert after_stats["thread_alive"] is False
    leaked = [t for t in threading.enumerate() if t.name == "patrol-scheduler" and t.is_alive()]
    assert not leaked, f"Leaked patrol daemon threads: {leaked}"


def main():
    with tempfile.TemporaryDirectory(prefix="mino-patrol-check-") as temp:
        os.environ["MINO_NEXUS_DATA_DIR"] = temp
        os.environ["MINO_NEXUS_DEV_DATA_DIR"] = temp
        os.environ["MINO_NEXUS_CREDENTIAL_MASTER_KEY"] = base64.urlsafe_b64encode(b"1" * 32).decode("ascii")
        for key in (
            "MINO_DATABASE_URL", "DATABASE_URL", "CCG_FABRIC_URL",
            "MINO_LARK_WEBHOOK_URL", "MINO_LARK_WEBHOOK_SECRET",
            "MINO_WORKBENCH_PUBLIC_URL", "MINO_NEXUS_PUBLIC_URL", "MINO_PUBLIC_URL",
        ):
            os.environ.pop(key, None)

        import mino_nexus.startup  # noqa: F401
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from mino_nexus.api import rPatrol
        from mino_nexus.core.database import DB_PATH, close_database, ensure_db
        from mino_nexus.platform.auth_store import create_local_user, login
        from mino_nexus.resources.project_store import create_project

        assert DB_PATH == Path(temp).resolve() / "mino.db"
        ensure_db()

        def make_session(username: str):
            password = "patrol-fixture-password"
            create_local_user(username=username, password=password)
            sess = login(username=username, password=password)
            return {"Authorization": "Bearer " + sess["token"]}, sess

        owner, owner_actor = make_session("patrol-owner")
        outsider, _ = make_session("patrol-outsider")
        project_id = create_project("patrol-project", owner=owner_actor)["id"]

        app = FastAPI(title="PatrolContractCheck")
        app.include_router(rPatrol.router)

        try:
            _exercise_cron_and_intervals()
            with closing(TestClient(app)) as client:
                _exercise_http_crud_overlap_and_triage(client, owner, outsider, project_id)
            _exercise_threshold_recovery_and_quiet_hours(str(owner_actor["user_id"]), project_id)
            _exercise_atomic_claim_and_daemon(str(owner_actor["user_id"]), project_id)
        finally:
            close_database()

    print("Patrol scheduler contract checks passed: cron/interval, HTTP CRUD, overlap guard, offline triage, threshold/recovery, quiet hours, and daemon lifecycle")


if __name__ == "__main__":
    main()
