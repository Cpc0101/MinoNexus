"""Immutable native release allow-list. Clients select opaque bindings, never commands."""

import json
import os
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from mino_nexus.api.deps import current_session, require_project_write
from mino_nexus.casework import run_store
from mino_nexus.core import protocol as p
from mino_nexus.core.http_util import ok
from mino_nexus.core.stable_digest import digest
from mino_nexus.platform.identity import require_user_id
from mino_nexus.resources import project_store, repo_apps
from mino_nexus.resources import scout_record_store as records
from mino_nexus.resources.access_scope import require_owned_device

router = APIRouter()
Binding = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_SCOPE = (
    "project_id",
    "app_id",
    "env_profile",
    "env_surface",
    "sn",
    "revision",
    "repo_url",
    "lock_sha256",
)


class Start(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{12,100}$")
    binding: Binding | None = None
    bindings: list[Binding] = Field(default_factory=list, max_length=32)
    parent_task_id: str = Field(default="", max_length=160)


def _inputs(item):
    target = "bundle_id" if "bundle_id" in item else "base_url"
    return {k: item[k] for k in (target, "lock_sha256", "source_id", "source_sha256")}


def _platform(item):
    return "ios" if "bundle_id" in item else "web"


def _group(item):
    return digest(
        {
            k: item[k]
            for k in (*_SCOPE, "bundle_id" if _platform(item) == "ios" else "base_url")
        }
    )


def _catalog():
    filename = os.getenv("MINO_NATIVE_CATALOG")
    legacy = os.getenv("MINO_NATIVE_WEB_JSON")
    if not filename and not legacy:
        return {}
    result, seen, targets = {}, set(), {}
    try:
        if filename:
            file = Path(filename)
            if not file.is_absolute() or file.stat().st_size > 2**20:
                raise ValueError
            rows = json.loads(file.read_text(encoding="utf-8"))
        else:
            rows = [json.loads(legacy)]
        if not isinstance(rows, list) or len(rows) > 512:
            raise ValueError
        for row in rows:
            if not isinstance(row, dict) or not all(
                isinstance(v, str) and v.strip() == v and v for v in row.values()
            ):
                raise ValueError
            title = row.pop("title", "") if filename else ""
            if not filename and ("env_profile" in row or "bundle_id" in row):
                raise ValueError
            row.setdefault("env_profile", "test")
            target = "bundle_id" if "bundle_id" in row else "base_url"
            if (
                set(row) != {*_SCOPE, target, "case_id", "source_id", "source_sha256"}
                or len(title) > 180
            ):
                raise ValueError
            row["script_path"] = f"native/{row['case_id']}.spec.ts"
            p.load_script_run(
                p.dump_script_run(
                    p.ScriptRun(
                        run_id="preview",
                        session_id="preview",
                        execution_kind="native",
                        platform=_platform(row),
                        inputs=_inputs(row),
                        **{
                            k: row[k]
                            for k in (
                                "revision",
                                "repo_url",
                                "case_id",
                                "sn",
                                "script_path",
                            )
                        },
                    )
                )
            )
            key = (tuple(row[k] for k in _SCOPE), row["case_id"])
            if targets.setdefault(key[0], _group(row)) != _group(row) or key in seen:
                raise ValueError
            seen.add(key)
            result[digest(row)] = (row, title)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise HTTPException(503, "native_catalog_invalid") from exc
    return result


def _target(item, sess):
    from mino_nexus.loop.scout_record_tasks import native_blocker
    from mino_nexus.resources.node_registry import get_registry

    pid = item["project_id"]
    require_project_write(pid, sess)
    require_owned_device(item["sn"])
    app = project_store.find_app(item["app_id"])
    if (
        not app
        or app.get("project_id") != pid
        or repo_apps.has_app(pid, item["app_id"]) is False
    ):
        raise HTTPException(409, "native_app_mismatch")
    node, _ = get_registry().resolve(item["sn"])
    issue = native_blocker(
        node, _platform(item), item["sn"], item["revision"], item["lock_sha256"]
    )
    if node and (
        item["sn"] not in node.devices
        or node.devices[item["sn"]].platform != _platform(item)
    ):
        issue = "设备平台不匹配"
    return app, issue


@router.get("/native-catalog")
def catalog(sess: Annotated[dict, Depends(current_session)]):
    groups = {}
    for binding, (item, title) in _catalog().items():
        key = _group(item)
        if key not in groups:
            try:
                app, issue = _target(item, sess)
            except HTTPException as exc:
                if exc.status_code not in (403, 404, 409):
                    raise
                continue
            project = project_store.find_project(item["project_id"]) or {}
            groups[key] = {
                **{k: item[k] for k in (*_SCOPE[:6], "lock_sha256")},
                "project": project.get("name") or item["project_id"],
                "app": app.get("name") or item["app_id"],
                "platform": _platform(item),
                "issue": issue,
                "scripts": [],
            }
        groups[key]["scripts"].append(
            {
                "binding": binding,
                "case_id": item["case_id"],
                "title": title,
                "source_id": item["source_id"],
            }
        )
    return ok({"groups": list(groups.values())})


@router.get("/native-preset")
def preset(sess: Annotated[dict, Depends(current_session)]):
    choices = _catalog()
    if len(choices) != 1:
        return ok({"enabled": False})
    binding, (item, _) = next(iter(choices.items()))
    if _platform(item) != "web" or item["env_profile"] != "test":
        return ok({"enabled": False})
    require_project_write(item["project_id"], sess)
    require_owned_device(item["sn"])
    return ok(
        {
            "enabled": True,
            "binding": binding,
            **{
                k: item[k]
                for k in ("case_id", "app_id", "env_profile", "env_surface", "revision")
            },
        }
    )


def _selection(keys, choices):
    if (
        not keys
        or len(keys) > 32
        or len(set(keys)) != len(keys)
        or any(k not in choices for k in keys)
    ):
        raise HTTPException(409, "native_preset_changed")
    scripts = [choices[k][0] for k in keys]
    if len({_group(spec) for spec in scripts}) != 1:
        raise HTTPException(409, "native_batch_scope_mismatch")
    first = scripts[0]
    return first if len(scripts) == 1 else {**first, "scripts": scripts}


def _eligible(doc, item, rows):
    from mino_nexus.loop.debug_cases import _leases_released

    selection = doc.get("execution_selection") or {}
    cases = doc.get("cases") or []
    if (
        doc.get("business_baseline_pending")
        or selection.get("native_binding") != digest(item)
        or doc.get("execution_kind") != "native"
        or run_store.task_is_live(doc)
        or doc.get("write_safety")
        or not rows
        or len(rows) != len(cases)
        or len(cases) != len(item.get("scripts", [item]))
        or {r["session_id"] for r in rows} != {c.get("report_run_id") for c in cases}
    ):
        return False
    for row in rows:
        receipt = row["summary"]
        if (
            _platform(item) == "ios"
            and (receipt.get("native_result") or {}).get("appium_session_closed")
            is not True
        ):
            return False
        if not (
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
        ):
            return False
    return True


def _rerunnable(doc, rows):
    if doc.get("execution_kind") != "native" or run_store.task_is_live(doc):
        return []
    selection = doc.get("execution_selection") or {}
    keys = selection.get("native_bindings") or [selection.get("native_binding")]
    try:
        item = _selection(keys, _catalog())
    except HTTPException:
        return []
    return keys if _eligible(doc, item, rows) else []


def _owned(task_id, sess):
    doc = run_store.get(task_id)
    if not doc or doc.get("owner_user_id") != require_user_id():
        raise HTTPException(404, "task_not_found")
    require_project_write(doc["project_id"], sess)
    return doc


@router.get("/reports/{task_id}")
def report(task_id: str, sess: Annotated[dict, Depends(current_session)]):
    doc = _owned(task_id, sess)
    rows = records.for_task(task_id)
    summaries = {
        r["session_id"]: r["summary"]
        for r in rows
        if r["owner_user_id"] == require_user_id()
    }
    bindings = _rerunnable(doc, rows)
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
            "can_rerun": bool(bindings),
            "bindings": bindings,
            "platform": doc.get("platform"),
        }
    )


@router.post("/native-runs")
def start(body: Start, sess: Annotated[dict, Depends(current_session)]):
    from mino_nexus.loop.case_runner import run_cases

    if bool(body.binding) == bool(body.bindings):
        raise HTTPException(422, "native_selection_required")
    item = _selection([body.binding] if body.binding else body.bindings, _catalog())
    app, _ = _target(item, sess)
    parent = body.parent_task_id
    if parent and not _eligible(_owned(parent, sess), item, records.for_task(parent)):
        raise HTTPException(409, "native_parent_not_released_or_changed")
    mobile = _platform(item) == "ios"
    try:
        snapshot = run_cases(
            app,
            native=item,
            platform=_platform(item),
            sn=item["sn"],
            env_profile=item["env_profile"],
            env_surface=item["env_surface"],
            revision=item["revision"],
            derived_from=parent,
            case_inputs={
                spec["case_id"]: _inputs(spec) for spec in item.get("scripts", [item])
            },
            case_wall_budget_sec=240 if mobile else 120,
            max_parallelism=1 if "scripts" in item else 0,
            client_request_id=body.client_request_id,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return ok({"run_id": snapshot["run_id"], "request_id": body.client_request_id})
