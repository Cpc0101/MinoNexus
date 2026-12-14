#!/usr/bin/env python3
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import hmac
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
from unittest.mock import patch
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
RUN = "storage-check"
BASE = f"/fabric/runs/{RUN}/artifacts"
STATUS = "/fabric/storage/status"
TOKEN = {"Authorization": "Bearer fixture-upload"}
ACCESS, SECRET, REGION = "fixture-access", "fixture-secret", "ap-guangzhou"
ALGORITHM = "AWS4-HMAC-SHA256"


def verify(method, url, headers, body):
    assert url.path == quote(unquote(url.path), safe="/")
    params = dict(parse_qsl(url.query, keep_blank_values=True))
    if params:
        assert params["X-Amz-Algorithm"] == ALGORITHM
        credential = params["X-Amz-Credential"]
        timestamp = params["X-Amz-Date"]
        names = params["X-Amz-SignedHeaders"]
        assert names == "host" and int(params["X-Amz-Expires"]) == 600
        signature = params.pop("X-Amz-Signature")
        payload = "UNSIGNED-PAYLOAD"
    else:
        algorithm, auth = headers["Authorization"].split(" ", 1)
        assert algorithm == ALGORITHM
        fields = dict(item.split("=", 1) for item in auth.split(", "))
        credential, signature = fields["Credential"], fields["Signature"]
        names = fields["SignedHeaders"]
        assert names == "host;x-amz-content-sha256;x-amz-date"
        timestamp = headers["x-amz-date"]
        payload = headers["x-amz-content-sha256"]
        assert payload == sha256(body).hexdigest()
    date = datetime.strptime(timestamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    assert abs((datetime.now(UTC) - date).total_seconds()) < 600
    scope = f"{timestamp[:8]}/{REGION}/s3/aws4_request"
    assert credential == ACCESS + "/" + scope
    query = urlencode(sorted(params.items()), quote_via=quote)
    canonical = "".join(f"{name}:{headers[name].strip()}\n" for name in names.split(";"))
    request = f"{method}\n{url.path}\n{query}\n{canonical}\n{names}\n{payload}"
    message = f"{ALGORITHM}\n{timestamp}\n{scope}\n{sha256(request.encode()).hexdigest()}"
    key = ("AWS4" + SECRET).encode()
    for part in (timestamp[:8], REGION, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), sha256).digest()
    return hmac.compare_digest(hmac.new(key, message.encode(), sha256).hexdigest(), signature)


