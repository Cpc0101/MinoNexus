from __future__ import annotations

from copy import deepcopy
import hashlib
import json

from sqlalchemy import text as sql

from mino_nexus.contract.workflow_results import TARGET_KEYS
from mino_nexus.core.database import session_scope
from mino_nexus.models.agent_workflow import AgentWorkflow

_PLATFORMS = {"web": {"web"}, "ios": {"ios"}, "android": {"android"}, "desktop": {"desktop", "mac", "win"}}


def _target_id(target: dict, inputs_hash: str) -> str:
    raw = json.dumps({**{k: target.get(k, "") for k in TARGET_KEYS}, "inputs_hash": inputs_hash}, sort_keys=True)
    return "fabric-" + hashlib.sha256(raw.encode()).hexdigest()[:24]


def _resolve(state: dict, payload: dict) -> dict:
    ref = payload["workflow"]
    if not state.get("source_read_id"):
        raise ValueError("workflow_source_unlocked")
    if payload.get("project_id") != state.get("project_id"):
        raise ValueError("workflow_admission_scope_mismatch")
    if state.get("testing_plan"):
        raise ValueError("workflow_testing_plan_fabric_unsupported")
    app_id, env_name = payload.get("app_id") or "", payload.get("env_name") or ""
    if not app_id or not env_name:
        raise ValueError("workflow_run_requires_app_id_and_env_name")
    matrix = state.get("target_matrix") or []
    if not matrix:
        raise ValueError("workflow_target_matrix_required")
    selection = state.get("selection") if isinstance(state.get("selection"), dict) else {}
    selected = ([str(u) for u in selection.get("case_ids") or []] if selection.get("kind") == "smoke"
                else list(state.get("expected_units") or []))
    if len(set(payload["cases"])) != len(payload["cases"]):
        raise ValueError("workflow_duplicate_cases")
    platforms = _PLATFORMS.get(payload["platform"], set())
    inputs_hash = ref.get("inputs_hash", "")
    targets = {}
    for case in payload["cases"]:
        if case not in selected:
            raise ValueError("case_not_in_selection_scope")
        candidates = [t for t in matrix if case in t.get("case_ids", [])
                      and t.get("app_id") == app_id and t.get("environment") == env_name
                      and t.get("platform") in platforms
                      and ("surface" not in ref or t.get("surface") == ref["surface"])
                      and ("build" not in ref or t.get("build") == ref["build"])
                      and (not t.get("inputs_hash") or t["inputs_hash"] == inputs_hash)]
        if not candidates:
            raise ValueError("workflow_target_scope_mismatch")
        if len(candidates) > 1:
            raise ValueError("workflow_target_ambiguous_specify_surface_or_build")
        target = candidates[0]
        targets[case] = {"target": {k: target.get(k, "") for k in TARGET_KEYS},
                         "inputs_hash": target.get("inputs_hash", "")}
        if not state.get("testing_plan") and (state.get("execution_policy") or {}).get("execution_strategy") == "case_first":
            binding = ((state.get("incremental_bindings") or {}).get(env_name) or {}).get(case)
            if binding and (binding.get("script_revision") != payload["revision"]
                            or binding.get("source_read_id") != state["source_read_id"]):
                raise ValueError("workflow_case_script_binding_changed")
    return {"workflow_id": state["workflow_id"], "source_read_id": state["source_read_id"],
            "source_content_hash": (state.get("source") or {}).get("content_hash"), "targets": targets,
            "ref": dict(ref)}


def prepare(owner_user_id: str, payload: dict) -> dict:
    """Validate a Fabric run against a locked workflow and return the binding stored on the run."""
    workflow_id = payload["workflow"]["workflow_id"]
    with session_scope() as db:
        row = db.get(AgentWorkflow, (owner_user_id, workflow_id))
        if row is None:
            raise ValueError("workflow_not_found")
        return _resolve(deepcopy(row.state), payload)


def _executions(run: dict, binding: dict) -> list[dict]:
    rows = []
    for case in run["cases"]:
        entry = binding["targets"][case]
        rows.append({"unit": case, "target_id": _target_id(entry["target"], entry["inputs_hash"]),
                     "target": deepcopy(entry["target"]), "inputs_hash": entry["inputs_hash"],
                     "script_commit": run["revision"], "kind": "fabric"})
    return rows


def admit(owner_user_id: str, run: dict) -> None:
    """Record the run in the workflow's task_contexts so its receipts can satisfy verification."""
    binding = run.get("workflow_binding") or {}
    workflow_id = binding.get("workflow_id")
    if not workflow_id:
        raise ValueError("workflow_binding_missing")
    from mino_nexus.contract.quality import now

    with session_scope() as db:
        db.execute(sql("BEGIN IMMEDIATE"))
        row = db.get(AgentWorkflow, (owner_user_id, workflow_id))
        if row is None:
            raise ValueError("workflow_not_found")
        state = deepcopy(row.state)
        payload = {"workflow": binding.get("ref") or {"workflow_id": workflow_id}, "project_id": run.get("project_id"),
                   "app_id": run.get("app_id"), "env_name": run.get("env_name"), "platform": run["platform"],
                   "cases": run["cases"], "revision": run["revision"]}
        if _resolve(state, payload) != binding:
            raise ValueError("workflow_source_changed")
        executions = _executions(run, binding)
        contexts = state.setdefault("task_contexts", {})
        run_id = run["run_id"]
        if run_id in contexts:
            if contexts[run_id].get("executions") != executions:
                raise ValueError("workflow_admission_conflict")
            return
        contexts[run_id] = {"sequence": max((c.get("sequence", 0) for c in contexts.values()), default=0) + 1,
                            "executions": executions, "revision": run["revision"], "app_id": run.get("app_id") or "",
                            "env_profile": run.get("env_name") or "", "admitted_at": run["created_at"],
                            "kind": "fabric", "platform": run["platform"], "device_id": run.get("device_id") or ""}
        for execution in executions:
            receipts = state.setdefault("execution_receipts", {}).setdefault(execution["unit"], [])
            receipts[:] = [r for r in receipts if r.get("target_id") != execution["target_id"]]
            receipts.append({"unit": execution["unit"], "target_id": execution["target_id"], "task_id": run_id,
                             "target": deepcopy(execution["target"]), "inputs_hash": execution["inputs_hash"],
                             "status": "pending", "disposition": "unconfirmed", "admitted_at": run["created_at"],
                             "executed": False, "judged": False})
            state.setdefault("observed_dispositions", {})[execution["unit"]] = "unconfirmed"
        state["delivery_status"] = "in_progress"
        if len(json.dumps(state, ensure_ascii=False).encode()) > 64_000_000:
            raise ValueError("Workflow storage limit reached")
        row.state, row.revision, row.updated_at = state, row.revision + 1, now()
