"""Persisted wall-clock limits for Nexus resource queues (not execution attempts)."""
import time

DEFAULT_QUEUE_TIMEOUT_SEC = 900
MAX_QUEUE_TIMEOUT_SEC = 86400
QUEUE_TIMEOUT = "resource_queue_timeout"
QUEUE_TIMEOUT_SUMMARY = "Nexus 资源排队超时，本条未派发、未执行"


def start_wait(doc, entry):
    now = time.time()
    entry.update(queued_at=now, queue_deadline_at=now + timeout_seconds(doc))


def timeout_seconds(doc):
    return (doc.get("execution_policy") or {}).get("queue_timeout_sec") or DEFAULT_QUEUE_TIMEOUT_SEC


def deadline_at(doc, entry):
    if "queued_at" not in entry:
        return None
    # Old durable rows inherit the default from the original enqueue time.
    return entry.get("queue_deadline_at") or entry["queued_at"] + timeout_seconds(doc)


def expired(doc, entry):
    end = deadline_at(doc, entry)
    return end is not None and time.time() >= end


def wait_seconds(doc, entry):
    return max(0, min(2, (deadline_at(doc, entry) or time.time() + 2) - time.time()))


def mark_expired(entry):
    entry.update(state="expired", reason_code=QUEUE_TIMEOUT)