class S3Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def serve_object(self):
        url = urlsplit(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if not verify(self.command, url, self.headers, body):
            self.send_error(403)
            return
        if url.path.endswith("/denied"):
            self.send_response(403)
            self.end_headers()
            error = f"<Error><Code>AccessDenied</Code><Message>Denied {ACCESS} {SECRET}</Message></Error>"
            self.wfile.write(error.encode())
            return
        objects = self.server.objects
        if self.command == "PUT":
            objects[url.path] = body
        if url.path not in objects:
            self.send_error(404)
            return
        stored = objects[url.path]
        if self.command == "DELETE":
            del objects[url.path]
        self.send_response(200)
        self.send_header("ETag", '"fixture"')
        self.send_header("Content-Length", str(len(stored) if self.command in ("HEAD", "GET") else 0))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(stored)

    do_HEAD = do_GET = do_PUT = do_DELETE = serve_object


@contextmanager
def mock_s3():
    from mino_nexus.resources import s3_store

    address = ("127.0.0.1", 0)
    try:
        server = ThreadingHTTPServer(address, S3Handler)
    except PermissionError:
        with ThreadingHTTPServer(address, S3Handler, bind_and_activate=False) as server:
            server.objects = {}

            class LocalConnection(HTTPConnection):
                def connect(self):
                    self.sock, peer = socket.socketpair()
                    self.sock.settimeout(self.timeout)
                    server.process_request(peer, ("socketpair", 0))

            def connect(parsed, timeout):
                return LocalConnection(parsed.netloc, timeout=timeout)

            with patch.object(s3_store, "_open_connection", connect):
                yield "http://127.0.0.1:1"
        return
    with server:
        server.objects = {}
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def direct(method, url, blob=None, headers=None, expected=200):
    from mino_nexus.resources import s3_store

    parsed = urlsplit(url)
    assert parsed.netloc == urlsplit(os.environ["MINO_S3_ENDPOINT"]).netloc
    with closing(s3_store._open_connection(parsed, timeout=5)) as connection:
        connection.request(method, parsed.path + "?" + parsed.query, body=blob, headers=headers or {})
        with connection.getresponse() as result:
            assert result.status == expected, result.status
            return result.read()


def data(response):
    assert response.status_code == 200, (response.status_code, response.text)
    return response.json()["data"]


def metadata(blob, mime="image/png"):
    return dict(case_id="case", name="sample file.png", mime=mime, sha256=sha256(blob).hexdigest())


def multipart(client, blob, mime="image/png"):
    return client.post(BASE, headers=TOKEN, data=metadata(blob, mime), files={"file": ("blob", blob, mime)})


def migration():
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.resources import artifact_store as store

    with session_scope() as db:
        db.execute(text("""CREATE TABLE fabric_artifacts (
            run_id TEXT, artifact_id TEXT, case_id TEXT, name TEXT, mime TEXT,
            sha256 TEXT, size INTEGER, created_at TEXT, PRIMARY KEY(run_id, artifact_id))"""))
        db.execute(text("""INSERT INTO fabric_artifacts VALUES
            ('legacy','old','case','original','text/plain',:digest,0,'2026-01-01')"""),
                   {"digest": sha256(b"").hexdigest()})
    row = store.get_artifact("legacy", "old")
    assert row["name"] == "original" and row["storage_backend"] == "local" and row["storage_key"] == ""
    assert row["status"] == "ready" and row["expires_at"] is row["evicted_at"] is None


def local(client, owner, root):
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.resources import artifact_store as store

    assert client.get(STATUS).status_code == 401
    request = dict(**metadata(b"a"), size=1)
    assert data(client.post(BASE + "/presign", headers=TOKEN, json=request)) == {
        "mode": "multipart", "upload_url": BASE}
    trace = data(multipart(client, b"t" * 120, "application/zip"))
    first = data(multipart(client, b"x" * 60))
    second = data(multipart(client, b"y" * 90))
    assert multipart(client, b"z" * 201).status_code == 400
    for row, days in ((trace, 3), (first, 7)):
        assert datetime.fromisoformat(row["expires_at"]) - datetime.fromisoformat(row["created_at"]) == timedelta(days)
    assert sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) == 150
    gone = store.get_artifact(RUN, trace["artifact_id"])
    assert gone["status"] == "evicted" and gone["evicted_at"] and not store.resolve_artifact_path(gone).exists()
    assert client.get(trace["url"], headers=owner).status_code == 410
    for row, blob in ((first, b"x" * 60), (second, b"y" * 90)):
        response = client.get(row["url"], headers=owner)
        assert response.status_code == 200 and response.content == blob
    assert data(client.get(STATUS, headers=owner)) == dict(
        backend="local", relay_mode="server_proxy", local_used_bytes=150, local_max_bytes=200,
        ttl_days=7, trace_ttl_days=3, s3_ttl_days=90, s3_trace_ttl_days=30, s3_configured=False)
    newer = data(multipart(client, b"t" * 40, "application/zip"))
    assert store.prune_local_artifacts(50)["freed_bytes"] == 40
    assert client.get(newer["url"], headers=owner).status_code == 410
    with session_scope() as db:
        db.execute(text("UPDATE fabric_artifacts SET expires_at='2000-01-01' WHERE artifact_id=:id"),
                   {"id": first["artifact_id"]})
    data(multipart(client, b"a"))
    assert client.get(first["url"], headers=owner).status_code == 410
    assert store.prune_local_artifacts(200)["freed_bytes"] == 91
    assert root.is_dir() and not list(root.iterdir())


