"""创建回归任务并落库。逐条执行在 case_exec。"""
from __future__ import annotations


from mino_nexus.action_space.scheme import normalize_action_scheme
from mino_nexus.platform.identity import require_user_id


import time
from datetime import datetime
from typing import Any, Optional

from mino_nexus.resources import app_automation as aas
from mino_nexus.resources import project_store as ps
from mino_nexus.casework import run_store
from mino_nexus.resources import ui_devices
from mino_nexus.resources.queue_deadline import DEFAULT_QUEUE_TIMEOUT_SEC, MAX_QUEUE_TIMEOUT_SEC
from mino_nexus.platform.llm.client import resolve_regression_provider
from mino_nexus.core.log import SLog
from mino_nexus.loop.observe.agent_stream import emit_testing_task
from mino_nexus.loop.observe.persist_run_finish import persist_run_finish
from mino_nexus.runtime.run_context import device_platform_kind

TAG = "CaseRunner"
_SYNC_WAIT_BUDGET_SEC = 600.0


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _pick_online_sns() -> list[str]:
    return [
        str(d.get("sn") or "")
        for d in ui_devices.ui_devices()
        if (
            d.get("status") == "online"
            and not d.get("admission_blocker")
            and not d.get("node_draining")
            and not d.get("session_invalidation_pending")
            and d.get("sn")
        )
    ]


def _platform_of(sn: str, fallback: str = "android") -> str:
    for d in ui_devices.ui_devices():
        if d.get("sn") == sn:
            return device_platform_kind(str(d.get("type") or ""), d.get("channels"), sn=sn)
    return fallback


def _sn_for_case_index(
    index: int,
    device_sns: list[str],
    *,
    coverage: str,
) -> str:
    """once + 多机：轮询分片；单机或 per_device 外层已展开。"""
    if not device_sns:
        return ""
    cov = str(coverage or "once").strip().lower()
    if cov == "once" and len(device_sns) > 1:
        return device_sns[index % len(device_sns)]
    return device_sns[0]


def _worker_sns_for_cases(cases: list[dict[str, Any]], doc: dict[str, Any]) -> list[str]:
    """本 run 上实际有 case 绑定的设备列表（保持 sns 顺序）。"""
    bound = {str(c.get("sn") or "").strip() for c in cases if str(c.get("sn") or "").strip()}
    if not bound:
        head = str(doc.get("sn") or "").strip()
        return [head] if head else []
    order: list[str] = []
    for sn in list(doc.get("sns") or []):
        s = str(sn or "").strip()
        if s and s in bound and s not in order:
            order.append(s)
    for s in sorted(bound):
        if s not in order:
            order.append(s)
    return order


def apply_case_wall_budget(cases: list[dict], cap: int) -> list[dict]:
    """Cap each case after matrix expansion; a shorter per-case value still wins."""
    if int(cap or 0) <= 0:
        return cases
    for case in cases:
        try:
            existing = int(case.get("wall_budget_sec") or 0)
        except (TypeError, ValueError):
            existing = 0
        case["wall_budget_sec"] = min(existing, cap) if existing > 0 else cap
    return cases


