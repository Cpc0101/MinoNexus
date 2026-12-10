#!/usr/bin/env python3
"""Synthetic concurrency and retention checks with an isolated Nexus database."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
import tempfile
from threading import BoundedSemaphore, Event, Thread
from types import SimpleNamespace
from unittest.mock import patch
from weakref import ref

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def check_keyed_locks():
    from mino_nexus.records.eventlog import writer
    from mino_nexus.resources.node_registry import NodeRegistry

    nodes = NodeRegistry()
    for get, count in ((writer._session_lock, lambda: len(writer._SESSION_LOCKS)),
                       (nodes._callback_lock, lambda: len(nodes._callback_locks))):
        pinned = get("shared")
        old = ref(pinned)
        waiting, acquired, stop = Event(), Event(), Event()

        def wait_for_lock():
            lock = get("shared")
            assert old() is lock
            waiting.set()
            with lock:
                acquired.set()
                assert stop.wait(3)

        with ThreadPoolExecutor(max_workers=1) as executor:
            try:
                with pinned:
                    waiter = executor.submit(wait_for_lock)
                    assert waiting.wait(3) and not acquired.is_set()
                    for index in range(512):
                        with get(f"historical-{index}"):
                            assert count() == 2
                    assert count() == 1 and get("shared") is pinned
                del pinned
                assert acquired.wait(3)
                assert old() is get("shared") and count() == 1
            finally:
                stop.set()
            waiter.result(timeout=3)
        assert old() is None and count() == 0

    session = writer.SessionWriter(session_id="pinned", run_id="fixture")
    assert writer._session_lock("pinned") is session._lock
    del session
    assert not len(writer._SESSION_LOCKS)
    print("PASS: history does not retain keyed locks; holders, queued waiters and SessionWriter share their original lock")


def check_oauth_limits():
    import httpx
    from mino_nexus.platform import mcp_oauth as oauth

    def expect_429(operation, key):
        try:
            oauth._limit(operation, key)
        except oauth.OAuthPage as exc:
            assert exc.status == 429 and exc.error == "too_many_requests"
        else:
            raise AssertionError("OAuth acquired a new limit window without available quota")

    clock = [100.0]
    with (patch.object(oauth, "time", SimpleNamespace(monotonic=lambda: clock[0])),
          patch.object(oauth, "_HIT_KEYS_PER_OPERATION", 96)):
        for index in range(96):
            oauth._limit("token", f"client-{index}")
        expect_429("token", "not-admitted")
        assert len(oauth._HITS["token"]) == 96
        oauth._limit("authorize", "independent")
        for _ in range(59):
            oauth._limit("token", "client-0")
        expect_429("token", "client-0")
        clock[0] += 59
        expect_429("token", "not-admitted")
        clock[0] += 1
        oauth._limit("token", "not-admitted")
        assert list(oauth._HITS["token"]) == ["not-admitted"]

    started, release = Event(), Event()
    reads = []

    class FakeClient:
        def __init__(self, **_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def get(self, url, **_):
            reads.append(url)
            if url.endswith("/delayed"):
                started.set()
                assert release.wait(3)
            return httpx.Response(200, json={"client_id": url, "client_name": "Fixture",
                "redirect_uris": ["https://fixture.invalid/callback"], "irrelevant": [1, 2, 3]})

    base = "https://client.fixture.invalid/"
    with (patch.object(oauth, "time", SimpleNamespace(monotonic=lambda: clock[0])),
          patch.object(oauth, "_CIMD_MAX", 8), patch.object(oauth, "_global_host"),
          patch.object(oauth.httpx, "Client", FakeClient)):
        for index in range(8):
            oauth._fetch_cimd(base + str(index))
        first = oauth._fetch_cimd(base + "0")
        first["redirect_uris"].append("copied")
        oauth._fetch_cimd(base + "new")
        assert len(oauth._CIMD) == 8 and base + "1" not in oauth._CIMD
        assert oauth._fetch_cimd(base + "0")["redirect_uris"] == ["https://fixture.invalid/callback"]
        assert "irrelevant" not in first
        with ThreadPoolExecutor(max_workers=2) as executor:
            delayed = executor.submit(oauth._fetch_cimd, base + "delayed")
            try:
                assert started.wait(2)
                hit = executor.submit(oauth._fetch_cimd, base + "0")
                assert hit.result(timeout=1)["client_name"] == "Fixture"
            finally:
                release.set()
            delayed.result(timeout=3)
        clock[0] += oauth._CIMD_TTL
        oauth._fetch_cimd(base + "0")
        assert reads.count(base + "0") == 2 and len(oauth._CIMD) == 1
    print("PASS: 96 active rate keys survive saturation; expiry and operation isolation preserve quota; CIMD TTL/LRU and unlocked I/O")


def check_run_cache():
    from mino_nexus.casework import run_store
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.platform.identity import execution_user

    def task(rid, owner="fixture-owner", **extra):
        return {"run_id": rid, "status": "running", "owner_user_id": owner, "sn": f"fixture-{rid}",
                "platform": "android", "cases": [], **extra}

    with execution_user("fixture-owner"):
        for index in range(96):
            guard = {"write_safety": {"original-action": {"state": "isolated", "sn": "fixture-running-0",
                      "stop_confirmed": False}}} if index == 0 else {}
            run_store.put(task(f"running-{index}", **guard))
        for index in range(90):
            run_store.put(task(f"history-{index}", status="done", fixture_payload="snapshot-" + str(index)))
        legacy = task("history-large", status="done", fixture_payload="x" * 210000,
                      cases=[{"engine_steps": [{"thumb": "/static/fixture.png"}, {"thumb": "inline-legacy"}]}])
        with session_scope() as db:
            db.add(AppRegressionRun(run_id="history-large", owner_user_id="fixture-owner", status="done", payload=legacy))
        assert len(run_store._LIVE) == 96
        assert len(run_store.running_index()) == 96
        sealed = run_store.finish("running-0", status="cancelled", release=False)
        generation = run_store.begin_report_generation("running-0")
        index = {"report_id": "fixture-report", "sealed": True}
        run_store.patch_report_index("running-0", index, generation=generation)
        assert "running-0" not in run_store._LIVE
        readback = run_store.get("running-0")
        assert (readback["status"], readback["finished_at"], readback["allure_report"]) == (
            "cancelled", sealed["finished_at"], index)
        assert readback["write_safety"]["original-action"]["state"] == "isolated"
        assert run_store.get("history-89")["fixture_payload"] == "snapshot-89"
        assert run_store.get("history-large")["cases"][0]["engine_steps"] == [
            {"thumb": "/static/fixture.png"}, {"thumb": ""}]
        # Simulate a cold cache/restart without changing the committed scope.
        with run_store._LOCK:
            run_store._LIVE.clear()
        active = run_store.running_index()
        assert active == {f"fixture-running-{index}": [f"running-{index}"] for index in range(1, 96)}
        assert not run_store._LIVE
        with session_scope() as db:
            assert db.get(AppRegressionRun, "running-0").payload["allure_report"] == index
    with execution_user("fixture-other"):
        assert run_store.get("running-0") is None and not run_store.running_index()
        run_store.put(task("foreign", owner="fixture-other"))
        assert run_store.running_index() == {"fixture-foreign": ["foreign"]}
    assert len(run_store.running_index()) == 96
    print("PASS: history and late terminal report refs read back from SQLite; 95 cold live rows remain indexed by owner")


def check_helper_budgets():
    from mino_nexus.loop import case_exec
    from mino_nexus.platform.identity import execution_user, require_user_id

    with execution_user("fixture-owner"):
        for name in ("group", "web"):
            permit = BoundedSemaphore(2)
            entered, second, stop = Event(), Event(), Event()

            def hold(signal):
                assert require_user_id() == "fixture-owner"
                signal.set()
                assert stop.wait(3)

            workers = [case_exec._try_helper(permit, hold, name=f"fixture-{name}", args=(event,))
                       for event in (entered, second)]
            try:
                assert entered.wait(2) and second.wait(2)
                assert case_exec._try_helper(permit, lambda: None, name="unavailable-capacity") is None
                assert all(worker.is_alive() for worker in workers)
            finally:
                stop.set()
                for worker in workers:
                    worker.join(3)
            regained = case_exec._try_helper(permit, lambda: None, name="reclaimed-capacity")
            assert regained is not None
            regained.join(3)
            with patch.object(Thread, "start", side_effect=RuntimeError("fixture thread quota")):
                assert case_exec._try_helper(permit, lambda: None, name="refused-by-os") is None
            assert permit.acquire(blocking=False) and permit.acquire(blocking=False)
    print("PASS: group/Web helper admission is bounded, freezes owner, and never stops already-running workers")


def main():
    with tempfile.TemporaryDirectory(prefix="nexus-resident-limits-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root, MINO_NEXUS_MODE="development")
        import mino_nexus.startup
        from mino_nexus.core.database import DB_PATH, ensure_db

        assert DB_PATH.resolve().parent == Path(root).resolve()
        ensure_db()
        check_keyed_locks()
        check_oauth_limits()
        check_run_cache()
        check_helper_budgets()


if __name__ == "__main__":
    main()
