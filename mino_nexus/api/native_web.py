"""Opt-in, read-only Web pilot. Never accept commands or target URLs from clients."""

import json
import os
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from mino_nexus.api.deps import current_session, require_project_write
from mino_nexus.casework import run_store
from mino_nexus.core.http_util import ok
from mino_nexus.core.stable_digest import digest
from mino_nexus.platform.identity import require_user_id
from mino_nexus.resources import project_store, repo_apps
from mino_nexus.resources import scout_record_store as records

router = APIRouter()


class Start(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{12,100}$")
    binding: str = Field(pattern=r"^[0-9a-f]{64}$")
    parent_task_id: str = Field(default="", max_length=160)


def _preset():
    from mino_nexus.core import protocol as p

    raw = os.getenv("MINO_NATIVE_WEB_JSON")
    if not raw:
        return None
    try:
        item = json.loads(raw)
        if (
            not isinstance(item, dict)
            or set(item)
            != {
                "project_id",
                "app_id",
                "env_surface",
                "sn",
                "revision",
                "repo_url",
                "base_url",
                "source_id",
                "lock_sha256",
                "source_sha256",
                "case_id",
            }
            or not all(isinstance(v, str) and v.strip() for v in item.values())
        ):
            raise ValueError
        item.update(env_profile="test", script_path=f"native/{item['case_id']}.spec.ts")
        p.load_script_run(
            p.dump_script_run(
                p.ScriptRun(
                    run_id="preview",
                    session_id="preview",
                    execution_kind="native",
                    platform="web",
                    inputs={k: item[k] for k in ("base_url", "lock_sha256", "source_id", "source_sha256")},
                    **{k: item[k] for k in ("revision", "repo_url", "case_id", "sn", "script_path")},
                )
            )
        )
        return item
    except (TypeError, ValueError):
        return None


def _eligible(doc, preset, rows):
    from mino_nexus.loop.debug_cases import _leases_released

    if (
        not preset
        or doc.get("business_baseline_pending")
        or (doc.get("execution_selection") or {}).get("native_binding") != digest(preset)
        or doc.get("execution_kind") != "native"
        or run_store.task_is_live(doc)
        or doc.get("write_safety")
        or len(rows) != 1
    ):
        return False
    row = rows[0]
    receipt = row["summary"]
    return bool(
        row["owner_user_id"] == require_user_id()
        and receipt.get("sealed")
        and receipt.get("execution_started") == "yes"
        and receipt.get("execution_stopped") is True
        and receipt.get("browser_closed") is True
        and not receipt.get("resource_isolated")
        and receipt.get("native_result")
        and not records.manually_closed(row)
        and not records.execution_outcome_unknown(row)
        and not records.resource_isolated(row)
        and records.release_evidence_confirmed(row)
        and _leases_released(doc["run_id"], row["session_id"], require_user_id())
    )


def _owned(task_id, sess):
    doc = run_store.get(task_id)
    if not doc or doc.get("owner_user_id") != require_user_id():
        raise HTTPException(404, "task_not_found")
    require_project_write(doc["project_id"], sess)
    return doc


@router.get("/native-preset")
def preset(sess: Annotated[dict, Depends(current_session)]):
    item = _preset()
    if not item:
        return ok({"enabled": False})
    require_project_write(item["project_id"], sess)
    return ok(
        {
            "enabled": True,
            "binding": digest(item),
            **{k: item[k] for k in ("case_id", "app_id", "env_profile", "env_surface", "revision")},
        }
    )


@router.get("/reports/{task_id}")
def report(task_id: str, sess: Annotated[dict, Depends(current_session)]):
    doc = _owned(task_id, sess)
    rows = records.for_task(task_id)
    summaries = {r["session_id"]: r["summary"] for r in rows if r["owner_user_id"] == require_user_id()}
    units = []
    for case in doc["cases"]:
        summary = summaries.get(case.get("report_run_id")) or {}
        units.append(
            {
                **{
                    k: case.get(k)
                    for k in (
                        "case_id",
                        "name",
                        "execution_unit_id",
                        "status",
                        "reason_code",
                        "summary",
                        "elapsed_ms",
                        "report_run_id",
                        "expected_raw",
                    )
                },
                "sealed": summary.get("sealed", False),
                "native_result": summary.get("native_result"),
                "test_report": summary.get("test_report") or case.get("test_report"),
            }
        )
    return ok(
        {
            **{
                k: doc.get(k)
                for k in (
                    "run_id",
                    "status",
                    "started_at",
                    "finished_at",
                    "app_name",
                    "execution_kind",
                    "revision",
                    "derived_from",
                    "error",
                    "env_profile",
                    "sn",
                )
            },
            "cases": units,
            "live": run_store.task_is_live(doc),
            "can_rerun": _eligible(doc, _preset(), rows),
        }
    )


@router.post("/native-runs")
def start(body: Start, sess: Annotated[dict, Depends(current_session)]):
    from mino_nexus.loop.case_runner import run_cases

    item = _preset()
    if not item or digest(item) != body.binding:
        raise HTTPException(409, "native_preset_changed")
    pid = item["project_id"]
    require_project_write(pid, sess)
    app = project_store.find_app(item["app_id"])
    if not app or app.get("project_id") != pid or repo_apps.has_app(pid, item["app_id"]) is False:
        raise HTTPException(409, "native_app_mismatch")
    parent = body.parent_task_id
    if parent and not _eligible(_owned(parent, sess), item, records.for_task(parent)):
        raise HTTPException(409, "native_parent_not_released_or_changed")
    try:
        snapshot = run_cases(
            app,
            native=item,
            platform="web",
            sn=item["sn"],
            env_profile=item["env_profile"],
            env_surface=item["env_surface"],
            revision=item["revision"],
            derived_from=parent,
            case_inputs={
                item["case_id"]: {
                    k: item[k] for k in ("base_url", "lock_sha256", "source_id", "source_sha256")
                }
            },
            case_wall_budget_sec=120,
            client_request_id=body.client_request_id,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return ok({"run_id": snapshot["run_id"], "request_id": body.client_request_id})
