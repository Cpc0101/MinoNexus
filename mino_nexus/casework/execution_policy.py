"""Persisted absolute limits. Model retries and process restarts cannot extend them."""
import time


from mino_nexus.resources.run_budget import deadline, remaining  # noqa: F401


from mino_nexus.contract.batch_policy import SCOUT_ADMISSION_WAIT_SECONDS


def start_attempt(run_id, case, *, scoped_admission=False):
    from mino_nexus.casework import run_store
    from mino_nexus.contract.step_pointer import compute_case_wall_budget_sec
    with run_store.locked():
        doc = run_store.get(run_id)
        if not doc or not run_store.task_is_live(doc) or run_store.cancel_requested(run_id):
            raise ValueError("task_not_running")
        current = next((row for row in doc.get("cases") or [] if row.get("execution_unit_id") == case.get("execution_unit_id")), None)
        if current is None:
            raise ValueError("execution_unit_missing")
        if doc.get("execution_kind") == "debug":
            current["status"] = "running"
            run_store.put(doc)
            return 0
        if scoped_admission:
            end = current.get("scout_admission_deadline_at") or time.time() + SCOUT_ADMISSION_WAIT_SECONDS
            if (doc.get("execution_policy") or {}).get("run_wall_budget_sec"):
                batch = deadline(doc)
                end = min(end, batch) if batch else end
            current.update(scout_admission_deadline_at=end, status="running")
            run_store.put(doc)
            case["scout_admission_deadline_at"] = end
            return end
        end = current.get("attempt_deadline_at") or time.time() + compute_case_wall_budget_sec(current)
        batch = deadline(doc)
        end = min(end, batch) if batch else end
        current["attempt_deadline_at"] = end
        current["status"] = "running"
        run_store.put(doc)
        case["attempt_deadline_at"] = end
        return end


def expire_runs():
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.casework import run_store
    from mino_nexus.records.write_state import unresolved
    from mino_nexus.resources.device_admission import public_account_waits, public_waits
    expired = []
    offset = 0
    while True:
        rows = run_store._fetch_payloads(limit=80, offset=offset, status="running")
        if not rows:
            break
        for snapshot in rows:
            if remaining(snapshot) != 0:
                continue
            if snapshot.get("cancel_requested"):
                with execution_user(snapshot["owner_user_id"]):
                    from mino_nexus.resources.scout_record_store import for_task
                    existing_records = for_task(snapshot["run_id"])
                if existing_records and all(r.get("cancel_requested") for r in existing_records):
                    admitted = {
                        (r.get("payload") or {}).get("execution_unit_id")
                        for r in existing_records
                        if (r.get("payload") or {}).get("execution_unit_id")
                    }
                    legacy = {
                        (r["case_id"], r["sn"])
                        for r in existing_records
                        if not (r.get("payload") or {}).get("execution_unit_id")
                    }
                    has_pending_unadmitted = any(
                        c.get("status") == "pending"
                        and c.get("execution_unit_id") not in admitted
                        and (c.get("case_id"), c.get("sn")) not in legacy
                        for c in (snapshot.get("cases") or [])
                    )
                    if not has_pending_unadmitted:
                        continue
            with execution_user(snapshot["owner_user_id"]):
                with run_store.locked():
                    doc = run_store.get(snapshot["run_id"])
                    if not doc or not run_store.task_is_live(doc):
                        continue
                    if (public_waits(doc) or public_account_waits(doc)) and not (doc.get("execution_policy") or {}).get("run_wall_budget_sec"):
                        continue
                    from mino_nexus.resources.scout_record_store import for_task
                    records = for_task(doc["run_id"])
                    if records:
                        from mino_nexus.resources.scout_receipt_verification import active
                        if not any(active(record.get("context")) for record in records):
                            run_store.cancel_run(doc["run_id"], reason="batch_deadline_exceeded")
                        continue
                    for guard in unresolved(doc):
                        guard.update(state="isolated", isolation_reason="batch_deadline_exceeded")
                    for case in doc.get("cases") or []:
                        if case.get("status") in {"pending", "running"}:
                            case.update(status="blocked", reason_code="batch_deadline_exceeded",
                                execution_started="no" if case.get("status") == "pending" else "unknown",
                                summary="批次预算已耗尽；未确认资源继续隔离")
                    run_store.put(doc)
                    run_store.finish(doc["run_id"], status="failed", error="batch_deadline_exceeded")
                    expired.append(doc["run_id"])
        # Finished rows leave the live set. Count only surviving rows for next page.
        offset += sum(row["run_id"] not in expired for row in rows)
    return expired
