#!/usr/bin/env python3
"""Check Nexus Fabric delegation against a disposable HTTP server and SQLite database."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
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
            lease_id = f"lease-{len(server.leases) + 1}"
            server.leases[lease_id] = body
            return 201, {"lease_id": lease_id, "sn": "device-123"}
        if (method, path) == ("POST", "/jobs"):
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
                return 200, {key: value for key, value in server.jobs[job_id].items() if key != "request"}
        return 404, {"error": {"code": "not_found", "message": "Unknown fixture route"}}

    do_GET = do_POST = do_DELETE = handle_request


@contextmanager
def mock_fabric():
    try:
        server = FabricMock()
    except PermissionError:
        # Some sandboxes prohibit listening sockets. Still exercise urllib,
        # HTTP framing and the real server handler over connected local sockets.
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
    # An in-flight idempotent replay can return the starting row.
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
    assert request["argv"] == [
        "fixture-runner", "--fixture", "run", "--run-id", run_id,
        "--repo", payload["repo_url"], "--sha", payload["revision"], "--platform", "android",
        "--cases", "one,two", "--timeout", "3590", "--base-url", payload["base_url"],
        "--bundle-id", payload["bundle_id"], "--device-sn", "device-123",
    ]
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

    # Wait for an observed renewal before returning a terminal response.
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
    argv = batch_job["request"]["argv"]
    assert argv[argv.index("--timeout") + 1] == "10"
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

    # Hold submission open while the user cancels, before the job ID is durable.
    from mino_nexus.resources import ccg_fabric
    submit = ccg_fabric.start_job

    def cancel_during_submit(lease, rid, *args):
        response = submit(lease, rid, *args)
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


def main():
    with tempfile.TemporaryDirectory(prefix="nexus-fabric-check-") as temp:
        os.environ.update(
            MINO_NEXUS_MODE="production", MINO_NEXUS_DATA_DIR=temp,
            MINO_ARTIFACT_DIR=str(Path(temp) / "fabric-blobs"),
            MINO_RUNNER_CMD='["fixture-runner", "--fixture"]', CCG_FABRIC_TOKEN=FABRIC_TOKEN,
            CCG_FABRIC_LEASE_TTL="2", CCG_FABRIC_POLL_INTERVAL="0.03",
        )
        # Never contact a configured artifact bucket from this local fixture.
        for key in list(os.environ):
            if key.startswith(("MINO_S3_", "MINO_ARTIFACT_")) and key != "MINO_ARTIFACT_DIR":
                os.environ.pop(key)
        for key in ("CCG_FABRIC_URL", "MINO_PUBLIC_URL", "MINO_FABRIC_ALLOWED_REPOS", "MINO_FABRIC_ALLOW_LOCAL_REPOS"):
            os.environ.pop(key, None)
        os.environ.pop("MINO_NEXUS_PUBLIC_URL", None)
        from fastapi.testclient import TestClient
        from sqlalchemy import text
        from mino_nexus.app import create_app
        from mino_nexus.core.database import DB_PATH, close_database, session_scope
        from mino_nexus.platform.auth_store import create_local_user, login

        assert DB_PATH == Path(temp).resolve() / "mino.db"

        def session(username):
            password = "fixture-test-password"
            create_local_user(username=username, password=password)
            logged_in = login(username=username, password=password)
            return {"Authorization": "Bearer " + logged_in["token"]}, logged_in

        from mino_nexus.resources.project_store import create_project

        owner, actor = session("fabric-owner")
        outsider, _ = session("fabric-outsider")
        project_id = create_project("fixture", owner=actor)["id"]
        try:
            # Exercise the actual mounted app without starting unrelated background workers.
            with closing(TestClient(create_app())) as client:
                assert data(client.get("/fabric/devices", headers=owner)) == {"enabled": False, "devices": []}
                with mock_fabric() as server:
                    artifacts, token, run_id = exercise(client, server, owner, outsider, project_id)
                # The listener has closed. Retrieval uses only local files and SQLite.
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
    print("Fabric runs and artifact storage checks passed")


if __name__ == "__main__":
    main()