def remote(client, owner, root, endpoint):
    from mino_nexus.resources import artifact_store as store, s3_store

    os.environ.update(MINO_S3_ENDPOINT=endpoint, MINO_S3_ACCESS_KEY=ACCESS, MINO_S3_SECRET_KEY=SECRET,
                      MINO_S3_REGION=REGION, MINO_S3_BUCKET="bucket", MINO_S3_PREFIX="fixtures +/测试")
    os.environ.pop("MINO_S3_ALLOW_DIRECT_ACCESS", None)
    status = data(client.get(STATUS, headers=owner))
    assert status["backend"] == "s3" and status["s3_configured"] and status["local_used_bytes"] == 0
    assert status["relay_mode"] == "server_proxy"
    blob = bytes(range(256)) * 1025
    request = dict(**metadata(blob), size=len(blob))
    assert client.post(BASE + "/presign", headers=owner, json=request).status_code == 401
    assert data(client.post(BASE + "/presign", headers=TOKEN, json=request)) == {
        "mode": "multipart", "upload_url": BASE}
    relayed = data(multipart(client, blob))
    assert store.read_artifact_bytes(RUN, relayed["artifact_id"]) == blob
    oversized = data(multipart(client, b"x" * (4 * 1024 * 1024 + 1)))
    try:
        store.read_artifact_bytes(RUN, oversized["artifact_id"])
    except ValueError as exc:
        assert "4 MiB" in str(exc)
    else:
        raise AssertionError("Receipt read exceeded cap")
    assert s3_store.delete_object(oversized["storage_key"])
    try:
        s3_store.open_object("denied")
    except RuntimeError as exc:
        assert "HTTP 403 (AccessDenied: Denied" in str(exc) and ACCESS not in str(exc) and SECRET not in str(exc)
    else:
        raise AssertionError("expected S3 access denial")
    assert relayed["storage_backend"] == "s3"
    assert datetime.fromisoformat(relayed["expires_at"]) - datetime.fromisoformat(relayed["created_at"]) == timedelta(90)
    assert not list(root.iterdir())
    no_redir = client.get(relayed["url"] + "?redirect=1&inline=1", headers=owner, follow_redirects=False)
    assert no_redir.status_code == 200 and no_redir.content == blob
    assert no_redir.headers["X-Content-Type-Options"] == "nosniff"
    assert no_redir.headers["Content-Disposition"] == 'inline; filename="sample file.png"'

    with patch.dict(os.environ, MINO_S3_ALLOW_DIRECT_ACCESS="true"):
        assert data(client.get(STATUS, headers=owner))["relay_mode"] == "direct"
        from sqlalchemy import text
        from mino_nexus.core.database import session_scope

        stale = data(client.post(BASE + "/presign", headers=TOKEN, json=request))
        direct("PUT", stale["upload_url"], blob, stale["headers"])
        result = data(client.post(BASE + "/presign", headers=TOKEN, json=request))
        stale_id = stale["artifact_id"]
        stale_key = store.get_artifact(RUN, stale_id)["storage_key"]
        with session_scope() as db:
            db.execute(text("UPDATE fabric_artifacts SET created_at='2000-01-01' WHERE artifact_id=:id"),
                       {"id": stale_id})
        store.prune_local_artifacts()
        assert store.get_artifact(RUN, stale_id) is None and s3_store.head_object(stale_key) is None
        assert store.get_artifact(RUN, result["artifact_id"])["status"] == "pending"
        assert result["mode"] == "presigned_put" and result["headers"] == {"Content-Type": "image/png"}
        put, commit = result["upload_url"], result["commit_url"]
        url = BASE + "/" + result["artifact_id"]
        assert commit == url + "/commit" and "/bucket/fixtures%20%2B/%E6%B5%8B%E8%AF%95/" in put
        assert client.post(commit, headers=owner).status_code == 401
        assert client.get(url, headers=owner).status_code == 404
        assert all(row["artifact_id"] != result["artifact_id"] for row in store.list_artifacts(RUN))
        assert client.post(commit, headers=TOKEN).status_code == 400
        direct("PUT", put, b"short", result["headers"])
        assert client.post(commit, headers=TOKEN).status_code == 400
        direct("PUT", put, blob, result["headers"])
        artifact = data(client.post(commit, headers=TOKEN))
        assert artifact["storage_backend"] == "s3" and artifact["status"] == "ready" and artifact["url"] == url
        assert data(client.post(commit, headers=TOKEN)) == artifact
        assert not list(root.iterdir())
        response = client.get(url, headers=owner)
        assert response.status_code == 200 and response.content == blob
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Content-Disposition"] == 'attachment; filename="sample file.png"'
        assert response.headers["Content-Security-Policy"].startswith("sandbox; default-src 'none'")
        assert response.headers["Cache-Control"] == "private, no-store"
        redirect = client.get(url + "?redirect=1&inline=1", headers=owner, follow_redirects=False)
        assert redirect.status_code == 307 and redirect.headers["Cache-Control"] == "private, no-store"
        location = redirect.headers["Location"]
        assert 'inline; filename="sample file.png"' in unquote(location)
        assert direct("GET", location) == blob
        direct("GET", location.replace("inline", "attachment"), expected=403)
        assert s3_store.delete_object(artifact["storage_key"])
        assert not s3_store.delete_object(artifact["storage_key"])
        assert client.get(url, headers=owner).status_code == 404
    assert s3_store.delete_object(relayed["storage_key"])
    with patch.dict(os.environ, MINO_S3_PATH_STYLE="false", MINO_S3_PREFIX="", MINO_S3_PRESIGN_TTL="90"):
        key = s3_store.object_key("run", "id", " ... ")
        assert key == "run/id/artifact"
        url = s3_store.presign_put(key, "image/png")["url"]
        assert urlsplit(url).hostname == "bucket.127.0.0.1" and "X-Amz-Expires=90" in url
    with patch.dict(os.environ, {
        "MINO_S3_ENDPOINT": "https://cos.ap-guangzhou.myqcloud.com",
        "MINO_S3_BUCKET": "mino-qa-1250000000",
        "MINO_S3_REGION": "",
        "MINO_S3_PATH_STYLE": "",
    }):
        cos_put = s3_store.presign_put("fabric-artifacts/r1/a1/a.png", "image/png")["url"]
        assert urlsplit(cos_put).hostname == "mino-qa-1250000000.cos.ap-guangzhou.myqcloud.com", cos_put
        assert "ap-guangzhou%2Fs3%2Faws4_request" in cos_put, cos_put
    with patch.dict(os.environ, {
        "MINO_S3_ENDPOINT": "https://mino-qa-1250000000.cos.ap-shanghai.myqcloud.com",
        "MINO_S3_BUCKET": "mino-qa-1250000000",
        "MINO_S3_REGION": "",
        "MINO_S3_PATH_STYLE": "",
    }):
        cos_dup = s3_store.presign_put("fabric-artifacts/r1/a1/a.png", "image/png")["url"]
        assert urlsplit(cos_dup).hostname == "mino-qa-1250000000.cos.ap-shanghai.myqcloud.com", cos_dup
        assert "ap-shanghai%2Fs3%2Faws4_request" in cos_dup, cos_dup
    verified = data(client.post("/fabric/storage/verify", headers=owner))
    assert verified["verified"] is True and verified["backend"] == "s3" and verified["bucket"] == "bucket", verified
    env_file = root.parent / "cos-test.env"
    env_file.write_text(
        f"MINO_S3_ENDPOINT={endpoint}\nMINO_S3_BUCKET=bucket\nMINO_S3_REGION={REGION}\n"
        f"MINO_S3_ACCESS_KEY={ACCESS}\nMINO_S3_SECRET_KEY={SECRET}\nMINO_S3_PATH_STYLE=true\n",
        encoding="utf-8",
    )
    cleared = {k: "" for k in ("MINO_S3_ENDPOINT", "MINO_S3_BUCKET", "MINO_S3_REGION",
                               "MINO_S3_ACCESS_KEY", "MINO_S3_SECRET_KEY", "MINO_S3_PATH_STYLE")}
    with patch.dict(os.environ, {**cleared, "MINO_S3_ENV_FILE": str(env_file)}):
        assert s3_store.is_configured() is True
        probe = s3_store.verify_connectivity()
        assert probe["bucket"] == "bucket" and probe["backend"] == "s3", probe
    retention(client, owner)


