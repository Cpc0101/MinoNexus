#!/usr/bin/env python3
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
import hmac
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
from urllib.request import HTTPHandler, ProxyHandler, build_opener
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

RUNS = "/fabric/runs"
UPSTREAM = "/api/v1/fabric"
FABRIC_TOKEN = "fixture-fabric-token"
RECEIPT = {"framework_status": "passed", "summary": {"passed": 2}, "result": {"cases": ["one", "two"]}}
RESULT_LINE = "MINO_RUNNER_RESULT_JSON:" + json.dumps(RECEIPT)
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jfV8AAAAASUVORK5CYII="
)


class FabricMock(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, *, bind=True):
        super().__init__(("127.0.0.1", 0), FabricHandler, bind_and_activate=bind)
        self.lock = threading.Lock()
        self.leases = {}
        self.jobs = {}
        self.released = set()
        self.cancelled = set()
        self.renewed = set()
        self.get_job_calls = {}
        self.overloaded_devices = set()
        self.lease_history = []


class FabricHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def handle_request(self):
        if self.headers.get("Authorization") != f"Bearer {FABRIC_TOKEN}":
            self.respond(401, {"error": {"code": "unauthorized", "message": "Wrong Fabric token"}})
            return
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length)) if length else {}
        with self.server.lock:
            status, response = self.route(self.command, self.path.removeprefix(UPSTREAM), body)
        self.respond(status, response)

    def respond(self, status, response):
        body = json.dumps(response).encode() if response is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def route(self, method, path, body):
        server = self.server
        if (method, path) == ("GET", "/devices"):
            return 200, {"devices": [{"device_id": "fixture-device", "platform": "android"}]}
        if (method, path) == ("POST", "/leases"):
            dev_id = body.get("device_id")
            if dev_id in server.overloaded_devices:
                return 429, {
                    "ok": False,
                    "code": "host_overloaded",
                    "error": "Host load above safety threshold (CPU 89.0% / limit 85%); waiting for slot release",
                    "retry_after_seconds": 1,
                }
            lease_id = f"lease-{len(server.leases) + 1}"
            server.leases[lease_id] = body
            server.lease_history.append((lease_id, body.get("client_request_id")))
            if dev_id == "federated-no-sn":
                return 201, {"lease_id": lease_id}
            if dev_id == "local:web-auto":
                return 201, {"lease_id": lease_id, "device_id": f"local:web-slot-{len(server.leases)}", "sn": f"web-slot-{len(server.leases)}"}
            return 201, {"lease_id": lease_id, "sn": "device-123"}
        if (method, path) == ("POST", "/jobs"):
            if "params" in body:
                revision = body["params"]["sha"]
            else:
                revision = body["argv"][body["argv"].index("--sha") + 1]
            if revision == "f" * 40:
                token = body["env"]["MINO_UPLOAD_TOKEN"]
                return 422, {"error": {"code": "job_rejected", "message": f"Job refused: {token}"}}
            job_id = f"job-{len(server.jobs) + 1}"
            server.jobs[job_id] = {"request": body, "status": "running"}
            return 201, {"job_id": job_id}
        if path.startswith("/leases/"):
            lease_id = path.split("/")[2]
            if method == "DELETE":
                server.released.add(lease_id)
                return 204, None
            if method == "POST" and path.endswith("/renew"):
                server.renewed.add(lease_id)
                return 200, {"lease_id": lease_id}
        if path.startswith("/jobs/"):
            job_id = path.split("/")[2]
            if method == "POST" and path.endswith("/cancel"):
                server.cancelled.add(job_id)
                job = server.jobs[job_id]
                job["attempts"] = job.get("attempts", 0) + 1
                if job.get("delayed"):
                    return 202, {"job": {"status": job["status"]}}
                job["status"] = "cancelled"
                if job.get("return_state"):
                    return 200, {"job": {"status": "cancelled"}}
                return 204, None
            if method == "GET":
                server.get_job_calls[job_id] = server.get_job_calls.get(job_id, 0) + 1
                return 200, {key: value for key, value in server.jobs[job_id].items() if key != "request"}
        return 404, {"error": {"code": "not_found", "message": "Unknown fixture route"}}

    do_GET = do_POST = do_DELETE = handle_request


@contextmanager
def mock_fabric():
    try:
        server = FabricMock()
    except PermissionError:
        from mino_nexus.resources import ccg_fabric

        with FabricMock(bind=False) as server:
            class LocalConnection(HTTPConnection):
                def connect(self):
                    self.sock, peer = socket.socketpair()
                    self.sock.settimeout(self.timeout)
                    server.process_request(peer, ("socketpair", 0))

            class LocalHttpHandler(HTTPHandler):
                def http_open(self, request):
                    return self.do_open(LocalConnection, request)

            def local_opener(*handlers):
                return build_opener(ProxyHandler({}), LocalHttpHandler(), *handlers)

            os.environ["CCG_FABRIC_URL"] = "http://127.0.0.1:1"
            with patch.object(ccg_fabric, "build_opener", local_opener):
                yield server
        return

    with server:
        os.environ["CCG_FABRIC_URL"] = f"http://127.0.0.1:{server.server_port}"
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def data(response):
    assert response.status_code == 200, (response.status_code, response.text)
    payload = response.json()
    assert payload["ok"] and payload["code"] == 200
    return payload["data"]


def wait_for(check, description):
    end = time.monotonic() + 6
    while time.monotonic() < end:
        result = check()
        if result:
            return result
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for {description}")