def run_cases(
    app: dict[str, Any],
    *,
    sn: str = "",
    sns: Optional[list[str]] = None,
    pool_tags: Optional[list[str]] = None,
    coverage: str = "",
    platform: str = "android",
    case_ids: Optional[list[str]] = None,
    include_tags: Optional[list[str]] = None,
    exclude_tags: Optional[list[str]] = None,
    start_index: int = 0,
    async_exec: bool = True,
    run_type: str = "manual",
    requirement_id: str = "",
    release_id: str = "",
    slot_id: str = "",
    provider_id: str = "",
    playwright_headless: bool = True,
    env_profile: str = "",
    env_surface: str = "",
    action_scheme: str = "dom_preferred",
    plugin_user_id: str = "",
    execution_mode: str = "agent",
    client_request_id: str = "",
    derived_from: str = "",
    expected_build: str = "",
    revision: str = "",
    script_targets: Optional[list[dict[str, Any]]] = None,
    case_inputs: Optional[dict[str, Any]] = None,
    case_matrix: Optional[dict[str, Any]] = None,
    case_wall_budget_sec: int = 0,
    run_wall_budget_sec: int = 0,
    queue_timeout_sec: int = DEFAULT_QUEUE_TIMEOUT_SEC,
    max_parallelism: int = 0,
    phase_budgets: Optional[dict[str, int]] = None,
    source_context: Optional[dict[str, Any]] = None,
    debug: Optional[dict[str, Any]] = None,
    debug_origin: Optional[dict[str, Any]] = None,
    workflow_id: str = "",
    plan_part_id: str = "",
    rerun_request_id: str = "",
    rerun_base_run_id: str = "",
    quality_binding: Optional[dict[str, Any]] = None,
    quality_baseline_id: str = "",
    quality_context_id: str = "",
    native: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    phases: list[tuple[str, int]] = []

    def mark(name: str) -> None:
        phases.append((name, int((time.perf_counter() - t0) * 1000)))

    execution_mode = "native" if native else "agent"  # Public labels never select the engine.
    action_scheme = normalize_action_scheme(action_scheme)
    require_user_id(plugin_user_id or None)
    from mino_nexus.core.stable_digest import digest
    from mino_nexus.loop.script_targets import normalize_script_targets
    from mino_nexus.casework.case_selection import select_cases_by_tags, tags_requested
    from mino_nexus.casework.case_store import normalize_case_tags

    if quality_context_id and not quality_baseline_id:
        raise ValueError("quality_baseline_required")
    if quality_binding and quality_baseline_id:
        raise ValueError("quality_binding_conflict")
    targets = normalize_script_targets(script_targets)
    # Resolve the run environment before anything is selected or leased: the
    # reuse-plan gate is per environment, so a mismatched env must fail here
    # instead of after devices were picked and a run was expanded.
    from mino_nexus.resources.project_env import resolve_run_env_profile

    cfg = aas.get_automation_config(app)
    project_id = str(app.get("project_id") or "")
    env_doc: dict[str, Any] = {}
    if project_id:
        try:
            env_doc = ps.project_env(project_id)
        except KeyError:
            env_doc = {}
    resolved_env = resolve_run_env_profile(
        env_doc,
        requested=str(env_profile or "").strip(),
        automation_default=str(cfg.get("env_profile") or "").strip(),
    )
    workflow_binding: dict[str, Any] = {}
    if targets and not debug:
        from mino_nexus.casework.workflow_gate import require_run_scope

        workflow_binding = require_run_scope(
            require_user_id(plugin_user_id or None),
            workflow_id,
            project_id=project_id,
            environment=resolved_env,
            plan_part_id=plan_part_id,
            revision=str(revision or "").strip(),
            targets=targets,
        )
    include_tags = normalize_case_tags(include_tags)
    exclude_tags = normalize_case_tags(exclude_tags)
    if (debug or targets) and tags_requested(include_tags, exclude_tags):
        raise ValueError("tag_filters_require_case_library")
    from mino_nexus.core.protocol import validate_case_inputs, validate_source_context
    case_wall_budget_sec = int(case_wall_budget_sec or 0)
    if not 0 <= case_wall_budget_sec <= 86400:
        raise ValueError("case_wall_budget_invalid")
    if type(run_wall_budget_sec) is not int or not 0 <= run_wall_budget_sec <= 86400:
        raise ValueError("run_wall_budget_invalid")
    if type(queue_timeout_sec) is not int or not 1 <= queue_timeout_sec <= MAX_QUEUE_TIMEOUT_SEC:
        raise ValueError("queue_timeout_invalid")
    if type(max_parallelism) is not int or not 0 <= max_parallelism <= 64:
        raise ValueError("run_parallelism_invalid")
    from mino_nexus.core.protocol import validate_phase_budgets
    phase_budgets = validate_phase_budgets(phase_budgets)
    case_inputs = validate_case_inputs(case_inputs)
    from mino_nexus.casework.data_matrix import validate as validate_matrix, expand as expand_matrix
    case_matrix = validate_matrix(case_matrix)
    if debug and case_matrix:
        raise ValueError("debug_matrix_not_supported")
    source_context = validate_source_context(source_context)
    if client_request_id and (len(client_request_id) > 160 or not all(character.isalnum() or character in "_.:-" for character in client_request_id)):
        raise ValueError("run_request_id_invalid")
    requested_sn = str(sn or "").strip()
    requested_sns: list[str] = []
    for item in [requested_sn, *(sns or [])]:
        value = str(item or "").strip()
        if value and value not in requested_sns:
            requested_sns.append(value)
    from mino_nexus.resources.device_targets import normalize_target_sns

    device_sns, env_surface = normalize_target_sns(
        app, requested_sns, surface=env_surface, profile=env_profile,
    )
    clean_pool_tags = [str(t or "").strip() for t in (pool_tags or []) if str(t or "").strip()]
    request_digest = digest({"app_id": app.get("id"), "sn": device_sns[0] if device_sns else "", "sns": device_sns, **({"pool_tags": clean_pool_tags} if clean_pool_tags else {}), "coverage": coverage,
        "platform": platform, "case_ids": case_ids, "include_tags": include_tags, "exclude_tags": exclude_tags,
        "start_index": start_index, "run_type": run_type,
        "requirement_id": requirement_id, "release_id": release_id, "slot_id": slot_id,
        "provider_id": provider_id, "playwright_headless": playwright_headless, "env_profile": env_profile,
        "env_surface": env_surface, "action_scheme": action_scheme, "execution_mode": execution_mode, "expected_build": expected_build,
        "revision": revision, "workflow_id": workflow_id, "plan_part_id": plan_part_id, **({"rerun_request_id": rerun_request_id, "rerun_base_run_id": rerun_base_run_id} if rerun_request_id or rerun_base_run_id else {}), "script_targets": targets, "case_inputs": case_inputs, "case_matrix": case_matrix, "case_wall_budget_sec": case_wall_budget_sec, "run_wall_budget_sec": run_wall_budget_sec, **({"queue_timeout_sec": queue_timeout_sec} if queue_timeout_sec != DEFAULT_QUEUE_TIMEOUT_SEC else {}), "max_parallelism": max_parallelism, "phase_budgets": phase_budgets, "source_context": source_context, "debug": debug, "debug_origin": debug_origin or {}, "quality_binding": quality_binding or {}, "quality_baseline_id": quality_baseline_id, "quality_context_id": quality_context_id})
    if native:
        request_digest = digest([request_digest, native, derived_from])
    if client_request_id:
        from mino_nexus.core.database import session_scope
        from mino_nexus.models.run_admission import RunAdmission
        with session_scope() as database:
            receipt = database.query(RunAdmission).filter_by(owner_user_id=require_user_id(), request_id=client_request_id).one_or_none()
            if receipt:
                if receipt.request_digest != request_digest:
                    raise ValueError("run_request_conflict")
                original = run_store.get(receipt.run_id)
                if original is None:
                    raise ValueError("run_receipt_target_missing")
                return run_store.to_task_json(original)
    from mino_nexus.resources.access_scope import require_owned_device
    for owned_sn in device_sns:
        require_owned_device(owned_sn)
    cov = str(coverage or "").strip().lower()
    if cov not in ("", "once", "per_device"):
        raise ValueError("coverage 必须是 once 或 per_device")
    if device_sns and (not cov or len(device_sns) == 1):
        cov = "once"
    cov = cov or "once"

    skipped_cases: list[dict[str, Any]] = []
    execution_selection: dict[str, Any]
    if native:
        cases = [{"case_id": spec["case_id"], "name": spec["case_id"], "project_id": project_id,
                  "script_path": spec["script_path"], "source_revision_id": spec["source_sha256"]}
                 for spec in native.get("scripts", [native])]
        requested_total = len(cases)
        cases, execution_selection = select_cases_by_tags(cases, source_revision=revision)
    elif debug:
        cases = [{"case_id": "debug", "name": "本机编写调试", "project_id": app.get("project_id"), "script_path": "debug.py", "run_purpose": "authoring"}]
        requested_total = 1
        cases, execution_selection = select_cases_by_tags(cases, source_revision=revision)
    elif targets:
        cases = []
        requested_total = 0
        execution_selection = {
            "filters": {"include_tags": [], "exclude_tags": []}, "matched_count": 0,
            "selected_case_ids": [], "skipped": [], "source_revision": str(revision or "").strip(),
            "selected_case_revisions": {},
        }
    else:
        all_cases = aas.list_app_cases(app)
        if case_ids is not None:
            by_id = {str(c.get("case_id")): c for c in all_cases if c.get("case_id")}
            candidates = [by_id[str(cid)] for cid in case_ids if str(cid) in by_id]
            missing = [cid for cid in case_ids if str(cid) not in by_id]
            if missing:
                raise ValueError("所选用例已删除或不属于当前项目，请重新选择；本次未创建任务。")
        else:
            candidates = list(all_cases)
        requested_total = len(candidates)
        cases, execution_selection = select_cases_by_tags(
            candidates,
            include_tags=include_tags,
            exclude_tags=exclude_tags,
            start_index=start_index,
            source_revision=revision,
        )
        if not cases:
            if include_tags or exclude_tags:
                raise ValueError("tag_filter_matched_no_cases")
            raise ValueError("没有可执行的用例草稿。请先在流程里生成用例，或指定 case_ids。")
        from mino_nexus.casework.case_preflight import prepare_cases_for_execution

        cases, preflight = prepare_cases_for_execution(str(app.get("project_id") or ""),
            [str(case["case_id"]) for case in cases])
        execution_selection["selected_case_ids"] = [str(case["case_id"]) for case in cases]
        skipped_cases = preflight["blocked"]
        if not cases:
            raise UiNotCoverable(skipped_cases, compilation_jobs=preflight.get("compilation_jobs"),
                                 report=preflight)
    mark("cases")

    from mino_nexus.resources.device_targets import select
    device_sns, device_targets = select(app, device_sns, pool_tags=clean_pool_tags or None, surface=env_surface, profile=env_profile,
                                        headless=playwright_headless, action_scheme=action_scheme, allow_queue=not debug)
    platforms_by_sn = {dsn: str(device_targets[dsn]["platform"]) for dsn in device_sns}
    mark("devices")
    task_platform = platform
    if device_sns and len(set(platforms_by_sn.values())) == 1:
        task_platform = platforms_by_sn[device_sns[0]]
    elif len(set(platforms_by_sn.values())) > 1:
        task_platform = "mixed"

    repo_public_url, repo_branch = "", ""
    if project_id and not debug:
        from mino_nexus.casework.script_workspace import get_repo, public_url

        _repo = get_repo(project_id)
        repo_public_url, repo_branch = public_url(_repo.get("url") or ""), str(_repo.get("branch") or "")

    if not native and not debug and (targets or any(c.get("script_path") for c in cases)):
        from mino_nexus.loop.script_dispatch import resolve_script_revision
        revision = resolve_script_revision(sn=device_sns[0] if device_sns else "", platform=platforms_by_sn.get(device_sns[0], task_platform) if device_sns else task_platform,
            repo_url=repo_public_url, branch=repo_branch, revision=str(revision or "").strip())
    from mino_nexus.resources.device_targets import bind_targets
    device_targets = bind_targets(app, device_targets, profile=resolved_env, env_doc=env_doc)
    surfaces = {str(target.get("target_surface") or "") for target in device_targets.values()}
    packages = {target["target_package"] for target in device_targets.values()}
    env_surface_id = next(iter(surfaces)) if len(surfaces) == 1 else ""
    package = next(iter(packages)) if len(packages) == 1 else ""
    if quality_baseline_id:
        from mino_nexus.casework.quality_baselines import execution_binding
        quality_binding = execution_binding(project_id, quality_baseline_id, quality_context_id,
            app_id=str(app['id']), platform=task_platform, environment=resolved_env,
            surface=env_surface_id, script_commit=revision)
    if native:
        from mino_nexus.resources.node_registry import get_registry
        from mino_nexus.loop.scout_record_tasks import native_blocker
        if (device_sns != [native["sn"]] or task_platform != ("ios" if "bundle_id" in native else "web") or resolved_env != native["env_profile"]
                or env_surface_id != native["env_surface"] or package.rstrip("/") != native.get("base_url", native.get("bundle_id"))
                or repo_public_url != native["repo_url"] or revision != native["revision"]):
            raise ValueError("native_target_changed")
        node, _ = get_registry().resolve(device_sns[0])
        if native_blocker(node, task_platform, native["sn"], revision, native["lock_sha256"]):
            raise ValueError("native_scout_required")
        execution_selection["native_binding"] = digest(native)
        execution_selection["native_repo"] = repo_public_url
        execution_selection["native_bindings"] = [digest(spec) for spec in native.get("scripts", [native])]
    playbook = {} if native else aas.get_playbook(app)
    run_id = run_store.new_run_id()
    if targets:
        from mino_nexus.loop.script_targets import expand_script_targets

        if not str(requirement_id or "").strip() and len(targets) == 1:
            requirement_id = str(targets[0]["requirement_id"])
        list_platform = platforms_by_sn.get(device_sns[0], task_platform) if device_sns else task_platform
        cases = expand_script_targets(
            project_id, targets, run_id=run_id, sn=device_sns[0] if device_sns else "",
            platform=str(list_platform or platform), repo_url=repo_public_url, branch=repo_branch,
            revision=str(revision or "").strip(),
        )
        workflow_binding = require_run_scope(require_user_id(plugin_user_id or None), workflow_id,
            project_id=project_id, environment=resolved_env, plan_part_id=plan_part_id,
            revision=str(revision or "").strip(), targets=[{"requirement_id": requirement_id or targets[0]["requirement_id"],
                "case_ids": [str(c["case_id"]) for c in cases]}])
        requested_total = len(cases)
        cases, execution_selection = select_cases_by_tags(cases, source_revision=revision)
        if not cases:
            raise ValueError("没有可执行的脚本。")
    if not native and not debug and not targets and any(c.get('script_path') for c in cases):
        from mino_nexus.casework.workflow_gate import require_run_scope
        workflow_binding = require_run_scope(require_user_id(plugin_user_id or None), workflow_id,
            project_id=project_id, environment=resolved_env, plan_part_id=plan_part_id,
            revision=str(revision or "").strip(), targets=[{'case_ids':[str(c['case_id']) for c in cases]}])
    if rerun_request_id or rerun_base_run_id:
        if not workflow_binding or not plan_part_id or debug:
            raise ValueError('testing_rerun_plan_binding_required')
        workflow_binding.update(rerun_request_id=rerun_request_id, rerun_base_run_id=rerun_base_run_id)
    if workflow_binding and any(not c.get('script_path') for c in cases):
        raise ValueError('workflow_non_script_execution_not_supported')
    if quality_binding:
        from mino_nexus.casework.quality_baselines import validate_run_cases
        validate_run_cases(project_id, quality_binding, cases)
    known_inputs = {str(c.get("case_id") or "") for c in cases} | {str(c.get("script_path") or "") for c in cases}
    if set(case_inputs) - known_inputs:
        raise ValueError("case_inputs_target_unknown")
    if debug_origin:
        from mino_nexus.loop.debug_cases import resolve_origin
        debug_origin = resolve_origin(str(app["id"]), debug_origin, revision, resolved_env)
        if any(c.get("script_path") != debug_origin["script_path"] for c in cases):
            raise ValueError("debug_origin_case_mismatch")
    if source_context:
        parent = run_store.get(source_context["parent_task_id"])
        if not parent or parent.get("owner_user_id") != require_user_id() or parent.get("project_id") != project_id or parent.get("app_id") != str(app["id"]) or parent.get("env_profile") != resolved_env or parent.get("env_surface") != env_surface_id:
            raise ValueError("source_context_scope_mismatch")
        if source_context.get("purpose") == "resume":
            from mino_nexus.loop.debug_cases import _leases_released
            from mino_nexus.resources.scout_record_store import for_task, release_evidence_confirmed
            if run_store.task_is_live(parent) or any(not release_evidence_confirmed(row) for row in for_task(parent["run_id"])):
                raise ValueError("source_context_parent_not_stopped")
            aliases = [str(c.get("session_id") or c.get("report_run_id") or "") for c in parent.get("cases") or []]
            if not all(_leases_released(parent["run_id"], sid, require_user_id()) for sid in aliases or [""]):
                raise ValueError("source_context_resources_not_released")
    for c in cases:
        c["inputs"] = case_inputs.get(str(c.get("script_path") or ""), case_inputs.get(str(c.get("case_id") or ""), {}))
    cases = expand_matrix(cases, case_matrix)
    cases = apply_case_wall_budget(cases, case_wall_budget_sec)
    seeded = [
        run_store.seed_case(
            run_id,
            c,
            i,
            sn=_sn_for_case_index(i, device_sns, coverage=cov) if cov != "per_device" else "",
            coverage=cov,
        )
        for i, c in enumerate(cases)
    ]
    if cov == "per_device" and len(device_sns) > 1:
        seeded = [
            run_store.seed_case(run_id, c, i, sn=dsn, coverage=cov)
            for dsn in device_sns
            for i, c in enumerate(cases)
        ]
    from mino_nexus.loop.script_targets import DEFAULT_WEB_CAPABILITIES
    for seeded_case in seeded:
        seeded_case["platform"] = platforms_by_sn[seeded_case["sn"]]
        if seeded_case["platform"] == "web" and not seeded_case.get("web_capabilities"):
            # Debug and scripted Web runs have no ProjectCase grant; the baseline is
            # what a scripted browser run needs to open pages, read state and copy.
            seeded_case["web_capabilities"] = list(DEFAULT_WEB_CAPABILITIES)

    provider, gate = ({}, {}) if native else resolve_regression_provider(str(provider_id or "").strip() or None)
    from mino_nexus.loop.step_pointer import compute_case_wall_budget_sec
    parallelism = max_parallelism or (4 if case_matrix else 0)
    # Admission can grant one lane; default SLA is safe for that fallback.
    # Explicit run SLA remains independent of per-case/phase budgets.
    from mino_nexus.contract.batch_policy import batch_budget_seconds
    batch_budget = run_wall_budget_sec or batch_budget_seconds(
        seeded, platforms_by_sn, 1, compute_case_wall_budget_sec)
    mark("assembled")
    doc: dict[str, Any] = {
        "run_id": run_id,
        "client_request_id": client_request_id,
        "request_digest": request_digest,
        "case_inputs": case_inputs,
        "case_matrix": case_matrix,
        "source_context": source_context,
        "quality_binding": quality_binding or {},
        "debug_origin": debug_origin or {},
        "workflow_binding": workflow_binding,
        "derived_from": derived_from,
        "expected_build": expected_build,
        "revision": str(revision or "").strip(),
        "repo_url": repo_public_url,
        "repo_branch": repo_branch,
        "environment_baseline_digest": digest({"profile": resolved_env, "surface": env_surface_id,
            "targets": {dsn: {key: target.get(key) for key in ("target_platform", "target_surface", "target_package")}
                        for dsn, target in device_targets.items()},
            "package": package, "environment": (env_doc.get("profiles") or {}).get(resolved_env),
            "channels": env_doc.get("channels") or []}),
        **({"execution_kind": "debug", "workspace": debug["workspace"], "debug_app_key": debug["app_key"], "debug_node_id": debug["node_id"], "debug_start_request": debug.get("request", {})} if debug else {}),
        "execution_policy": {"version": 1, "batch_deadline_at": 0 if debug else time.time() + batch_budget,
            "batch_budget_seconds": batch_budget, "cleanup_seconds": 10,
            "case_wall_budget_sec": case_wall_budget_sec, "run_wall_budget_sec": run_wall_budget_sec,
            "max_parallelism": parallelism, "phase_budgets": phase_budgets, "queue_timeout_sec": queue_timeout_sec},
        "task_id": run_id,
        **({"execution_kind": "native"} if native else {}),
        "engine": ("appium" if task_platform == "ios" else "playwright") if native else "agent",
        "execution_mode": execution_mode,
        "run_type": run_type or "manual",
        "app_id": str(app.get("id") or ""),
        "app_name": str(app.get("name") or ""),
        "project_id": project_id,
        "sn": device_sns[0] if device_sns else "",
        "sns": device_sns,
        "requested_sn": requested_sn,
        "requested_sns": requested_sns,
        "requested_device_targets": requested_sns,
        **({"requested_pool_tags": clean_pool_tags} if clean_pool_tags else {}),
        "coverage": cov,
        "platform": task_platform,
        "platforms_by_sn": platforms_by_sn,
        "device_targets": device_targets,
        "env_profile": resolved_env,
        "env_surface": env_surface_id,
        "action_scheme": normalize_action_scheme(action_scheme),
        "owner_user_id": require_user_id(plugin_user_id or None),
        "plugin_user_id": require_user_id(plugin_user_id or None),
        "package": package,
        "playbook": playbook if isinstance(playbook, dict) else {},
        "requirement_id": str(requirement_id or "").strip(),
        "release_id": str(release_id or "").strip(),
        "slot_id": str(slot_id or "").strip(),
        "provider_id": (provider or {}).get("id") or gate.get("provider_id") or "",
        "provider_name": (provider or {}).get("name") or "",
        "model_name": (provider or {}).get("model") or "",
        "playwright_headless": bool(playwright_headless),
        "status": "running",
        "durable_reconciliation": True,
        **({"resource_queue": {}} if not debug else {}),
        "started_at": _now(),
        "finished_at": None,
        "cases": seeded,
        "requested_total": requested_total,
        "skipped_cases": skipped_cases,
        "execution_selection": execution_selection,
        "error": "",
        "total": len(seeded),
        "completed": 0,
        "passed": 0,
        "failed": 0,
        "boot_ms": phases[-1][1] if phases else 0,
        "boot_phases": [{"name": name, "ms": ms} for name, ms in phases],
    }
    if native:
        if derived_from and doc["environment_baseline_digest"] != (run_store.get(derived_from) or {}).get("environment_baseline_digest"):
            raise ValueError("native_baseline_changed")
        for unit in seeded:
            unit["run_purpose"] = "engineering"
    else:
        from mino_nexus.casework.execution_contracts import freeze_contracts
        freeze_contracts(doc, case_sources=workflow_binding.pop("case_sources", {}))
        from mino_nexus.assistant.task_sheet_results import prepare_formal
        prepare_formal(doc['owner_user_id'], doc)
    persisted = run_store.put(doc)
    if persisted.get("run_id") != run_id:
        return run_store.to_task_json(persisted)
    doc = persisted
    mark("persisted")
    doc["boot_ms"] = phases[-1][1] if phases else 0
    doc["boot_phases"] = [{"name": name, "ms": ms} for name, ms in phases]
    SLog.i(
        TAG,
        "boot run=%s %s"
        % (run_id, " ".join(f"{name}={ms}" for name, ms in phases)),
    )
    emit_testing_task({"event": "task_created", "run_id": run_id, "task_id": run_id, "app_id": doc["app_id"]})

    fail_reason = ""
    if not device_sns:
        fail_reason = "没有在线设备。请在 Workbench 安装并连接 Scout，再选一台设备下发。"


    if fail_reason:
        for case in doc["cases"]:
            case["status"] = "blocked"
            case["execution_started"] = "no"
            case["reason_code"] = "device_unavailable"
            case["failure_stage"] = "admission"
            case["summary"] = fail_reason
            case["error"] = fail_reason
        doc["error"] = fail_reason
        run_store.put(doc)
        finished = run_store.finish(run_id, status="failed", error=fail_reason)
        persist_run_finish(finished)
        return run_store.to_task_json(finished)

    from mino_nexus.loop.run_reconciler import wake
    # The initial RunReconciliation row committed with the task above.
    wake()
    if not async_exec and not any(entry["state"] == "waiting" for entry in (doc.get("resource_queue") or {}).values()):
        end = time.monotonic() + _SYNC_WAIT_BUDGET_SEC
        while run_store.task_is_live(run_store.get(run_id)) and time.monotonic() < end:
            run_store.wait_resource_change(timeout=min(.5, max(0, end - time.monotonic())))
        latest = run_store.get(run_id) or doc
        return run_store.to_task_json(latest)
    return run_store.to_task_json(doc)



class UiNotCoverable(Exception):
    def __init__(self, blocked: list[dict[str, Any]], *, compilation_jobs: list[dict[str, Any]] | None = None,
                 report: dict[str, Any] | None = None):
        from mino_nexus.casework.case_preflight import rejection_message

        self.blocked = list(blocked or [])
        self.compilation_jobs = list(compilation_jobs or [])
        self.report = report or {"blocked": self.blocked, "compilation_jobs": self.compilation_jobs}
        super().__init__(rejection_message(self.report))


class DeviceBusy(Exception):
    def __init__(self, sn: str, busy_task_id: str):
        super().__init__(f"device busy: {sn}")
        self.sn = sn
        self.busy_task_id = busy_task_id


class WebSlotFull(Exception):
    def __init__(self, sn: str, active: int, limit: int):
        super().__init__(f"web slot full: {sn}")
        self.sn = sn
        self.active = active
        self.limit = limit


def resolve_admitted_case(case, ctx, *, expected_build, started_at, max_steps):
    """Seal after the per-device binding transaction, before the ordinary loop.

    run_cases only schedules targets; a committed binding does not exist there.
    The shared factory is invoked at the actual per-case admission boundary.
    """
    from mino_nexus.loop.resolved_case import resolve_case
    return resolve_case(case, ctx, expected_build=expected_build,
                        started_at=started_at, max_steps=max_steps)