def retention(client, owner):
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.resources import artifact_store as store, s3_store

    trace = data(multipart(client, b"z" * 10, "application/zip"))
    assert datetime.fromisoformat(trace["expires_at"]) - datetime.fromisoformat(trace["created_at"]) == timedelta(30)
    expired, legacy, legacy_zip, fresh = (data(multipart(client, bytes([n]) * 8)) for n in range(4))
    with session_scope() as db:
        db.execute(text("UPDATE fabric_artifacts SET expires_at='2000-01-01' WHERE artifact_id=:id"),
                   {"id": expired["artifact_id"]})
        db.execute(text("UPDATE fabric_artifacts SET expires_at=NULL, created_at='2000-01-01' "
                        "WHERE artifact_id=:id"), {"id": legacy["artifact_id"]})
        db.execute(text("UPDATE fabric_artifacts SET expires_at=NULL, mime='application/zip', "
                        "created_at=:at WHERE artifact_id=:id"),
                   {"id": legacy_zip["artifact_id"], "at": (datetime.now(UTC) - timedelta(40)).isoformat()})
    keys = {row["artifact_id"]: store.get_artifact(RUN, row["artifact_id"])["storage_key"]
            for row in (expired, legacy, legacy_zip, fresh)}
    with patch.object(s3_store, "delete_object", side_effect=RuntimeError("transient")):
        assert store.prune_remote_artifacts()["failed_count"] == 3
    assert store.get_artifact(RUN, expired["artifact_id"])["status"] == "ready"
    assert store.prune_remote_artifacts(batch=2)["more"] is True
    result = store.prune_remote_artifacts()
    assert result["evicted_count"] == 1 and result["failed_count"] == 0 and not result["more"], result
    for row in (expired, legacy, legacy_zip):
        gone = store.get_artifact(RUN, row["artifact_id"])
        assert gone["status"] == "evicted" and gone["evicted_at"]
        assert s3_store.head_object(keys[row["artifact_id"]]) is None
        assert client.get(row["url"], headers=owner).status_code == 410
    assert store.get_artifact(RUN, fresh["artifact_id"])["status"] == "ready"
    assert s3_store.head_object(keys[fresh["artifact_id"]]) is not None
    with patch.dict(os.environ, MINO_S3_TTL_DAYS="0"):
        forever = data(multipart(client, b"f"))
        assert forever["expires_at"] is None
        with session_scope() as db:
            db.execute(text("UPDATE fabric_artifacts SET created_at='2000-01-01' WHERE artifact_id=:id"),
                       {"id": forever["artifact_id"]})
        assert store.prune_remote_artifacts()["evicted_count"] == 0
    store._REMOTE_PRUNE_STATE["last"] = None
    assert store.prune_remote_artifacts_if_due() is not None
    assert store.prune_remote_artifacts_if_due() is None