def exercise(client, server, owner, outsider, project_id):
    from mino_nexus.loop import fabric_dispatch
    from mino_nexus.casework import fabric_run_store as store

    assert client.get("/fabric/devices").status_code == 401
    devices = data(client.get("/fabric/devices", headers=owner))
    assert devices == {"enabled": True, "devices": [{"device_id": "fixture-device", "platform": "android"}]}

    payload = {
        "client_request_id": "first", "project_id": project_id,
        "repo_url": "https://example.test/fixture.git", "revision": "aB" * 20,
        "platform": "android", "device_id": "fixture-device", "cases": ["one", "two"],
        "base_url": "https://app.example.test", "bundle_id": "test.example.app",
    }

    assert client.post(RUNS, json=payload, headers=outsider).status_code == 404
    for changes in ({"revision": "main"}, {"revision": "g" * 40}, {"revision": "a" * 41},
                    {"cases": []}, {"cases": ["a/b"]}, {"cases": ["a"] * 65}, {"cases": ["x" * 129]},
                    {"repo_url": "/tmp/repo"}, {"repo_url": "-x"}, {"repo_url": "ssh://host/x"},
                    {"repo_url": "https://example.test/ repo"}, {"repo_url": "https://example.test/\x00"}):
        invalid = {**payload, **changes}
        assert client.post(RUNS, json=invalid, headers=owner).status_code in (400, 422)
        try:
            fabric_dispatch.start_run("fixture", invalid, "http://testserver")
        except ValueError:
            pass
        else:
            raise AssertionError(changes)
    with patch.dict(os.environ, MINO_FABRIC_ALLOW_LOCAL_REPOS="1"):
        assert fabric_dispatch.validate_repo_url("/tmp/repo") == "/tmp/repo"
    with patch.dict(os.environ, MINO_FABRIC_ALLOWED_REPOS="https://other.test/, https://allowed.test/"):
        assert client.post(RUNS, json=payload, headers=owner).status_code == 422
        assert fabric_dispatch.validate_repo_url("https://allowed.test/x")
    assert not server.leases

    def start(**changes):
        return data(client.post(RUNS, json={**payload, **changes}, headers=owner))["run"]

    def lookup(run_id):
        return data(client.get(f"{RUNS}/{run_id}", headers=owner))["run"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        runs = list(pool.map(lambda _: start(), range(4)))
    run_id = runs[0]["run_id"]
    assert all(other["run_id"] == run_id and "upload_token_hash" not in other for other in runs)
    run = lookup(run_id)
    job_id, lease_id = run["fabric_job_id"], run["fabric_lease_id"]
    assert start(platform=" ANDROID ")["run_id"] == run_id
    assert client.post(RUNS, json={**payload, "cases": ["other"]}, headers=owner).status_code == 409
    assert client.get(f"{RUNS}/{run_id}", headers=outsider).status_code == 404
    assert data(client.get(RUNS, headers=outsider))["runs"] == []
    assert data(client.get(RUNS, headers=owner, params={"project_id": "elsewhere"}))["runs"] == []
    assert [item["run_id"] for item in data(client.get(
        RUNS, headers=owner, params={"project_id": project_id}
    ))["runs"]] == [run_id]
    with server.lock:
        assert len(server.jobs) == len(server.leases) == 1
        request = server.jobs[job_id]["request"]
    assert "argv" not in request
    assert request["template"] == "mino-runner"
    assert request["params"] == {
        "run_id": run_id,
        "repo": payload["repo_url"],
        "sha": payload["revision"],
        "platform": "android",
        "cases": "one,two",
        "timeout": "3590",
        "base_url": payload["base_url"],
        "bundle_id": payload["bundle_id"],
    }
    assert "MINO_SECRETS_URL" not in request["env"]
    upload_url = request["env"]["MINO_UPLOAD_URL"]
    assert upload_url == f"http://testserver{RUNS}/{run_id}/artifacts"
    upload_path = urlsplit(upload_url).path
    token = request["env"]["MINO_UPLOAD_TOKEN"]

    def upload(blob, mime="image/png", digest=None, credential=token, name="fixture.png", path=upload_path, case="one"):
        return client.post(
            path, headers={"Authorization": f"Bearer {credential}"},
            data={"case_id": case, "name": name, "mime": mime,
                  "sha256": digest if digest is not None else hashlib.sha256(blob).hexdigest().upper()},
            files={"file": (name, blob, mime)},
        )

    assert upload(PNG, credential="wrong").status_code == 401
    assert upload(PNG, digest="0" * 64).status_code == 400
    assert upload(PNG, digest="invalid").status_code == 400
    assert upload(PNG, mime="image/gif").status_code == 400
    from mino_nexus.resources import artifact_store

    with tempfile.TemporaryFile() as oversized:
        oversized.truncate(64 * 1024 * 1024 + 1)
        try:
            artifact_store.save_artifact(run_id, "one", "oversized.png", "image/png", "0" * 64, oversized)
        except ValueError as exc:
            assert "64 MiB" in str(exc)
        else:
            raise AssertionError("Artifact exceeded the size cap")
    assert lookup(run_id)["artifacts"] == []
    artifacts = []
    for blob, mime, name in ((PNG, "image/png", "fixture.png"), (b'{"ok":true}', "application/json", "result.json")):
        artifact = data(upload(blob, mime=mime, name=name))
        assert artifact["name"] == name and artifact["mime"] == mime
        assert artifact["sha256"] == hashlib.sha256(blob).hexdigest() and artifact["size"] == len(blob)
        assert artifact["url"] == f"{upload_path}/{artifact['artifact_id']}"
        assert client.get(artifact["url"], headers=outsider).status_code == 404
        artifacts.append((artifact, blob))

    wait_for(lambda: lease_id in server.renewed, "lease renewal")
    with server.lock:
        server.jobs[job_id].update(status="succeeded", stdout_tail="runner output\n" + RESULT_LINE)
    wait_for(lambda: lease_id in server.released, "terminal lease release")
    finished = lookup(run_id)
    assert finished["status"] == finished["framework_status"] == "passed"
    assert finished["summary"] == RECEIPT["summary"] and finished["result"] == RECEIPT["result"]
    assert {a["artifact_id"] for a in finished["artifacts"]} == {a["artifact_id"] for a, _ in artifacts}
    assert data(client.post(f"{RUNS}/{run_id}/cancel", headers=owner))["run"]["status"] == "passed"

    assert upload(PNG).status_code == 401
    batch = start(client_request_id="batch", timeout_seconds=15)
    batch_job = server.jobs[batch["fabric_job_id"]]
    assert batch_job["request"]["template"] == "mino-runner"
    assert batch_job["request"]["params"]["timeout"] == "10"
    assert "argv" not in batch_job["request"]

    with patch.dict(os.environ, CCG_FABRIC_JOB_MODE="both"):
        both_run = start(client_request_id="both-mode", timeout_seconds=25)
    both_req = server.jobs[both_run["fabric_job_id"]]["request"]
    assert both_req["template"] == "mino-runner"
    assert both_req["params"]["timeout"] == "15"
    assert both_req["argv"] == [
        "fixture-runner", "--fixture", "run", "--run-id", both_run["run_id"],
        "--repo", payload["repo_url"], "--sha", payload["revision"], "--platform", "android",
        "--cases", "one,two", "--timeout", "15", "--base-url", payload["base_url"],
        "--bundle-id", payload["bundle_id"], "--device-sn", "device-123",
    ]
    with server.lock:
        server.jobs[both_run["fabric_job_id"]].update(status="succeeded", stdout_tail=RESULT_LINE)
    wait_for(lambda: both_run["fabric_lease_id"] in server.released, "both-mode settle")

    with patch.dict(os.environ, CCG_FABRIC_JOB_MODE="legacy"):
        legacy_run = start(client_request_id="legacy-mode", timeout_seconds=25)
    legacy_req = server.jobs[legacy_run["fabric_job_id"]]["request"]
    assert "template" not in legacy_req and "params" not in legacy_req
    assert legacy_req["argv"][:3] == ["fixture-runner", "--fixture", "run"]
    assert legacy_req["argv"][legacy_req["argv"].index("--device-sn") + 1] == "device-123"
    with server.lock:
        server.jobs[legacy_run["fabric_job_id"]].update(status="succeeded", stdout_tail=RESULT_LINE)
    wait_for(lambda: legacy_run["fabric_lease_id"] in server.released, "legacy-mode settle")
    large = {**RECEIPT, "result": {"cases": ["case" * 1024] * 64}}
    data(upload(json.dumps(large).encode(), mime="application/json", case="_run", name="_runner_result.json",
                credential=batch_job["request"]["env"]["MINO_UPLOAD_TOKEN"],
                path=f"{RUNS}/{batch['run_id']}/artifacts"))
    with server.lock:
        batch_job.update(status="completed", stdout_tail=RESULT_LINE[:32])
    wait_for(lambda: batch["fabric_lease_id"] in server.released, "batch receipt")
    assert lookup(batch["run_id"])["result"] == large["result"]

    failure_receipt = {**RECEIPT, "framework_status": "error"}
    for name, job_update, expected_status, expected_framework in (
        ("missing", {"status": "succeeded"}, "failed", None),
        ("malformed", {"status": "succeeded", "stdout_tail": "MINO_RUNNER_RESULT_JSON:{"}, "failed", None),
        ("failed", {"status": "failed", "stdout_tail": RESULT_LINE}, "failed", "passed"),
        ("exit-error", {"status": "completed", "exit_code": 1, "stdout_tail": RESULT_LINE}, "failed", "passed"),
        ("timeout", {"status": "timed_out"}, "timed_out", None),
        ("runner-error", {"status": "succeeded",
                          "stdout": "MINO_RUNNER_RESULT_JSON:" + json.dumps(failure_receipt)}, "failed", "error"),
    ):
        other = start(client_request_id=name)
        with server.lock:
            server.jobs[other["fabric_job_id"]].update(job_update)
        wait_for(lambda: other["fabric_lease_id"] in server.released, f"{name} lease release")
        actual = lookup(other["run_id"])
        assert actual["status"] == expected_status and actual["framework_status"] == expected_framework, actual
        assert actual["error_message"]

    rejected = client.post(RUNS, json={**payload, "client_request_id": "reject", "revision": "f" * 40},
                           headers=owner)
    assert rejected.status_code == 422 and rejected.json()["detail"]["code"] == "job_rejected"
    assert rejected.json()["detail"]["message"] == "Job refused: [redacted]"
    failed_start = start(client_request_id="reject", revision="f" * 40)
    assert failed_start["status"] == "failed" and failed_start["fabric_lease_id"] in server.released

    cancel = start(client_request_id="cancel")
    cancel_url = f"{RUNS}/{cancel['run_id']}/cancel"
    assert upload(PNG, path=f"{RUNS}/{cancel['run_id']}/artifacts").status_code == 401
    assert client.post(cancel_url, headers=outsider).status_code == 404
    for _ in range(2):
        assert data(client.post(cancel_url, headers=owner))["run"]["status"] == "cancelled"
    assert cancel["fabric_job_id"] in server.cancelled
    wait_for(lambda: cancel["fabric_lease_id"] in server.released, "204 cancellation")

    immediate = start(client_request_id="immediate")
    server.jobs[immediate["fabric_job_id"]]["return_state"] = True
    response = client.post(f"{RUNS}/{immediate['run_id']}/cancel", headers=owner)
    assert data(response)["run"]["status"] == "cancelled"
    wait_for(lambda: immediate["fabric_lease_id"] in server.released, "terminal cancel response")
    delayed = start(client_request_id="delayed")
    job = server.jobs[delayed["fabric_job_id"]]
    job["delayed"] = True
    for _ in range(2):
        response = client.post(f"{RUNS}/{delayed['run_id']}/cancel", headers=owner)
        assert data(response)["run"]["status"] == "cancelling"
    assert job["attempts"] >= 2
    time.sleep(0.1)
    assert delayed["fabric_lease_id"] not in server.released
    job["status"] = "cancelled"
    wait_for(lambda: delayed["fabric_lease_id"] in server.released, "confirmed cancellation")
    assert lookup(delayed["run_id"])["status"] == "cancelled"

    from mino_nexus.resources import ccg_fabric
    submit = ccg_fabric.start_job

    def cancel_during_submit(lease, rid, *args, **kwargs):
        response = submit(lease, rid, *args, **kwargs)
        server.jobs[response["job_id"]]["delayed"] = True
        current = store.get_run(rid)
        assert fabric_dispatch.cancel_run(current["owner_user_id"], rid)["status"] == "cancelling"
        return response

    with patch.object(ccg_fabric, "start_job", cancel_during_submit):
        race = start(client_request_id="submit-race")
    wait_for(lambda: race["fabric_job_id"] in server.cancelled, "cancel after submission")
    assert race["fabric_lease_id"] not in server.released
    server.jobs[race["fabric_job_id"]]["status"] = "cancelled"
    wait_for(lambda: race["fabric_lease_id"] in server.released, "late submission release")

    for status in ("starting", "running", "cancelling"):
        rid = "recover-" + status
        store.create_run(rid, "fixture", rid, "hash", {**payload, "client_request_id": rid})
        job_id = None if status == "starting" else rid
        if job_id:
            server.jobs[job_id] = {"status": "running", "delayed": True}
        store.update_run(rid, expected_status="starting", status=status, fabric_job_id=job_id, fabric_lease_id=rid)
    assert fabric_dispatch.recover_in_flight_runs() == 3
    starting = store.get_run("recover-starting")
    assert starting["status"] == "failed" and starting["finished_at"] and "recover-starting" in server.released
    wait_for(lambda: "recover-cancelling" in server.cancelled, "restart cancellation")
    assert "recover-cancelling" not in server.released
    server.jobs["recover-cancelling"]["status"] = "cancelled"
    wait_for(lambda: "recover-running" in server.renewed, "resumed renewal")
    with server.lock:
        server.jobs["recover-running"].update(status="completed", stdout_tail=RESULT_LINE)
    for rid, expected in (("recover-running", "passed"), ("recover-cancelling", "cancelled")):
        wait_for(lambda: rid in server.released, rid)
        assert store.get_run(rid)["status"] == expected
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope

    def seed(rid, status, job_id):
        store.create_run(rid, "fixture", rid, "hash", {**payload, "client_request_id": rid, "timeout_seconds": 12})
        store.update_run(rid, expected_status="starting", status=status, fabric_job_id=job_id, fabric_lease_id=rid)

    seed("expired", "running", "expired")
    server.jobs["expired"] = {"status": "running"}
    with session_scope() as db:
        db.execute(text("UPDATE fabric_runs SET created_at='2000-01-01T00:00:00+00:00' WHERE run_id='expired'"))
    seed("no-job", "running", None)
    seed("cancel-no-job", "cancelling", None)
    assert fabric_dispatch.recover_in_flight_runs() == 3
    wait_for(lambda: "expired" in server.released, "expired deadline")
    assert store.get_run("expired")["status"] == "timed_out"
    assert store.get_run("no-job")["status"] == "failed" and "no-job" in server.released
    assert store.get_run("cancel-no-job")["status"] == "cancelled" and "cancel-no-job" in server.released
    seed("disabled", "running", "disabled")
    seed("disabled-cancel", "cancelling", "disabled-cancel")
    with patch.object(ccg_fabric, "is_configured", return_value=False):
        assert fabric_dispatch.recover_in_flight_runs() == 2
    assert store.get_run("disabled")["error_message"] == "Server restarted without Fabric configured"
    assert store.get_run("disabled-cancel")["status"] == "cancelled" and "disabled-cancel" in server.released
    assert not store.list_in_flight_runs()
    return artifacts, token, run_id


def check_schema_upgrade(root: Path):
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from mino_nexus.casework import fabric_run_store as store
    from mino_nexus.core import database

    legacy_db = root / "legacy-fabric.sqlite"
    engine = create_engine(f"sqlite:///{legacy_db}")
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE fabric_runs (
                run_id TEXT PRIMARY KEY NOT NULL,
                client_request_id TEXT NOT NULL,
                request_digest TEXT NOT NULL,
                owner_user_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                repo_url TEXT NOT NULL,
                revision TEXT NOT NULL,
                platform TEXT NOT NULL,
                device_id TEXT NOT NULL,
                cases_json TEXT NOT NULL,
                base_url TEXT,
                bundle_id TEXT,
                parent_run_id TEXT,
                status TEXT NOT NULL,
                framework_status TEXT,
                fabric_lease_id TEXT,
                fabric_job_id TEXT,
                upload_token_hash TEXT NOT NULL,
                summary_json TEXT,
                result_json TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT,
                UNIQUE (owner_user_id, client_request_id)
            )
        """))
        conn.execute(text("""
            INSERT INTO fabric_runs (
                run_id, client_request_id, request_digest, owner_user_id, project_id,
                repo_url, revision, platform, device_id, cases_json, status,
                upload_token_hash, created_at, updated_at
            ) VALUES (
                'legacy-run', 'req-1', 'digest-1', 'owner-1', 'proj-1',
                'https://example.test/legacy.git', :sha, 'android', 'dev-1',
                '["c1"]', 'passed', 'hash-1', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00'
            )
        """), {"sha": "a" * 40})

    try:
        with patch.object(database, "engine", engine), patch.object(database, "SessionLocal", sessionmaker(bind=engine)):
            upgraded = store.get_run("legacy-run")
            assert upgraded is not None
            assert upgraded["timeout_seconds"] == 3600
            assert upgraded["app_id"] is None
            assert upgraded["env_name"] is None
            assert upgraded["account_id"] is None
            assert upgraded["app_path"] is None
            assert upgraded["desktop_driver"] is None
            assert upgraded["workflow_binding"] is None
            assert upgraded["secrets_fetched_at"] is None
            assert upgraded["notify_lark"] is True
            with engine.connect() as conn:
                cols = {row[1] for row in conn.execute(text("PRAGMA table_info(fabric_runs)")).fetchall()}
            assert {
                "timeout_seconds", "app_id", "env_name", "account_id", "notify_lark",
                "app_path", "desktop_driver", "workflow_json", "secrets_fetched_at",
            } <= cols
    finally:
        engine.dispose()


def exercise_p0_linkage_hooks_and_mcp(client, server, owner, member, outsider, actor, outsider_actor, linked_project_id):
    from sqlalchemy import text
    from mino_nexus.assistant import store as assistant_store
    from mino_nexus.casework import script_workspace
    from mino_nexus.core.database import session_scope
    from mino_nexus.loop import fabric_dispatch
    from mino_nexus.models.case import ProjectCase
    from mino_nexus.resources import pool_account_store, project_env, project_members, project_store

    project_members.add_member(linked_project_id, actor, "fabric-member@example.test")

    app_row = project_store.create_app(
        linked_project_id,
        name="DemoApp",
        platforms="android,ios,web,mac,win",
        owner=actor,
    )
    app_id = app_row["id"]
    script_workspace.save_repo(linked_project_id, "https://example.test/bound-repo.git", branch="main")

    env_doc = project_store.project_env(linked_project_id)
    env_doc["profiles"]["test"]["web"]["base_url"] = "https://test.demo.example"
    env_doc["profiles"]["pre"]["web"]["base_url"] = "https://pre.demo.example"
    env_doc["profiles"]["test"]["ios"]["bundle"] = "com.demo.ios"
    env_doc["profiles"]["test"]["android"]["package"] = "com.demo.android"
    env_doc["profiles"]["test"]["mac"]["bundle"] = "com.demo.desktop"
    env_doc["profiles"]["test"]["win"]["path"] = "/Applications/DemoDesktop.app"
    project_store.save_project_env(linked_project_id, env_doc)

    saved_acc = project_env.save_one_test_account(
        project_store.project_env(linked_project_id),
        {
            "display_name": "QA Alice",
            "username": "qa_alice",
            "password": "SuperSecretPassword!",
            "otp": "998877",
            "envs": ["test", "pre"],
            "app_ids": [app_id],
        },
        project_id=linked_project_id,
    )
    account_id = saved_acc["id"]

    with session_scope() as db:
        db.add(ProjectCase(project_id=linked_project_id, case_id="case_one", name="Login flow", platform="web", extra={}))
        db.add(ProjectCase(project_id=linked_project_id, case_id="case_two", name="Checkout flow", platform="web", extra={}))

    assert client.get("/fabric/project-defaults", params={"project_id": linked_project_id}).status_code == 401
    assert client.get("/fabric/project-defaults", params={"project_id": linked_project_id}, headers=outsider).status_code == 404
    member_defaults = data(client.get(
        "/fabric/project-defaults",
        params={"project_id": linked_project_id, "app_id": app_id},
        headers=member,
    ))
    assert member_defaults["project_id"] == linked_project_id
    assert member_defaults["repo_url"] == "https://example.test/bound-repo.git"
    assert member_defaults["default_branch"] == "main"
    assert member_defaults["latest_revision"] == ""
    defaults = data(client.get(
        "/fabric/project-defaults",
        params={"project_id": linked_project_id, "app_id": app_id},
        headers=owner,
    ))
    assert defaults["project_id"] == linked_project_id
    assert defaults["repo_url"] == "https://example.test/bound-repo.git"
    assert defaults["default_branch"] == "main"
    assert defaults["latest_revision"] == ""
    assert defaults["lark_configured"] is False
    assert len(defaults["apps"]) == 1 and defaults["apps"][0]["id"] == app_id
    assert defaults["apps"][0]["repo_url"] == "https://example.test/bound-repo.git"
    assert defaults["apps"][0]["default_branch"] == "main"
    assert defaults["apps"][0]["bundle_id"] in {"com.demo.ios", "com.demo.android"}
    assert defaults["apps"][0]["app_path"] == "/Applications/DemoDesktop.app"
    env_by_name = {item["name"]: item for item in defaults["environments"]}
    assert env_by_name["test"]["base_url"] == "https://test.demo.example" and env_by_name["test"]["is_default"] is True
    assert env_by_name["pre"]["base_url"] == "https://pre.demo.example" and env_by_name["pre"]["is_default"] is False
    assert len(defaults["accounts"]) == 1
    assert defaults["accounts"][0] == {"id": account_id, "label": "QA Alice", "env": "test", "status": "available"}
    assert "SuperSecretPassword!" not in json.dumps(defaults) and "998877" not in json.dumps(defaults)
    assert {c["case_id"] for c in defaults["cases"]} == {"case_one", "case_two"}

    for bad_fields in (
        {"platform": "symbian"},
        {"platform": "desktop", "desktop_driver": "bogus-driver"},
        {"platform": "web", "desktop_driver": "invalid"},
    ):
        bad_resp = client.post(RUNS, headers=owner, json={
            "client_request_id": f"bad-{bad_fields['platform']}-{bad_fields.get('desktop_driver', '')}",
            "project_id": linked_project_id,
            "revision": "11111111" * 5,
            "device_id": "fixture-device",
            "cases": ["case_one"],
            **bad_fields,
        })
        assert bad_resp.status_code == 400, (bad_fields, bad_resp.status_code, bad_resp.text)

    desktop_explicit = data(client.post(RUNS, headers=owner, json={
        "client_request_id": "desktop-explicit-1",
        "project_id": linked_project_id,
        "app_id": app_id,
        "env_name": "test",
        "revision": "deadbeef" * 5,
        "platform": "desktop",
        "device_id": "federated-no-sn",
        "cases": ["case_one"],
        "app_path": "/Applications/CustomElectron.app",
        "desktop_driver": "electron",
        "notify_lark": False,
    }))["run"]
    assert desktop_explicit["platform"] == "desktop"
    assert desktop_explicit["app_path"] == "/Applications/CustomElectron.app"
    assert desktop_explicit["desktop_driver"] == "electron"
    assert desktop_explicit["bundle_id"] == "com.demo.desktop"
    with server.lock:
        desk_req = server.jobs[desktop_explicit["fabric_job_id"]]["request"]
    assert desk_req["template"] == "mino-runner" and "argv" not in desk_req
    assert desk_req["params"]["platform"] == "desktop"
    assert desk_req["params"]["app_path"] == "/Applications/CustomElectron.app"
    assert desk_req["params"]["desktop_driver"] == "electron"
    assert desk_req["params"]["bundle_id"] == "com.demo.desktop"
    with session_scope() as db:
        desk_row = dict(db.execute(
            text("SELECT platform, app_path, desktop_driver, bundle_id FROM fabric_runs WHERE run_id = :id"),
            {"id": desktop_explicit["run_id"]},
        ).mappings().one())
    assert desk_row == {
        "platform": "desktop",
        "app_path": "/Applications/CustomElectron.app",
        "desktop_driver": "electron",
        "bundle_id": "com.demo.desktop",
    }
    with server.lock:
        server.jobs[desktop_explicit["fabric_job_id"]].update(status="succeeded", stdout_tail=RESULT_LINE)
    wait_for(lambda: desktop_explicit["fabric_lease_id"] in server.released, "desktop explicit settle")

    desktop_auto = data(client.post(RUNS, headers=owner, json={
        "client_request_id": "desktop-auto-1",
        "project_id": linked_project_id,
        "app_id": app_id,
        "env_name": "test",
        "revision": "cafebabe" * 5,
        "platform": "desktop",
        "device_id": "fixture-device",
        "cases": ["case_one"],
        "desktop_driver": "auto",
        "notify_lark": False,
    }))["run"]
    assert desktop_auto["app_path"] == "/Applications/DemoDesktop.app"
    assert desktop_auto["bundle_id"] == "com.demo.desktop"
    assert desktop_auto["desktop_driver"] == "auto"
    with server.lock:
        server.jobs[desktop_auto["fabric_job_id"]].update(status="succeeded", stdout_tail=RESULT_LINE)
    wait_for(lambda: desktop_auto["fabric_lease_id"] in server.released, "desktop auto settle")

    after_desktop_defaults = data(client.get(
        "/fabric/project-defaults", params={"project_id": linked_project_id}, headers=owner,
    ))
    assert after_desktop_defaults["latest_revision"] == "cafebabe" * 5

    lark_requests: list[tuple[str, dict]] = []

    class _MockLarkResp:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self, *_args):
            return b'{"code":0}'

    def _fake_urlopen(req, **kwargs):
        assert kwargs.get("timeout") == 8
        lark_requests.append((req.full_url, json.loads(req.data.decode("utf-8"))))
        return _MockLarkResp()

    lark_secret = "fixture-feishu-hmac-secret"
    with patch.dict(os.environ, {
        "MINO_LARK_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/fixture",
        "MINO_LARK_WEBHOOK_SECRET": lark_secret,
        "MINO_WORKBENCH_PUBLIC_URL": "https://workbench.example.test",
    }), patch.object(fabric_dispatch, "urlopen", side_effect=_fake_urlopen):
        assert fabric_dispatch.resolve_lark_webhook_config(actor["user_id"]) == (
            "https://open.feishu.cn/open-apis/bot/v2/hook/fixture", lark_secret,
        )
        assert fabric_dispatch.resolve_lark_webhook_url(actor["user_id"]) == (
            "https://open.feishu.cn/open-apis/bot/v2/hook/fixture"
        )
        defaults_lark = data(client.get(
            "/fabric/project-defaults", params={"project_id": linked_project_id}, headers=owner,
        ))
        assert defaults_lark["lark_configured"] is True

        linked_run = data(client.post(RUNS, headers=owner, json={
            "client_request_id": "linked-1",
            "project_id": linked_project_id,
            "app_id": app_id,
            "env_name": "pre",
            "revision": "12345678" * 5,
            "platform": "web",
            "device_id": "fixture-device",
            "cases": ["case_one", "case_two"],
            "account_id": account_id,
            "notify_lark": True,
        }))["run"]
        assert linked_run["repo_url"] == "https://example.test/bound-repo.git"
        assert linked_run["base_url"] == "https://pre.demo.example"
        assert linked_run["app_id"] == app_id and linked_run["env_name"] == "pre"
        assert linked_run["account_id"] == account_id and linked_run["notify_lark"] is True

        with server.lock:
            job_req = server.jobs[linked_run["fabric_job_id"]]["request"]
        # Credentials must never be placed in the CCG job environment.
        for forbidden in (
            "MINO_ACCOUNT_ID", "MINO_ACCOUNT_USERNAME", "MINO_ACCOUNT_EMAIL",
            "MINO_ACCOUNT_PHONE", "MINO_ACCOUNT_PASSWORD", "MINO_ACCOUNT_OTP",
        ):
            assert forbidden not in job_req["env"], (forbidden, job_req["env"])
        assert "SuperSecretPassword!" not in json.dumps(job_req)
        assert "998877" not in json.dumps(job_req)
        secrets_url = job_req["env"]["MINO_SECRETS_URL"]
        assert secrets_url == f"http://testserver{RUNS}/{linked_run['run_id']}/secrets"
        secrets_path = urlsplit(secrets_url).path
        run_token = job_req["env"]["MINO_UPLOAD_TOKEN"]
        assert client.post(secrets_path).status_code == 401
        assert client.post(secrets_path, headers={"Authorization": "Bearer wrong-token"}).status_code == 401
        secrets_resp = client.post(secrets_path, headers={"Authorization": f"Bearer {run_token}"})
        assert secrets_resp.headers.get("cache-control") == "no-store"
        secrets_data = data(secrets_resp)
        assert secrets_data == {
            "account": {
                "id": account_id,
                "username": "qa_alice",
                "password": "SuperSecretPassword!",
                "otp": "998877",
            },
        }
        # Second fetch must be rejected (one-time delivery).
        assert client.post(secrets_path, headers={"Authorization": f"Bearer {run_token}"}).status_code == 409
        # Secret redaction must recover account secrets from the active lease even after restart.
        recovered_secrets = fabric_dispatch.fabric_params.run_secret_values(linked_run)
        assert "SuperSecretPassword!" in recovered_secrets and "998877" in recovered_secrets
        with session_scope() as db:
            raw_row = dict(db.execute(
                text("SELECT * FROM fabric_runs WHERE run_id = :id"),
                {"id": linked_run["run_id"]},
            ).mappings().one())
        assert "SuperSecretPassword!" not in json.dumps(raw_row, default=str)
        assert "998877" not in json.dumps(raw_row, default=str)
        assert raw_row["secrets_fetched_at"] is not None

        leased_defaults = data(client.get(
            "/fabric/project-defaults", params={"project_id": linked_project_id}, headers=owner,
        ))
        assert leased_defaults["accounts"][0]["status"] == "leased"
        conflict_resp = client.post(RUNS, headers=owner, json={
            "client_request_id": "linked-conflict",
            "project_id": linked_project_id,
            "app_id": app_id,
            "env_name": "pre",
            "revision": "12345678" * 5,
            "platform": "web",
            "device_id": "fixture-device",
            "cases": ["case_one"],
            "account_id": account_id,
        })
        assert conflict_resp.status_code == 409, conflict_resp.text

        mixed_receipt = {
            "framework_status": "completed",
            "summary": {"total": 2, "passed": 1, "failed": 1, "error": 0, "skipped": 0},
            "result": {
                "cases": [
                    {"case_id": "case_one", "status": "passed"},
                    {"case_id": "case_two", "status": "failed", "error": "assertion mismatch"},
                ],
            },
        }
        with server.lock:
            server.jobs[linked_run["fabric_job_id"]].update(
                status="completed",
                stdout_tail="MINO_RUNNER_RESULT_JSON:" + json.dumps(mixed_receipt),
            )
        wait_for(lambda: linked_run["fabric_lease_id"] in server.released, "linked run settle")
        wait_for(lambda: len(lark_requests) == 1, "lark notification delivery")

        settled = data(client.get(f"{RUNS}/{linked_run['run_id']}", headers=owner))["run"]
        assert settled["status"] == "failed" and settled["error_message"] is None
        acc_after = pool_account_store.get_account(linked_project_id, account_id)
        assert not (acc_after.get("lease") or {}).get("run_id")
        with session_scope() as db:
            c1 = db.query(ProjectCase).filter_by(project_id=linked_project_id, case_id="case_one").one()
            c2 = db.query(ProjectCase).filter_by(project_id=linked_project_id, case_id="case_two").one()
            assert c1.extra["last_fabric_run"]["status"] == "passed"
            assert c1.extra["last_fabric_run"]["run_id"] == linked_run["run_id"]
            assert c2.extra["last_fabric_run"]["status"] == "failed"
            assert "assertion mismatch" in c2.extra["last_fabric_run"]["error"]
        hook_url, card_body = lark_requests[0]
        assert hook_url == "https://open.feishu.cn/open-apis/bot/v2/hook/fixture"
        assert card_body["msg_type"] == "interactive"
        ts = card_body.get("timestamp")
        assert isinstance(ts, str) and ts.isdigit()
        expected_sign = base64.b64encode(
            hmac.new(f"{ts}\n{lark_secret}".encode("utf-8"), digestmod=hashlib.sha256).digest()
        ).decode("ascii")
        assert card_body.get("sign") == expected_sign
        card_json = json.dumps(card_body, ensure_ascii=False)
        assert lark_secret not in card_json
        assert "失败" in card_json and "bound-repo@12345678" in card_json
        assert "通过 1 / 失败 1 / 总计 2" in card_json
        assert f"https://workbench.example.test/testing/fabric/runs/{linked_run['run_id']}" in card_json

        isolated_run = data(client.post(RUNS, headers=owner, json={
            "client_request_id": "linked-timeout",
            "project_id": linked_project_id,
            "app_id": app_id,
            "env_name": "test",
            "revision": "abcdef01" * 5,
            "platform": "web",
            "device_id": "fixture-device",
            "cases": ["case_one"],
            "account_id": account_id,
            "notify_lark": False,
        }))["run"]
        with server.lock:
            server.jobs[isolated_run["fabric_job_id"]].update(status="timed_out")
        wait_for(lambda: isolated_run["fabric_lease_id"] in server.released, "isolated timeout settle")
        timed_out = data(client.get(f"{RUNS}/{isolated_run['run_id']}", headers=owner))["run"]
        assert timed_out["status"] == "timed_out"
        acc_iso = pool_account_store.get_account(linked_project_id, account_id)
        assert (acc_iso.get("lease") or {}).get("run_id") == isolated_run["run_id"]
        assert len(lark_requests) == 1
        pool_account_store.clear_leases_for_run(linked_project_id, isolated_run["run_id"])

    with patch.dict(os.environ, {
        "MINO_LARK_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/down",
    }), patch.object(fabric_dispatch, "urlopen", side_effect=OSError("network down")):
        resilient_run = data(client.post(RUNS, headers=owner, json={
            "client_request_id": "linked-lark-error",
            "project_id": linked_project_id,
            "revision": "22334455" * 5,
            "platform": "web",
            "device_id": "fixture-device",
            "cases": ["case_one"],
            "notify_lark": True,
        }))["run"]
        with server.lock:
            server.jobs[resilient_run["fabric_job_id"]].update(status="succeeded", stdout_tail=RESULT_LINE)
        wait_for(lambda: resilient_run["fabric_lease_id"] in server.released, "lark error resilience")
        assert data(client.get(f"{RUNS}/{resilient_run['run_id']}", headers=owner))["run"]["status"] == "passed"

    owner_mcp_token = assistant_store.create_mcp_token(actor["user_id"], "fabric-check-owner")["token"]
    outsider_mcp_token = assistant_store.create_mcp_token(outsider_actor["user_id"], "fabric-check-outsider")["token"]
    owner_mcp = {"Authorization": f"Bearer {owner_mcp_token}"}
    outsider_mcp = {"Authorization": f"Bearer {outsider_mcp_token}"}
    rpc_seq = 0

    def mcp_call(tool_name, arguments, headers=owner_mcp):
        nonlocal rpc_seq
        rpc_seq += 1
        resp = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": f"fabric-mcp-{rpc_seq}", "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        })
        assert resp.status_code == 200, (resp.status_code, resp.text)
        result = resp.json()["result"]
        return result, json.loads(result["content"][0]["text"])

    search_res, search_body = mcp_call("tool_search", {"query": "fabric", "limit": 10})
    assert not search_res["isError"]
    found_names = {item["name"] for item in search_body["items"]}
    assert {"fabric_devices", "fabric_run", "fabric_run_status", "fabric_runs_list", "fabric_run_cancel"} <= found_names

    dev_res, dev_body = mcp_call("fabric_devices", {})
    assert not dev_res["isError"] and dev_body["ok"] is True
    assert dev_body["data"]["enabled"] is True and len(dev_body["data"]["devices"]) == 1

    denied_res, denied_body = mcp_call("fabric_run", {
        "project_id": linked_project_id,
        "revision": "33445566" * 5,
        "platform": "web",
        "device_id": "fixture-device",
        "cases": ["case_one"],
    }, headers=outsider_mcp)
    assert denied_res["isError"] is True and denied_body["code"] == "not_found"

    run_res, run_body = mcp_call("fabric_run", {
        "project_id": linked_project_id,
        "app_id": app_id,
        "env_name": "test",
        "revision": "33445566" * 5,
        "platform": "web",
        "device_id": "fixture-device",
        "cases": ["case_one"],
        "notify_lark": False,
    })
    assert not run_res["isError"] and run_body["ok"] is True, run_body
    mcp_run = run_body["data"]
    mcp_run_id = mcp_run["run_id"]
    assert mcp_run["client_request_id"].startswith("mcp-")
    assert mcp_run["repo_url"] == "https://example.test/bound-repo.git"
    assert mcp_run["base_url"] == "https://test.demo.example"

    with server.lock:
        mcp_upload_token = server.jobs[mcp_run["fabric_job_id"]]["request"]["env"]["MINO_UPLOAD_TOKEN"]
    up_resp = client.post(
        f"{RUNS}/{mcp_run_id}/artifacts",
        headers={"Authorization": f"Bearer {mcp_upload_token}"},
        data={"case_id": "case_one", "name": "mcp.png", "mime": "image/png",
              "sha256": hashlib.sha256(PNG).hexdigest()},
        files={"file": ("mcp.png", PNG, "image/png")},
    )
    assert up_resp.status_code == 200, up_resp.text
    status_res, status_body = mcp_call("fabric_run_status", {"run_id": mcp_run_id})
    assert not status_res["isError"] and status_body["ok"] is True
    assert status_body["data"]["run_id"] == mcp_run_id
    assert len(status_body["data"]["artifacts"]) == 1
    assert status_body["data"]["artifacts"][0]["url"].startswith(f"{RUNS}/{mcp_run_id}/artifacts/")

    list_res, list_body = mcp_call("fabric_runs_list", {"project_id": linked_project_id, "limit": 1})
    assert not list_res["isError"] and list_body["ok"] is True
    assert len(list_body["data"]["runs"]) == 1

    cancel_res, cancel_body = mcp_call("tool_invoke", {
        "name": "fabric_run_cancel",
        "arguments": {"run_id": mcp_run_id},
    })
    assert not cancel_res["isError"] and cancel_body["ok"] is True, cancel_body
    assert cancel_body["data"]["status"] == "cancelled"
    wait_for(lambda: mcp_run["fabric_lease_id"] in server.released, "mcp cancel lease release")

    mcp_desk_res, mcp_desk_body = mcp_call("fabric_run", {
        "project_id": linked_project_id,
        "revision": "44556677" * 5,
        "platform": "desktop",
        "device_id": "fixture-device",
        "cases": ["case_one"],
        "app_path": "/Applications/McpDesktop.app",
        "desktop_driver": "mac2",
        "notify_lark": False,
    })
    assert not mcp_desk_res["isError"] and mcp_desk_body["ok"] is True, mcp_desk_body
    mcp_desk_run = mcp_desk_body["data"]
    assert mcp_desk_run["platform"] == "desktop"
    assert mcp_desk_run["app_path"] == "/Applications/McpDesktop.app"
    assert mcp_desk_run["desktop_driver"] == "mac2"
    with server.lock:
        mcp_desk_req = server.jobs[mcp_desk_run["fabric_job_id"]]["request"]
    assert mcp_desk_req["template"] == "mino-runner" and "argv" not in mcp_desk_req
    assert mcp_desk_req["params"]["app_path"] == "/Applications/McpDesktop.app"
    assert mcp_desk_req["params"]["desktop_driver"] == "mac2"
    with server.lock:
        server.jobs[mcp_desk_run["fabric_job_id"]].update(status="succeeded", stdout_tail=RESULT_LINE)
    wait_for(lambda: mcp_desk_run["fabric_lease_id"] in server.released, "mcp desktop run settle")
    return app_id, account_id


def exercise_callback_reconciler_and_storage(client, server, owner, linked_project_id, app_id, account_id):
    from sqlalchemy import text
    from mino_nexus.core import database
    from mino_nexus.loop import fabric_dispatch
    from mino_nexus.models.case import ProjectCase
    from mino_nexus.resources import pool_account_store

    lark_pushes: list[dict] = []

    class _MockLarkResp:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self, *_args):
            return b'{"code":0}'

    def _fake_urlopen(req, **_kwargs):
        lark_pushes.append(json.loads(req.data.decode("utf-8")))
        return _MockLarkResp()

    cb_secret = "fixture-callback-hmac-secret"
    with patch.dict(os.environ, {
        "CCG_FABRIC_RECONCILE_INTERVAL": "60",
        "CCG_FABRIC_CALLBACK_SECRET": cb_secret,
        "MINO_LARK_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/cb",
        "MINO_WORKBENCH_PUBLIC_URL": "https://workbench.example.test",
    }), patch.object(fabric_dispatch, "urlopen", side_effect=_fake_urlopen):
        cb_run = data(client.post(RUNS, headers=owner, json={
            "client_request_id": "callback-bearer-1",
            "project_id": linked_project_id,
            "app_id": app_id,
            "env_name": "test",
            "revision": "33445566" * 5,
            "platform": "web",
            "device_id": "fixture-device",
            "cases": ["case_one"],
            "account_id": account_id,
            "notify_lark": True,
        }))["run"]
        cb_rid = cb_run["run_id"]
        cb_job_id = cb_run["fabric_job_id"]
        with server.lock:
            cb_env = server.jobs[cb_job_id]["request"]["env"]
        assert cb_env["MINO_CALLBACK_URL"] == f"http://testserver{RUNS}/{cb_rid}/callback"
        cb_token = cb_env["MINO_UPLOAD_TOKEN"]
        cb_path = f"{RUNS}/{cb_rid}/callback"

        assert client.post(cb_path, json={"status": "completed"}).status_code == 401
        assert client.post(
            cb_path,
            headers={"Authorization": "Bearer wrong-token"},
            json={"status": "completed"},
        ).status_code == 401
        assert client.post(
            cb_path,
            headers={"Authorization": f"Bearer {cb_token}"},
            json={"job_id": "wrong-job-id", "status": "completed"},
        ).status_code == 409

        hb = data(client.post(
            cb_path,
            headers={"Authorization": f"Bearer {cb_token}"},
            json={"job_id": cb_job_id, "status": "running"},
        ))
        assert hb["settled"] is False and hb["already_settled"] is False
        assert hb["run"]["status"] == "running"

        inline_receipt = {
            "framework_status": "completed",
            "summary": {"total": 1, "passed": 1, "failed": 0, "error": 0, "skipped": 0},
            "result": {
                "cases": [
                    {"case_id": "case_one", "status": "passed", "note": "leaked SuperSecretPassword!"},
                ],
            },
        }
        settled_resp = data(client.post(
            cb_path,
            headers={"Authorization": f"Bearer {cb_token}"},
            json={"job_id": cb_job_id, "status": "completed", "exit_code": 0, "receipt": inline_receipt},
        ))
        assert settled_resp["settled"] is True and settled_resp["already_settled"] is False
        assert settled_resp["run"]["status"] == "passed"
        assert settled_resp["run"]["framework_status"] == "completed"
        assert "SuperSecretPassword!" not in json.dumps(settled_resp["run"])
        assert "[redacted]" in json.dumps(settled_resp["run"]["result"])
        assert cb_run["fabric_lease_id"] in server.released
        assert server.get_job_calls.get(cb_job_id, 0) == 0
        acc_after = pool_account_store.get_account(linked_project_id, account_id)
        assert not (acc_after.get("lease") or {}).get("run_id")
        wait_for(lambda: len(lark_pushes) == 1, "callback lark notification")
        with database.session_scope() as db:
            c1 = db.query(ProjectCase).filter_by(project_id=linked_project_id, case_id="case_one").one()
            assert c1.extra["last_fabric_run"]["run_id"] == cb_rid
            assert c1.extra["last_fabric_run"]["status"] == "passed"

        dup = data(client.post(
            cb_path,
            headers={"Authorization": f"Bearer {cb_token}"},
            json={"job_id": cb_job_id, "status": "completed", "exit_code": 0, "receipt": inline_receipt},
        ))
        assert dup["settled"] is False and dup["already_settled"] is True
        time.sleep(0.05)
        assert len(lark_pushes) == 1

        hmac_run = data(client.post(RUNS, headers=owner, json={
            "client_request_id": "callback-hmac-1",
            "project_id": linked_project_id,
            "revision": "44556677" * 5,
            "platform": "web",
            "device_id": "fixture-device",
            "cases": ["case_one"],
            "notify_lark": False,
        }))["run"]
        hmac_rid = hmac_run["run_id"]
        hmac_job_id = hmac_run["fabric_job_id"]
        hmac_path = f"{RUNS}/{hmac_rid}/callback"
        raw_payload = json.dumps({
            "job_id": hmac_job_id,
            "status": "failed",
            "exit_code": 2,
            "error_message": "Runner crashed on node",
        }).encode("utf-8")
        stale_ts = str(int(time.time()) - 600)
        stale_sig = "sha256=" + hmac.new(
            cb_secret.encode("utf-8"), f"{stale_ts}.".encode("utf-8") + raw_payload, hashlib.sha256,
        ).hexdigest()
        assert client.post(
            hmac_path,
            content=raw_payload,
            headers={"Content-Type": "application/json", "X-Fabric-Timestamp": stale_ts, "X-Fabric-Signature": stale_sig},
        ).status_code == 401
        now_ts = str(int(time.time()))
        assert client.post(
            hmac_path,
            content=raw_payload,
            headers={"Content-Type": "application/json", "X-Fabric-Timestamp": now_ts, "X-Fabric-Signature": "sha256=deadbeef"},
        ).status_code == 401
        valid_sig = "sha256=" + hmac.new(
            cb_secret.encode("utf-8"), f"{now_ts}.".encode("utf-8") + raw_payload, hashlib.sha256,
        ).hexdigest()
        hmac_res = data(client.post(
            hmac_path,
            content=raw_payload,
            headers={"Content-Type": "application/json", "X-Fabric-Timestamp": now_ts, "X-Fabric-Signature": valid_sig},
        ))
        assert hmac_res["settled"] is True
        assert hmac_res["run"]["status"] == "failed"
        assert hmac_res["run"]["error_message"] == "Runner crashed on node"
        assert hmac_run["fabric_lease_id"] in server.released
        assert server.get_job_calls.get(hmac_job_id, 0) == 0

    concurrent_runs = []
    for idx in range(4):
        run = data(client.post(RUNS, headers=owner, json={
            "client_request_id": f"shared-reconciler-{idx}",
            "project_id": linked_project_id,
            "revision": "55667788" * 5,
            "platform": "web",
            "device_id": "fixture-device",
            "cases": ["case_one"],
            "notify_lark": False,
        }))["run"]
        concurrent_runs.append(run)
    stats = fabric_dispatch.reconciler_stats()
    assert stats["tracked_runs"] == 4 and stats["thread_alive"] is True
    reconciler_threads = [t for t in threading.enumerate() if t.name == "fabric-reconciler" and t.is_alive()]
    assert len(reconciler_threads) == 1
    for idx, run in enumerate(concurrent_runs):
        jid = run["fabric_job_id"]
        if idx % 2 == 0:
            with server.lock:
                tok = server.jobs[jid]["request"]["env"]["MINO_UPLOAD_TOKEN"]
            data(client.post(
                f"{RUNS}/{run['run_id']}/callback",
                headers={"Authorization": f"Bearer {tok}"},
                json={"job_id": jid, "status": "succeeded", "receipt": RECEIPT},
            ))
        else:
            with server.lock:
                server.jobs[jid].update(status="succeeded", stdout_tail=RESULT_LINE)
    for run in concurrent_runs:
        wait_for(lambda lid=run["fabric_lease_id"]: lid in server.released, f"shared reconciler settle {run['run_id']}")
    wait_for(lambda: fabric_dispatch.reconciler_stats()["tracked_runs"] == 0, "reconciler drained")

    assert database.is_sqlite() is True
    assert database.database_backend() == "sqlite"
    with patch.dict(os.environ, {"MINO_DATABASE_URL": "postgres://user:pass@db.internal:5432/mino"}):
        assert database._resolve_database_url() == "postgresql://user:pass@db.internal:5432/mino"
    with database.session_scope(immediate=True) as db:
        run_cols = database.table_columns(db, "fabric_runs")
        art_cols = database.table_columns(db, "fabric_artifacts")
        assert {"run_id", "status", "upload_token_hash", "app_path", "desktop_driver"} <= run_cols
        assert {"run_id", "artifact_id", "storage_backend", "status"} <= art_cols
        assert db.execute(text("SELECT 1")).scalar_one() == 1

    # Queueing on 429 host_overloaded + release-triggered FIFO dequeue + cancel + timeout.
    with patch.dict(os.environ, {
        "CCG_FABRIC_QUEUE_POLL_INTERVAL": "10",
        "CCG_FABRIC_QUEUE_TIMEOUT": "30",
    }):
        # Start an active web run first so releasing it wakes up the queue immediately (well before 10s poll).
        active_web = data(client.post(RUNS, headers=owner, json={
            "client_request_id": "queue-active-1",
            "project_id": linked_project_id,
            "revision": "66778899" * 5,
            "platform": "web",
            "device_id": "local:web-auto",
            "cases": ["case_one"],
            "notify_lark": False,
        }))["run"]
        assert active_web["status"] == "running" and active_web["device_id"] == "local:web-auto"

        with server.lock:
            server.overloaded_devices.add("local:web-auto")
            history_before = len(server.lease_history)

        queued_1 = data(client.post(RUNS, headers=owner, json={
            "client_request_id": "queue-wait-1",
            "project_id": linked_project_id,
            "revision": "66778899" * 5,
            "platform": "web",
            "device_id": "local:web-auto",
            "cases": ["case_one"],
            "account_id": account_id,
            "notify_lark": False,
        }))["run"]
        queued_2 = data(client.post(RUNS, headers=owner, json={
            "client_request_id": "queue-wait-2",
            "project_id": linked_project_id,
            "revision": "66778899" * 5,
            "platform": "web",
            "device_id": "local:web-auto",
            "cases": ["case_one"],
            "notify_lark": False,
        }))["run"]
        queued_cancel = data(client.post(RUNS, headers=owner, json={
            "client_request_id": "queue-cancel-3",
            "project_id": linked_project_id,
            "revision": "66778899" * 5,
            "platform": "web",
            "device_id": "local:web-auto",
            "cases": ["case_one"],
            "notify_lark": False,
        }))["run"]
        assert queued_1["status"] == "queued" and "85%" in (queued_1["error_message"] or "")
        assert queued_2["status"] == "queued" and queued_cancel["status"] == "queued"
        # Account lease must NOT be held while waiting in queue!
        acc_queued = pool_account_store.get_account(linked_project_id, account_id)
        assert not (acc_queued.get("lease") or {}).get("run_id")
        # Oversized callback (>2MiB) rejected with 413, and callback on a queued run rejected with 409.
        assert client.post(
            f"{RUNS}/{queued_1['run_id']}/callback",
            content=b"x" * (2 * 1024 * 1024 + 16),
            headers={"Content-Type": "application/json"},
        ).status_code == 413
        with patch.dict(os.environ, {"CCG_FABRIC_CALLBACK_SECRET": cb_secret}):
            q_raw = json.dumps({"status": "completed"}).encode("utf-8")
            q_ts = str(int(time.time()))
            q_sig = "sha256=" + hmac.new(
                cb_secret.encode("utf-8"), f"{q_ts}.".encode("utf-8") + q_raw, hashlib.sha256,
            ).hexdigest()
            assert client.post(
                f"{RUNS}/{queued_1['run_id']}/callback",
                content=q_raw,
                headers={"Content-Type": "application/json", "X-Fabric-Timestamp": q_ts, "X-Fabric-Signature": q_sig},
            ).status_code == 409
        assert fabric_dispatch.reconciler_stats()["queued_runs"] == 3

        # Cancel a queued run directly without remote RPC.
        cancelled_q = data(client.post(f"{RUNS}/{queued_cancel['run_id']}/cancel", headers=owner))["run"]
        assert cancelled_q["status"] == "cancelled"
        assert fabric_dispatch.reconciler_stats()["queued_runs"] == 2

        # Clear overload and settle active_web via callback -> release immediately wakes FIFO queue!
        with server.lock:
            server.overloaded_devices.discard("local:web-auto")
            active_tok = server.jobs[active_web["fabric_job_id"]]["request"]["env"]["MINO_UPLOAD_TOKEN"]
        data(client.post(
            f"{RUNS}/{active_web['run_id']}/callback",
            headers={"Authorization": f"Bearer {active_tok}"},
            json={"job_id": active_web["fabric_job_id"], "status": "succeeded", "receipt": RECEIPT},
        ))

        wait_for(
            lambda: (
                data(client.get(f"{RUNS}/{queued_1['run_id']}", headers=owner))["run"]["status"] == "running"
                and data(client.get(f"{RUNS}/{queued_2['run_id']}", headers=owner))["run"]["status"] == "running"
            ),
            "FIFO queued runs auto-dispatched on slot release",
        )
        with server.lock:
            new_leases = server.lease_history[history_before:]
        assert [cid for _, cid in new_leases[:2]] == [queued_1["run_id"], queued_2["run_id"]]
        for q_run in (queued_1, queued_2):
            cur = data(client.get(f"{RUNS}/{q_run['run_id']}", headers=owner))["run"]
            with server.lock:
                tok = server.jobs[cur["fabric_job_id"]]["request"]["env"]["MINO_UPLOAD_TOKEN"]
            data(client.post(
                f"{RUNS}/{q_run['run_id']}/callback",
                headers={"Authorization": f"Bearer {tok}"},
                json={"job_id": cur["fabric_job_id"], "status": "succeeded", "receipt": RECEIPT},
            ))
            wait_for(lambda lid=cur["fabric_lease_id"]: lid in server.released, f"queued run settle {q_run['run_id']}")

    # Queue timeout check.
    with patch.dict(os.environ, {
        "CCG_FABRIC_QUEUE_POLL_INTERVAL": "0.05",
        "CCG_FABRIC_QUEUE_TIMEOUT": "0.12",
    }):
        with server.lock:
            server.overloaded_devices.add("local:web-auto")
        try:
            q_timeout = data(client.post(RUNS, headers=owner, json={
                "client_request_id": "queue-timeout-1",
                "project_id": linked_project_id,
                "revision": "66778899" * 5,
                "platform": "web",
                "device_id": "local:web-auto",
                "cases": ["case_one"],
                "notify_lark": False,
            }))["run"]
            assert q_timeout["status"] == "queued"
            wait_for(
                lambda: data(client.get(f"{RUNS}/{q_timeout['run_id']}", headers=owner))["run"]["status"] == "timed_out",
                "queued run timeout",
            )
        finally:
            with server.lock:
                server.overloaded_devices.discard("local:web-auto")
    wait_for(
        lambda: fabric_dispatch.reconciler_stats()["queued_runs"] == 0
        and fabric_dispatch.reconciler_stats()["tracked_runs"] == 0,
        "reconciler completely drained after queue checks",
    )


def exercise_workflow_verification_loop(client, server, owner, actor, linked_project_id, app_id):
    from mino_nexus.assistant import agent_task_projection
    from mino_nexus.contract.quality import digest
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.agent_task import AgentTask
    from mino_nexus.models.case_source import CaseSource, CaseSourceRead, CaseSourceRow
    from mino_nexus.models.case_source_snapshot import CaseSourceSnapshot
    from mino_nexus.platform.identity import execution_user

    uid = str(actor["user_id"])
    at = "2026-12-14T09:00:00Z"
    source_id = "src-fabric-wf-1"
    read_id = "read-fabric-wf-1"
    units = ["WF-001", "WF-002"]
    cfg = {"url": "https://docs.example.test/sheets/wf1", "spreadsheet_token": "tok-wf1",
           "sheet_id": "sheet-wf1", "range": "A1:E3"}
    rows = [
        {"number": "WF-001", "position": {"sheet_id": "sheet-wf1", "row": 2},
         "fields": {"name": "Login", "precondition": "Active account", "steps_raw": "1. Open login\n2. Submit",
                    "expected_raw": "1. Home page renders\n2. User name visible"}},
        {"number": "WF-002", "position": {"sheet_id": "sheet-wf1", "row": 3},
         "fields": {"name": "Checkout", "precondition": "Item in cart", "steps_raw": "1. Click pay",
                    "expected_raw": "1. Order confirmation shown"}},
    ]
    content_hash = digest(sorted((r["number"], digest(r["fields"])) for r in rows))
    with session_scope() as db:
        db.add(CaseSource(
            source_id=source_id, project_id=linked_project_id, owner_user_id=uid,
            kind="sheets", generation=1, configuration=cfg, content_digest=content_hash,
            failures=0, last_receipt={},
        ))
        for item in rows:
            db.add(CaseSourceRow(
                source_id=source_id, external_case_no=item["number"], case_id="case-" + item["number"],
                content_digest=digest(item["fields"]), source_position=item["position"],
                detached=0, retired_candidate=0,
            ))
        receipt = {
            "source_id": source_id, "read_id": read_id, "generation": 1, "units": units,
            "content_hash": content_hash, "rows": len(rows), "changed_case_ids": [],
            "retired_candidates": [], "jobs": [], "complete": True, "empty_snapshot": False,
        }
        db.add(CaseSourceRead(
            read_id=read_id, source_id=source_id,
            generation=1, status="succeeded", receipt=receipt, created_at=at, finished_at=at,
        ))
        db.add(CaseSourceSnapshot(
            read_id=read_id, project_id=linked_project_id, source_id=source_id, generation=1,
            content_hash=content_hash, configuration=cfg, rows=rows, created_at=at,
        ))

    def wf_post(wf_id, op, body):
        return client.post(f"/assistant/workflows/{wf_id}/{op}", json=body, headers=owner)

    def wf_get(wf_id):
        return data(client.get(f"/assistant/workflows/{wf_id}", headers=owner))

    # 1. Initialize workflow with web + desktop targets (both WF-001 and WF-002 require web AND desktop).
    init_res = wf_post("wf-fabric-pass", "init", {
        "scope": "Verify WF-001 and WF-002 via Fabric",
        "source_read_id": read_id,
        "target_matrix": [
            {"app_id": app_id, "platform": "web", "environment": "test", "surface": "", "build": "",
             "case_ids": ["WF-001", "WF-002"]},
            {"app_id": app_id, "platform": "desktop", "environment": "test", "surface": "", "build": "",
             "case_ids": ["WF-001", "WF-002"]},
        ],
    })
    assert init_res.status_code == 200, init_res.text
    init_view = data(init_res)
    assert init_view["coverage"]["obligations"]["counts"]["total"] >= 3
    assert init_view["coverage"]["testing_closed"] is False

    # Link an AgentTask to verify agent_task_projection reads Fabric runs.
    with session_scope() as db:
        db.add(AgentTask(
            owner_user_id=uid, task_id="agent-task-fabric-wf", project_id=linked_project_id,
            revision=1, updated_at=at,
            state={"task_id": "agent-task-fabric-wf", "status": "running", "intent": "full",
                   "links": [{"kind": "workflow", "id": "wf-fabric-pass", "relation": "scope"}]},
        ))

    sha = "55667788" * 5
    base_run = {
        "project_id": linked_project_id, "app_id": app_id, "env_name": "test",
        "revision": sha, "platform": "web", "device_id": "fixture-device",
        "cases": ["WF-001"], "notify_lark": False,
        "workflow": {"workflow_id": "wf-fabric-pass"},
    }

    # 2. Invalid workflow bindings must be rejected before creating a lease.
    leases_before = len(server.leases)
    for bad in (
        {"client_request_id": "wf-bad-1", "workflow": {"workflow_id": "missing-wf"}},
        {"client_request_id": "wf-bad-2", "env_name": None},
        {"client_request_id": "wf-bad-3", "cases": ["WF-999"]},
        {"client_request_id": "wf-bad-4", "platform": "android"},
        {"client_request_id": "wf-bad-5", "env_name": "pre"},
    ):
        resp = client.post(RUNS, json={**base_run, **bad}, headers=owner)
        assert resp.status_code == 400, (bad, resp.status_code, resp.text)
    assert len(server.leases) == leases_before

    def settle_job(run, receipt_doc, job_status="succeeded", exit_code=0):
        with server.lock:
            server.jobs[run["fabric_job_id"]].update(
                status=job_status, exit_code=exit_code,
                stdout_tail="MINO_RUNNER_RESULT_JSON:" + json.dumps(receipt_doc),
            )
        wait_for(lambda: run["fabric_lease_id"] in server.released, f"settle {run['run_id']}")

    # 3. Admit run1 for WF-001 (web), reject finish while in-flight, and reject 0-assertion PASS.
    run1 = data(client.post(RUNS, json={**base_run, "client_request_id": "wf-run-1"}, headers=owner))["run"]
    assert run1["workflow_binding"]["workflow_id"] == "wf-fabric-pass"
    assert run1["run_id"] in wf_get("wf-fabric-pass")["task_contexts"]

    # Authoring + verification start for WF-001.
    assert wf_post("wf-fabric-pass", "start", {
        "attempt_id": "att-a1", "unit": "WF-001", "stage": "authoring", "action": "write spec",
    }).status_code == 200
    assert wf_post("wf-fabric-pass", "finish", {
        "attempt_id": "att-a1", "outcome": "complete", "evidence": ["native/tests/WF-001.spec.ts"],
    }).status_code == 200
    assert wf_post("wf-fabric-pass", "start", {
        "attempt_id": "att-v1", "unit": "WF-001", "stage": "verification", "action": "verify WF-001",
    }).status_code == 200

    # While run1 is still running, finish(complete) must fail.
    pending_finish = wf_post("wf-fabric-pass", "finish", {
        "attempt_id": "att-v1", "outcome": "complete", "task_id": run1["run_id"],
    })
    assert pending_finish.status_code == 422 and "formal_verification_requires_complete_evidence" in pending_finish.text, (
        pending_finish.status_code, pending_finish.text,
    )

    # Honest PASS guard: passed case with empty assertions[] must NOT verify!
    settle_job(run1, {
        "schema_version": 1, "run_id": run1["run_id"], "revision": sha, "platform": "web",
        "framework_status": "completed",
        "summary": {"total": 1, "passed": 1, "failed": 0, "skipped": 0, "error": 0},
        "cases": [{"case_id": "WF-001", "status": "passed", "duration_ms": 100,
                   "assertions": [], "errors": [], "artifacts": []}],
    })
    no_assert_finish = wf_post("wf-fabric-pass", "finish", {
        "attempt_id": "att-v1", "outcome": "complete", "task_id": run1["run_id"],
    })
    assert no_assert_finish.status_code == 422 and "formal_verification_requires_complete_evidence" in no_assert_finish.text, (
        no_assert_finish.status_code, no_assert_finish.text,
    )
    view_no_assert = wf_get("wf-fabric-pass")
    assert view_no_assert["execution_receipts"]["WF-001"][0]["reason_code"] == "fabric_no_effective_assertions"

    # 4. Run2 for WF-001 passes on web with real expect() assertions.
    run2 = data(client.post(RUNS, json={**base_run, "client_request_id": "wf-run-2"}, headers=owner))["run"]
    settle_job(run2, {
        "schema_version": 1, "run_id": run2["run_id"], "revision": sha, "platform": "web",
        "framework_status": "completed",
        "summary": {"total": 1, "passed": 1, "failed": 0, "skipped": 0, "error": 0},
        "cases": [{"case_id": "WF-001", "status": "passed", "duration_ms": 210,
                   "assertions": [{"title": "expect(home).toBeVisible()", "passed": True, "line": 14, "error": None}],
                   "errors": [], "artifacts": [{"artifact_id": "art-wf1"}]}],
    })
    # Superseded run1 must be rejected even though run2 passed web.
    superseded = wf_post("wf-fabric-pass", "finish", {
        "attempt_id": "att-v1", "outcome": "complete", "task_id": run1["run_id"],
    })
    assert superseded.status_code == 422 and "formal_verification_superseded_attempt" in superseded.text, (
        superseded.status_code, superseded.text,
    )

    # Multi-target completeness: WF-001 passed web, but desktop target is not yet run -> MUST STILL FAIL!
    partial_target = wf_post("wf-fabric-pass", "finish", {
        "attempt_id": "att-v1", "outcome": "complete", "task_id": run2["run_id"],
    })
    assert partial_target.status_code == 422 and "formal_verification_requires_complete_evidence" in partial_target.text, (
        partial_target.status_code, partial_target.text,
    )

    # Now pass WF-001 on desktop -> both targets verified, finish(complete) succeeds!
    run2_desk = data(client.post(RUNS, json={
        **base_run, "client_request_id": "wf-run-2-desk", "platform": "desktop",
        "cases": ["WF-001"], "desktop_driver": "auto",
    }, headers=owner))["run"]
    settle_job(run2_desk, {
        "schema_version": 1, "run_id": run2_desk["run_id"], "revision": sha, "platform": "desktop",
        "framework_status": "completed",
        "summary": {"total": 1, "passed": 1, "failed": 0, "skipped": 0, "error": 0},
        "cases": [{"case_id": "WF-001", "status": "passed", "duration_ms": 220,
                   "assertions": [{"title": "expect(desktopHome).toBeVisible()", "passed": True, "line": 18, "error": None}],
                   "errors": [], "artifacts": []}],
    })
    done_wf1 = data(wf_post("wf-fabric-pass", "finish", {
        "attempt_id": "att-v1", "outcome": "complete", "task_id": run2_desk["run_id"],
    }))
    assert done_wf1["disposition"] == "verified"
    assert sorted(done_wf1["evidence"]) == sorted([
        f"fabric:{run2['run_id']}:WF-001", f"fabric:{run2_desk['run_id']}:WF-001",
    ])
    assert done_wf1["coverage"]["formal_verified"] == 1
    assert done_wf1["coverage"]["testing_closed"] is False

    # Verify agent_task_projection sees the Fabric run receipts.
    with execution_user(uid), session_scope() as db:
        proj = agent_task_projection.project(db, db.get(AgentTask, (uid, "agent-task-fabric-wf")))
    assert proj["workflows"][0]["coverage"]["formal_verified"] == 1

    # 5. Complete WF-002 on both web and desktop.
    assert wf_post("wf-fabric-pass", "start", {
        "attempt_id": "att-a2", "unit": "WF-002", "stage": "authoring", "action": "write WF-002",
    }).status_code == 200
    assert wf_post("wf-fabric-pass", "finish", {
        "attempt_id": "att-a2", "outcome": "complete", "evidence": ["native/tests/WF-002.spec.ts"],
    }).status_code == 200
    assert wf_post("wf-fabric-pass", "start", {
        "attempt_id": "att-v2", "unit": "WF-002", "stage": "verification", "action": "verify WF-002",
    }).status_code == 200

    run3 = data(client.post(RUNS, json={**base_run, "client_request_id": "wf-run-3", "cases": ["WF-002"]},
                            headers=owner))["run"]
    settle_job(run3, {
        "schema_version": 1, "run_id": run3["run_id"], "revision": sha, "platform": "web",
        "framework_status": "completed",
        "summary": {"total": 1, "passed": 1, "failed": 0, "skipped": 0, "error": 0},
        "cases": [{"case_id": "WF-002", "status": "passed", "duration_ms": 180,
                   "assertions": [{"title": "expect(order).toBeVisible()", "passed": True, "line": 22, "error": None}],
                   "errors": [], "artifacts": []}],
    })
    run4 = data(client.post(RUNS, json={
        **base_run, "client_request_id": "wf-run-4", "platform": "desktop",
        "cases": ["WF-002"], "desktop_driver": "auto",
    }, headers=owner))["run"]
    settle_job(run4, {
        "schema_version": 1, "run_id": run4["run_id"], "revision": sha, "platform": "desktop",
        "framework_status": "completed",
        "summary": {"total": 1, "passed": 1, "failed": 0, "skipped": 0, "error": 0},
        "cases": [{"case_id": "WF-002", "status": "passed", "duration_ms": 250,
                   "assertions": [{"title": "expect(desktopOrder).toBeVisible()", "passed": True, "line": 30, "error": None}],
                   "errors": [], "artifacts": []}],
    })
    done_wf2 = data(wf_post("wf-fabric-pass", "finish", {
        "attempt_id": "att-v2", "outcome": "complete", "task_id": run4["run_id"],
    }))
    assert done_wf2["disposition"] == "verified"
    assert sorted(done_wf2["evidence"]) == sorted([f"fabric:{run3['run_id']}:WF-002", f"fabric:{run4['run_id']}:WF-002"])
    assert done_wf2["coverage"]["formal_verified"] == 2
    assert done_wf2["coverage"]["testing_closed"] is True
    assert done_wf2["coverage"]["all_verified"] is True
    assert done_wf2["coverage"]["delivery_blocked"] is False
    assert done_wf2["delivery_status"] == "delivered"

    # Final report seals cleanly and repeated read is stable.
    report_res = data(wf_post("wf-fabric-pass", "report", {"final": True}))
    assert report_res["final"] is True and report_res["delivery_status"] == "delivered"
    settled_view = wf_get("wf-fabric-pass")
    assert settled_view["coverage"]["all_verified"] is True
    assert settled_view["coverage"]["obligations"]["counts"]["not_run"] == 0

    # 6. Judged failure + bug classification loop (delivered_with_findings).
    init_fail = wf_post("wf-fabric-fail", "init", {
        "scope": "Verify failure classification via Fabric",
        "source_read_id": read_id,
        "target_matrix": [
            {"app_id": app_id, "platform": "web", "environment": "test", "surface": "", "build": "",
             "case_ids": ["WF-001", "WF-002"]},
        ],
    })
    assert init_fail.status_code == 200, init_fail.text
    for idx, unit in enumerate(("WF-001", "WF-002"), 1):
        assert wf_post("wf-fabric-fail", "start", {
            "attempt_id": f"fa-{idx}", "unit": unit, "stage": "authoring", "action": f"write {unit}",
        }).status_code == 200
        assert wf_post("wf-fabric-fail", "finish", {
            "attempt_id": f"fa-{idx}", "outcome": "complete", "evidence": [f"native/tests/{unit}.spec.ts"],
        }).status_code == 200
        assert wf_post("wf-fabric-fail", "start", {
            "attempt_id": f"fv-{idx}", "unit": unit, "stage": "verification", "action": f"verify {unit}",
        }).status_code == 200

    run5 = data(client.post(RUNS, json={
        **base_run, "client_request_id": "wf-run-5", "cases": ["WF-001", "WF-002"],
        "workflow": {"workflow_id": "wf-fabric-fail"},
    }, headers=owner))["run"]
    settle_job(run5, {
        "schema_version": 1, "run_id": run5["run_id"], "revision": sha, "platform": "web",
        "framework_status": "completed",
        "summary": {"total": 2, "passed": 1, "failed": 1, "skipped": 0, "error": 0},
        "cases": [
            {"case_id": "WF-001", "status": "passed", "duration_ms": 120,
             "assertions": [{"title": "expect(home).toBeVisible()", "passed": True, "line": 10, "error": None}],
             "errors": [], "artifacts": []},
            {"case_id": "WF-002", "status": "failed", "duration_ms": 200,
             "assertions": [{"title": "expect(total).toBe(100)", "passed": False, "line": 25, "error": "expected 100 got 120"}],
             "errors": ["expected 100 got 120"], "artifacts": [{"artifact_id": "art-fail"}]},
        ],
    }, job_status="failed", exit_code=1)

    # WF-001 passed inside the mixed run -> verifies cleanly!
    res_p = data(wf_post("wf-fabric-fail", "finish", {
        "attempt_id": "fv-1", "outcome": "complete", "task_id": run5["run_id"],
    }))
    assert res_p["disposition"] == "verified"

    # WF-002 failed -> complete is rejected, but failed+bug with finding closes the workflow!
    bad_complete = wf_post("wf-fabric-fail", "finish", {
        "attempt_id": "fv-2", "outcome": "complete", "task_id": run5["run_id"],
    })
    assert bad_complete.status_code == 422, (bad_complete.status_code, bad_complete.text)

    res_bug = data(wf_post("wf-fabric-fail", "finish", {
        "attempt_id": "fv-2", "outcome": "failed", "disposition": "bug", "task_id": run5["run_id"],
        "blocker": "Order total mismatch on checkout",
        "finding": {
            "finding_id": "bug-wf2", "kind": "bug", "strict": True, "case_id": "WF-002",
            "title": "Checkout total wrong", "steps": "Open cart and click pay",
            "case_text": "Order confirmation shows 100", "expected": "100", "actual": "120",
            "evidence": [f"fabric:{run5['run_id']}:WF-002"],
        },
    }))
    assert res_bug["disposition"] == "bug"
    assert res_bug["coverage"]["testing_closed"] is True
    assert res_bug["coverage"]["all_verified"] is False
    assert res_bug["coverage"]["bugs"] == ["WF-002"]
    assert res_bug["delivery_status"] == "delivered_with_findings"
    # Subsequent read preserves bug disposition and closed state.
    fail_view = wf_get("wf-fabric-fail")
    assert fail_view["execution_receipts"]["WF-002"][0]["disposition"] == "bug"
    assert fail_view["coverage"]["testing_closed"] is True


def main():
    with tempfile.TemporaryDirectory(prefix="nexus-fabric-check-") as temp:
        os.environ.update(
            MINO_NEXUS_MODE="production", MINO_NEXUS_DATA_DIR=temp,
            MINO_ARTIFACT_DIR=str(Path(temp) / "fabric-blobs"),
            MINO_RUNNER_CMD='["fixture-runner", "--fixture"]', CCG_FABRIC_TOKEN=FABRIC_TOKEN,
            CCG_FABRIC_LEASE_TTL="2", CCG_FABRIC_POLL_INTERVAL="0.03",
            MINO_NEXUS_CREDENTIAL_MASTER_KEY=base64.urlsafe_b64encode(b"0" * 32).decode("ascii"),
        )
        for key in list(os.environ):
            if key.startswith(("MINO_S3_", "MINO_ARTIFACT_")) and key != "MINO_ARTIFACT_DIR":
                os.environ.pop(key)
        for key in ("CCG_FABRIC_URL", "CCG_FABRIC_JOB_MODE", "CCG_FABRIC_CALLBACK_SECRET", "CCG_FABRIC_RECONCILE_INTERVAL",
                    "CCG_FABRIC_CALLBACK_MODE", "CCG_FABRIC_DISCOVERY_INTERVAL",
                    "CCG_FABRIC_QUEUE_POLL_INTERVAL", "CCG_FABRIC_QUEUE_TIMEOUT", "CCG_FABRIC_QUEUE_ON_BUSY",
                    "MINO_DATABASE_URL", "DATABASE_URL",
                    "MINO_PUBLIC_URL", "MINO_FABRIC_ALLOWED_REPOS", "MINO_FABRIC_ALLOW_LOCAL_REPOS",
                    "MINO_LARK_WEBHOOK_URL", "MINO_LARK_WEBHOOK_SECRET", "MINO_WORKBENCH_PUBLIC_URL",
                    "MINO_NEXUS_CREDENTIAL_MASTER_KEY_FILE", "MINO_NEXUS_CREDENTIAL_KEYS_JSON"):
            os.environ.pop(key, None)
        os.environ.pop("MINO_NEXUS_PUBLIC_URL", None)
        from fastapi.testclient import TestClient
        from sqlalchemy import text
        from mino_nexus.app import create_app
        from mino_nexus.core.database import DB_PATH, close_database, session_scope
        from mino_nexus.platform.auth_store import create_local_user, login

        assert DB_PATH == Path(temp).resolve() / "mino.db"

        def session(username, email=""):
            password = "fixture-test-password"
            create_local_user(username=username, password=password, email=email)
            logged_in = login(username=username, password=password)
            return {"Authorization": "Bearer " + logged_in["token"]}, logged_in

        from mino_nexus.resources.project_store import create_project

        owner, actor = session("fabric-owner")
        member, _member_actor = session("fabric-member", email="fabric-member@example.test")
        outsider, outsider_actor = session("fabric-outsider")
        project_id = create_project("fixture", owner=actor)["id"]
        linked_project_id = create_project("linked-fixture", owner=actor)["id"]
        try:
            check_schema_upgrade(Path(temp))
            with closing(TestClient(create_app())) as client:
                assert data(client.get("/fabric/devices", headers=owner)) == {"enabled": False, "devices": []}
                with mock_fabric() as server:
                    artifacts, token, run_id = exercise(client, server, owner, outsider, project_id)
                    app_id, account_id = exercise_p0_linkage_hooks_and_mcp(
                        client, server, owner, member, outsider, actor, outsider_actor, linked_project_id,
                    )
                    exercise_callback_reconciler_and_storage(
                        client, server, owner, linked_project_id, app_id, account_id,
                    )
                    exercise_workflow_verification_loop(
                        client, server, owner, actor, linked_project_id, app_id,
                    )
                for artifact, blob in artifacts:
                    for suffix, disposition in (("", "attachment"), ("?inline=1", "inline")):
                        response = client.get(artifact["url"] + suffix, headers=owner)
                        assert response.status_code == 200 and response.content == blob
                        assert response.headers["X-Content-Type-Options"] == "nosniff"
                        assert response.headers["Content-Disposition"].startswith(disposition + ";")
                    stored_file = Path(temp) / "fabric-blobs" / run_id / artifact["artifact_id"]
                    assert stored_file.read_bytes() == blob
                with session_scope() as db:
                    stored = db.execute(text("SELECT upload_token_hash FROM fabric_runs WHERE run_id = :id"),
                                        {"id": run_id}).scalar_one()
                    assert stored == hashlib.sha256(token.encode()).hexdigest()
                for worker in threading.enumerate():
                    if worker.name.startswith("fabric-"):
                        worker.join(timeout=2)
                        assert not worker.is_alive()
        finally:
            close_database()
    print("Fabric runs, project defaults, completion hooks, schema upgrade, and MCP tool checks passed")


if __name__ == "__main__":
    main()
