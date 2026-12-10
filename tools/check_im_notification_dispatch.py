#!/usr/bin/env python3
"""Durable, bounded notification delivery using inert IM connectors."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
import tempfile
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def check():
    from sqlalchemy import create_engine
    from mino_nexus.assistant import assistant_gateway, assistant_notify as outbox, store
    from mino_nexus.casework.run_store import _retention_refs
    from mino_nexus.core.database import Base, ensure_db, session_scope, engine
    from mino_nexus.core.schema_migrations import apply_additive_migrations, SCHEMA_VERSION
    from mino_nexus.models.assistant import AssistantSubscription
    from mino_nexus.models.assistant_delivery import AssistantNotification
    from mino_nexus.models.run import AppRegressionRun
    from mino_nexus.platform.identity import execution_user

    ensure_db()
    owner = "fixture-owner"
    sent = []
    plan = [{"text": "first", "card": None}, {"text": "second", "card": None}]

    def subscribe(target, route="synthetic", who=owner, run_owner=owner):
        with session_scope() as db:
            if db.get(AppRegressionRun, target) is None:
                db.add(AppRegressionRun(run_id=target, owner_user_id=run_owner, status="done", finished_at="fixture",
                    payload={"run_id": target, "owner_user_id": run_owner, "status": "done", "finished_at": "fixture"}))
        return store.add_subscription({"user_id": who, "target_id": target, "channel": route,
            "node_id": "fixture-scout", "chat_id": "fixture-chat", "sender_id": "fixture-sender", "reply_ctx": {}})

    def read(sid):
        with session_scope() as db:
            row = db.get(AssistantNotification, sid)
            return None if row is None else (row.state, row.delivered_segments, row.last_error)

    def positive(**kwargs):
        sent.append(kwargs["delivery_id"])
        return {"provider_message_id": "fixture"}

    with (patch.object(outbox, "_delivery_plan", return_value=plan) as rendering,
          patch.object(store, "require_im_binding"),
          patch.object(assistant_gateway, "send_to_chat", side_effect=positive) as transport):
        foreign = subscribe("foreign-owner", who="outsider")
        sid = subscribe("task-done")
        with engine.connect() as conn:
            assert _retention_refs(conn, ["task-done", "foreign-owner"]) == {"task-done"}
        with ThreadPoolExecutor(max_workers=6) as pool:
            claims = list(pool.map(lambda _: outbox._claim(sid), range(6)))
        claim, = (item for item in claims if item)
        sub, token, index = claim
        assert index == 0 and outbox._claim(foreign) is None
        with execution_user(owner):
            outbox._deliver_one(sub, token, index)
        assert read(sid) == ("pending", 1, "")
        assert outbox.retry_pending_notifications() == 1
        assert read(sid) == ("done", 2, "") and sent == [
            f"notify-{sid}-task-done-0", f"notify-{sid}-task-done-1"]
        with engine.connect() as conn:
            assert "task-done" not in _retention_refs(conn, ["task-done"])
        print("PASS: one atomic owner claim; stable segment IDs and confirmed progress; foreign source and released retention")

        sid = subscribe("wire-lost")
        with patch.object(assistant_gateway, "send_to_chat", side_effect=TimeoutError("offline fixture")) as failed:
            outbox.retry_pending_notifications()
            assert read(sid) == ("uncertain", 0, "delivery_outcome_unknown")
            outbox.retry_pending_notifications()
            failed.assert_called_once()
        with engine.connect() as conn:
            assert _retention_refs(conn, ["wire-lost"]) == {"wire-lost"}

        sid = subscribe("crash-after-intent")
        sub, token, index = outbox._claim(sid)
        with execution_user(owner):
            assert outbox._state(sub, token, old="pending", state="submitting", index=index, plan_hash="persisted")
        assert read(sid) == ("submitting", 0, "")
        outbox.retire_expired_notifications(startup=True)
        assert read(sid) == ("uncertain", 0, "delivery_outcome_unknown")
        assert outbox.retry_pending_notifications() == 0 and outbox._claim(sid) is None
        print("PASS: lost provider reply and process crash after send intent are uncertain, with no automatic retry")

        sid = subscribe("plan-drift")
        outbox.retry_pending_notifications()
        rendering.return_value = [{"text": "changed", "card": None}, plan[1]]
        outbox.retry_pending_notifications()
        assert read(sid) == ("blocked", 1, "delivery_plan_changed")
        rendering.return_value = plan

        sid = subscribe("offline-before-submit")
        with patch.object(outbox, "_delivery_plan", side_effect=ConnectionError("offline")):
            before = transport.call_count
            outbox.retry_pending_notifications()
        assert read(sid) == ("pending", 0, "ConnectionError") and transport.call_count == before
        with session_scope() as db:
            db.get(AssistantNotification, sid).next_retry_at = 0
        outbox.retry_pending_notifications()
        assert read(sid) == ("pending", 1, "")
        outbox.retry_pending_notifications()
        print("PASS: plan drift stops remaining segments; definitely pre-submit failure stays retryable")

        stop = Event()
        stop.set()
        waiting = [subscribe(f"backlog-{i}") for i in range(18)]
        before = transport.call_count
        assert outbox.retry_pending_notifications(stop) == 0 and transport.call_count == before
        with patch.object(outbox, "_PAGE_SIZE", 4):
            assert outbox.retry_pending_notifications() == 4
        assert sum(read(item) is not None for item in waiting) == 4
        assert read(foreign) is None
        with session_scope() as db:
            assert db.get(AssistantSubscription, foreign).status == "active"
        print("PASS: durable backlog pages are bounded and shutdown does not start unclaimed work")

    logical = {"kind": "workflow_event", "user_id": owner, "target_id": "workflow-event-1", "channel": "synthetic",
               "node_id": "node", "chat_id": "chat", "sender_id": "sender"}
    first_id = store.add_subscription({**logical, "reply_ctx": {"_workflow_event": {"message": "original"}}})
    assert store.add_subscription({**logical, "reply_ctx": {"_workflow_event": {"message": "later projection"}}}) == first_id
    with session_scope() as db:
        assert db.get(AssistantSubscription, first_id).reply_ctx["_workflow_event"]["message"] == "original"
    print("PASS: repeated workflow projections reuse the original logical event and frozen content")

    legacy = create_engine("sqlite://")
    Base.metadata.create_all(legacy)
    with legacy.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE assistant_notification_delivery DROP COLUMN plan_hash")
        conn.exec_driver_sql(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        conn.exec_driver_sql("INSERT INTO assistant_notification_delivery "
            "(subscription_id,owner_user_id,target_id,state,attempts) VALUES "
            "(1,'fixture-owner','legacy-ambiguous','pending',2),(2,'fixture-owner','legacy-new','pending',0)")
    apply_additive_migrations(legacy, Base.metadata)
    with legacy.connect() as conn:
        rows = conn.exec_driver_sql("SELECT state FROM assistant_notification_delivery ORDER BY subscription_id").scalars().all()
        assert rows == ["uncertain", "pending"]
    legacy.dispose()
    print("PASS: old attempted pending delivery migrates conservatively; never-attempted work stays pending")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mino-im-outbox-") as root:
        os.environ.update(MINO_NEXUS_DATA_DIR=root, MINO_NEXUS_DEV_DATA_DIR=root)
        import mino_nexus.startup
        check()
