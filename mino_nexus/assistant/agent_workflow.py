"""Persist Agent progress in Nexus SQL; no device or case actions."""
from datetime import datetime, timezone
import json

from sqlalchemy import text as sql
from mino_nexus.contract.agent_workflow import text, transition, unit_list, workflow_source
from mino_nexus.core.database import session_scope
from mino_nexus.models.agent_workflow import AgentWorkflow


def operate(owner_user_id: str, workflow_id: str, operation: str, args: dict) -> dict:
    owner = text(owner_user_id, "owner_user_id", 128)
    workflow_id = text(workflow_id, "workflow_id", 128)
    with session_scope() as db:
        db.execute(sql("BEGIN IMMEDIATE"))
        row = db.get(AgentWorkflow, (owner, workflow_id))
        old = row.state if row else None
        if operation == "init":
            source_read_id = text(args.get("source_read_id", ""), "source_read_id", 128, required=False)
            if not source_read_id:
                raise ValueError("source_read_id is required")
            # Every init, including an idempotent retry or a legacy-workflow
            # upgrade, revalidates the successful receipt in the same immediate
            # transaction. Explicit compatibility fields must agree instead of
            # being silently replaced by cached workflow values.
            from mino_nexus.casework.case_sources import resolve_successful_read

            canonical = resolve_successful_read(source_read_id, owner, db=db)
            expected_units = canonical["expected_units"]
            if "expected_units" in args and args["expected_units"] is not None:
                supplied_units = unit_list(args["expected_units"], "expected_units", required=False)
                if supplied_units != expected_units:
                    raise ValueError("expected_units do not match successful source read")
            if "source" in args and args["source"] is not None:
                supplied_source = workflow_source(args["source"])
                if supplied_source != canonical["source"]:
                    raise ValueError("source does not match successful source read")
            # Use only the validated receipt snapshot. The transition still
            # compares it with any already-locked workflow identity.
            args = {**args, "source_read_id": canonical["read_id"],
                    "expected_units": expected_units, "source": canonical["source"], "project_id": canonical["project_id"],
                    "case_sources": canonical.get("case_sources", {})}
        if old:
            from copy import deepcopy
            from mino_nexus.casework import run_store
            from mino_nexus.contract.workflow_receipts import reduce_receipts, require_task_scope
            from mino_nexus.platform.identity import execution_user
            old = deepcopy(old)
            with execution_user(owner):
                tasks = {tid: run_store.get(tid) for tid in old.get("task_contexts", {})}
                dispositions, executions = reduce_receipts(old, tasks, owner=owner)
                old["observed_dispositions"] = dispositions
                old["execution_receipts"] = executions
                if operation == "finish":
                    attempt = next((a for a in old["attempts"] if a["attempt_id"] == args.get("attempt_id")), None)
                    if attempt and attempt["stage"] == "verification" and args.get("task_id"):
                        task = tasks.get(args["task_id"])
                        if task is None:
                            raise ValueError("formal_verification_task_missing")
                        require_task_scope(old, task, owner=owner)
                        rows = executions.get(attempt["unit"], [])
                        if not any(r['task_id'] == args['task_id'] for r in rows):
                            raise ValueError('formal_verification_superseded_attempt')
                        if args.get("outcome") == "complete":
                            if dispositions.get(attempt["unit"]) != "verified":
                                raise ValueError("formal_verification_requires_complete_scout_evidence")
                            args = {**args, "disposition": "verified", "evidence": [r['receipt_id'] for r in rows]}
                        elif args.get('disposition') in {'verified', 'bug', 'product_mismatch'}:
                            if dispositions.get(attempt['unit']) not in {'product_mismatch', 'bug'}:
                                raise ValueError('formal_verification_disposition_mismatch')
                            args = {**args, 'evidence': [r['receipt_id'] for r in rows if r.get('receipt_id')]}
                    elif attempt and attempt["stage"] == "verification" and args.get("outcome") == "complete":
                        raise ValueError("formal_verification_requires_task_id")
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        state, result = transition(old, operation, workflow_id, args, now)
        stored = row.state if row else None
        synced = stored is not None and state != stored
        if (row is None or state != row.state) and (operation != "get" or synced):
            if len(json.dumps(state, ensure_ascii=False).encode()) > 2_000_000:
                raise ValueError("Workflow record limit reached; deliver this scope and start a new workflow")
            if row:
                row.state, row.revision, row.updated_at = state, row.revision + 1, now
            else:
                row = AgentWorkflow(owner_user_id=owner, workflow_id=workflow_id, state=state, revision=1, updated_at=now)
                db.add(row)
        return {**result, "revision": row.revision, "updated_at": row.updated_at}


def list_workflows(owner_user_id: str, project_id: str, limit: int = 50, offset: int = 0) -> dict:
    from sqlalchemy import func
    from mino_nexus.contract.agent_workflow import coverage
    with session_scope() as db:
        query = db.query(AgentWorkflow).filter(AgentWorkflow.owner_user_id == owner_user_id)
        if project_id:
            query = query.filter(AgentWorkflow.state["project_id"].as_string() == project_id)
        total = query.with_entities(func.count()).scalar()
        rows = query.order_by(AgentWorkflow.updated_at.desc(), AgentWorkflow.workflow_id).offset(offset).limit(limit).all()
        return {"total": total, "items": [{"workflow_id": row.workflow_id,
                "scope": row.state["scope"], "project_id": row.state.get("project_id", ""),
                "source_status": "locked" if row.state.get("source_read_id") else "drafting",
                "delivery_status": row.state.get("delivery_status", "in_progress"),
                "coverage": coverage(row.state), "revision": row.revision,
                "updated_at": row.updated_at} for row in rows]}