def schema_cache(root):
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    from mino_nexus.core import database
    from mino_nexus.casework import fabric_run_store
    from mino_nexus.resources import artifact_store

    path = root / "replacement.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    ddl = []

    @event.listens_for(engine, "before_cursor_execute")
    def track(conn, cursor, statement, parameters, context, many):
        if statement.strip().startswith(("CREATE", "ALTER")):
            ddl.append(statement)

    with patch.object(database, "engine", engine), patch.object(database, "SessionLocal", sessionmaker(bind=engine)):
        for generation in range(2):
            path.touch()
            ddl.clear()
            try:
                for _ in range(2):
                    assert artifact_store.list_artifacts(RUN) == []
                    assert fabric_run_store.list_in_flight_runs() == []
                assert sum("CREATE TABLE" in sql for sql in ddl) == 2
            finally:
                engine.dispose()
            path.rename(root / f"old-{generation}.sqlite")


def main():
    with tempfile.TemporaryDirectory(prefix="nexus-storage-") as temp, patch.dict(os.environ):
        for key in list(os.environ):
            if key.startswith(("MINO_S3_", "MINO_ARTIFACT_")):
                del os.environ[key]
        root = Path(temp) / "artifacts"
        os.environ.update(MINO_NEXUS_MODE="production", MINO_NEXUS_DATA_DIR=temp,
                          MINO_ARTIFACT_DIR=str(root), MINO_ARTIFACT_MAX_BYTES="200")
        from fastapi.testclient import TestClient
        from mino_nexus.app import create_app
        from mino_nexus.casework import fabric_run_store
        from mino_nexus.core.database import DB_PATH, close_database
        from mino_nexus.platform.auth_store import create_local_user, login

        assert DB_PATH == Path(temp).resolve() / "mino.db"
        try:
            migration()
            credentials = dict(username="storage-owner", password="storage-fixture-password")
            user = dict(username="storage-user", password="storage-fixture-password")
            create_local_user(**user, role="user")
            nonadmin = {"Authorization": "Bearer " + login(**user)["token"]}
            create_local_user(**credentials, role="admin")
            session = login(**credentials)
            owner = {"Authorization": "Bearer " + session["token"]}
            fabric_run_store.create_run(
                RUN, session["user_id"], "fixture", sha256(b"fixture-upload").hexdigest(),
                dict(client_request_id="request", project_id="project", repo_url="https://example.test",
                     revision="a" * 40, platform="android", device_id="device", cases=["case"]))
            with closing(TestClient(create_app())) as client:
                assert client.get(STATUS, headers=nonadmin).status_code == 403
                assert client.post("/fabric/storage/verify", headers=nonadmin).status_code == 403
                assert data(client.post("/fabric/storage/verify", headers=owner))["verified"]
                local(client, owner, root)
                with mock_s3() as endpoint:
                    remote(client, owner, root, endpoint)
            schema_cache(Path(temp))
        finally:
            close_database()
    print("Artifact migration, local quota/TTL, SigV4 direct, multipart and COS retention checks passed")


if __name__ == "__main__":
    main()
