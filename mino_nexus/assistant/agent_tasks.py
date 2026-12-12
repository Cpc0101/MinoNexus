"""Observe execution, not model thoughts or Scout test verdicts."""
from mino_nexus.contract.agent_question_policy import internal_question, business_fields
from mino_nexus.contract.agent_task_policy import lifecycle, record_lifecycle
from copy import deepcopy
import json
from datetime import datetime, timezone
from sqlalchemy import text as sql, case as sql_case
from mino_nexus.contract.agent_workflow import text, facts
from mino_nexus.core.database import session_scope
from mino_nexus.models.agent_task import AgentTask, AgentTaskEvent
from mino_nexus.models.agent_workflow import AgentWorkflow

ACTIVE = {"running", "waiting_tool"}
TERMINAL = {"completed", "failed", "cancelled"}
STATUSES = ACTIVE | TERMINAL | {"waiting_user", "paused"}
# An external agent runs its own model and tools locally; Nexus only sees explicit
# events. A long reasoning/tool step is not death, so liveness uses a wide grace
# that depends on what the agent last reported.
GRACE_SECONDS = {"running": 600, "waiting_tool": 90}
# Start timestamps are bounded independently of the runtime heartbeat; a
# crashed client can leave an unmatched receipt indefinitely.
IN_FLIGHT_CEILING_SECONDS = 6 * 3600


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _call_open(call, current):
    """An open call counts only inside the ceiling; unparseable timestamps do not."""
    started = call.get("started_at")
    if not started:
        return False
    try:
        began = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
    except ValueError:
        return False
    if began.tzinfo is None:
        began = began.replace(tzinfo=timezone.utc)
    return 0 <= (current - began).total_seconds() <= IN_FLIGHT_CEILING_SECONDS


def view(row, db=None, *, include_presentation=True):
    state = deepcopy(row.state)
    from mino_nexus.assistant.assistant_reports import configuration, agent_board_url
    config = configuration(row.owner_user_id, db=db)
    board_url = agent_board_url(row.task_id, base_url=config['effective_url'])
    current = datetime.now(timezone.utc)
    seen = datetime.fromisoformat(state["last_heartbeat_at"].replace("Z", "+00:00"))
    age = max(0, (current - seen).total_seconds())
    grace = GRACE_SECONDS.get(state["status"])
    # bound(..., heartbeat=True) pulses while Nexus processes an MCP call.
    # An unmatched start receipt without that pulse is not a live worker.
    stale = state["status"] in ACTIVE and grace is not None and age > grace
    in_flight, unconfirmed = [], []
    for call in state.get("active_calls", {}).values():
        if not call.get("tool"):
            continue
        confirmed = state["status"] in ACTIVE and not stale and _call_open(call, current)
        (in_flight if confirmed else unconfirmed).append(str(call["tool"]))
    status = "unknown" if stale else state["status"]
    liveness = "stale" if stale else "ended" if state["status"] in TERMINAL else "active"
    from mino_nexus.assistant.agent_task_projection import project
    presentation = project(db, row) if db is not None and include_presentation else {}
    for question in state["questions"]:
        internal = internal_question(question.get("missing"))
        question["actionable"] = not internal and status not in TERMINAL
        question["history_reason"] = "internal_precondition" if internal else "task_ended" if status in TERMINAL else ""
    actionable = [q for q in state["questions"] if q["actionable"]]
    if status == "waiting_user" and not any(q["status"] == "open" for q in actionable):
        status = "waiting_agent"
    task_lifecycle = lifecycle(state)
    runtime_status = (task_lifecycle if task_lifecycle in {"ended", "paused", "not_started"}
                      else "waiting_agent" if stale and state["source"] == "external_agent" else status)
    from mino_nexus.contract.agent_startup import startup_protocol
    # Startup announcement is no longer a hard gate blocking the first business tool call.
    # startup_delivered remains accepted and recorded for backward compatibility.
    requires_startup = False
    return {**state, "presentation": presentation, "task_id": row.task_id, "project_id": row.project_id, "revision": row.revision,
            "board_url": board_url, "board_url_source": config['source'],
            "startup_message": f"已开始：{state['title']}\n实时任务看板：{board_url or '入口未配置'}\n测试范围：{presentation.get('scope') or state['title']}\n环境：{presentation.get('environment') or '尚未上报'}\n当前阶段：{presentation.get('phase_label') or '尚未上报'}\n当前动作：{presentation.get('action') or '尚未上报'}\n下一步：{presentation.get('next_action') or '尚未上报'}\n任务 ID：{row.task_id}",
            "requires_visible_startup": requires_startup,
            "startup_protocol": startup_protocol(row.task_id, board_url, requires_startup,
                                                  active=not stale and state["status"] in ACTIVE and state['source'] == 'external_agent',
                                                  phase=state.get('phase', ''),
                                                  workflow_ids=[v['workflow_id'] for v in presentation.get('workflows', [])],
                                                  progress=state.get('startup_progress'), next_action=state.get('next_action', '')),
            "updated_at": row.updated_at, "reported_status": state["status"],
            "status": status, "liveness": liveness, "heartbeat_state": liveness,
            "lifecycle_status": task_lifecycle, "runtime_status": runtime_status,
            "task_outcome": state["status"] if task_lifecycle == "ended" else "",
            "heartbeat_grace_sec": grace or 0,
            "in_flight_tools": in_flight,
            "unconfirmed_tools": unconfirmed,
            "resume_required": status in {"waiting_agent", "unknown"} and state["source"] == "external_agent",
            "answer_inbox": {"pending": [{k: q.get(k) for k in ('question_id', 'question_revision', 'answer', 'category', 'workflow_id', 'affected_units', 'needed_answer')} for q in actionable if q['status'] == 'answered'][:20],
                             "reader_tool": "agent_task_inbox", "auto_wakeup": False},
            "supervision": _supervision(state, presentation, current),
            "heartbeat_age_sec": round(age), "observation_scope": "nexus_execution_and_explicit_client_events"}


def _design_not_required(db, owner, state, phase):
    """A linked, sealed workflow with every script implemented turns analysis into a rerun.

    Phase reporting is only a declaration; the workflow's own next_actions decide
    whether design work is really pending for any unit.
    """
    if phase not in {"analysis", "case_design", "authoring"}:
        return ""
    if phase == "authoring" and state.get("intent") == "full":
        recovery = state.get("authoring_recovery") or {}
        for link in state.get("links", []):
            if link.get("kind") != "workflow" or link.get("relation", "scope") != "scope":
                continue
            row = db.get(AgentWorkflow, (owner, link["id"]))
            if row and recovery.get(link["id"]) == row.state.get("source_read_id"):
                return ""
    from mino_nexus.contract.agent_workflow import coverage, pending_impact_units
    checked, reference = False, ""
    for link in state.get("links", []):
        if link.get("kind") != "workflow" or link.get("relation", "scope") != "scope":
            continue
        row = db.get(AgentWorkflow, (owner, link["id"]))
        flow = row.state if row else {}
        if not flow.get("source_read_id") or not flow.get("expected_units"):
            continue
        checked = True
        reference = reference or link["id"]
        if (pending_impact_units(flow) or any(item["stage"] in ({"authoring"} if phase == "authoring" else {"analysis"}) for item in coverage(flow)["next_actions"])
                or any(not item.get("outcome") and item["stage"] in ({"authoring"} if phase == "authoring" else {"analysis"})
                       for item in flow.get("attempts", []))):
            return ""
    if not checked:
        return ""
    return ("design_not_required: 用例范围已锁定且脚本齐备，直接 case_run 复用工作流 " + reference +
            "；脚本失败只修脚本（authoring），需求变化先 agent_workflow_execution(action=impact) 再只修订受影响用例。")


def _row(db, owner, task_id):
    row = db.get(AgentTask, (owner, task_id))
    if row is None:
        raise ValueError("Agent task not found")
    return row


def _append(db, row, event_id, payload, timestamp):
    previous = db.query(AgentTaskEvent).filter_by(owner_user_id=row.owner_user_id,
                task_id=row.task_id, event_id=event_id).first()
    if previous:
        if previous.payload != payload:
            raise ValueError("Agent event ID already used for different content")
        return False
    db.add(AgentTaskEvent(owner_user_id=row.owner_user_id, task_id=row.task_id, seq=row.next_seq,
                         event_id=event_id, payload=deepcopy(payload), created_at=timestamp))
    row.next_seq += 1
    row.revision += 1
    row.updated_at = timestamp
    return True


def _activity_payload_matches(previous, payload):
    # Older phase events included a server-generated dependency graph in the receipt.
    return (previous is not None and
            {k: v for k, v in previous.payload.items() if k != 'activity_dependencies'} == payload)


def _attach_readiness(owner, payload, include_readiness: bool):
    if not include_readiness:
        return payload
    from mino_nexus.assistant.agent_guide import _readiness_snapshot
    from mino_nexus.platform.identity import execution_user
    with execution_user(owner):
        return {**payload, 'readiness': _readiness_snapshot()}


def create(owner, task_id, title, project_id="", source="external_agent", scope="", environment="", activity_plan=None, activity_dependencies=None, intent=None, resume_task_id=None, include_readiness=False):
    owner, task_id, title = text(owner, "owner", 128), text(task_id, "task_id", 128), text(title, "title", 500)
    if "/" in task_id or "\\" in task_id:
        raise ValueError("Agent task ID cannot contain path separators")
    project_id = text(project_id, "project_id", 128, required=False)
    if source not in {"external_agent", "nexus_agent", "tool_call"}:
        raise ValueError("Invalid agent source")
    if resume_task_id is not None:
        resume_task_id = text(resume_task_id, 'resume_task_id', 128)
        if resume_task_id != task_id:
            raise ValueError('agent_task_resume_identity_mismatch: use the original task_id')
        with session_scope() as db:
            row = _row(db, owner, task_id)
            if row.state['status'] in TERMINAL or row.state['source'] != source:
                raise ValueError('agent_task_resume_state_invalid')
            values = {'title': title, 'scope': scope, 'environment': environment, 'intent': intent}
            if (project_id and project_id != row.project_id
                    or any(value not in (None, '') and value != row.state.get(key) for key, value in values.items())
                    or activity_plan is not None and activity_plan != row.state.get('activity_plan')
                    or activity_dependencies is not None and activity_dependencies != row.state.get('activity_dependencies')):
                raise ValueError('agent_task_resume_scope_mismatch: preserve scope/plan; use audited reconfigure for changes')
            receipt = {**view(row, db), 'registration': {'mode': 'resumed_existing',
                'created_at': row.state['started_at'], 'task_record_exists': True,
                'project_bound': bool(row.project_id), 'new_task_created': False,
                'execution_or_verdict_proven': False}}
        return _attach_readiness(owner, receipt, bool(include_readiness))
    if project_id:
        from mino_nexus.resources.project_store import require_project
        from mino_nexus.platform.identity import execution_user
        with execution_user(owner):
            require_project(project_id)
    scope, environment = text(scope, "scope", required=False), text(environment, "environment", required=False)
    if intent not in (None, "", "full", "execute_only"):
        raise ValueError("Invalid agent task intent")
    intent = str(intent or "")
    from mino_nexus.contract.agent_task_policy import normalize_activity_plan, normalize_activity_dependencies
    plan = normalize_activity_plan(activity_plan) if activity_plan is not None else None
    if intent == "execute_only" and plan and set(plan) & {"analysis", "case_design", "authoring"}:
        raise ValueError("execute_only_scope: 需求与用例已锁定，activity_plan 不能包含 analysis/case_design/authoring；需求变化先走 agent_workflow_execution(action=impact)")
    graph = normalize_activity_dependencies(activity_dependencies, plan) if activity_dependencies is not None else None
    timestamp = now()
    with session_scope() as db:
        db.execute(sql("BEGIN IMMEDIATE"))
        row = db.get(AgentTask, (owner, task_id))
        created = row is None
        if row:
            if row.state["title"] != title or row.project_id != project_id or row.state["source"] != source:
                raise ValueError("Agent task identity differs")
            if any(value and value != row.state.get(field) for field, value in
                   (("scope", scope), ("environment", environment))):
                raise ValueError("agent_task_registration_scope_mismatch")
            if row.state["status"] in TERMINAL:
                if ((intent and intent != row.state.get("intent")) or
                        (plan is not None and plan != row.state.get("activity_plan")) or
                        (graph is not None and graph != row.state.get("activity_dependencies"))):
                    raise ValueError("agent_task_registration_ended")
            else:
                if plan is not None and row.state.get("activity_plan") != plan:
                    stored = row.state.get("activity_plan") or []
                    # An execute_only re-registration may narrow a legacy plan by
                    # dropping the design stages it no longer performs. Any other
                    # difference still conflicts: the plan is otherwise immutable.
                    if not (intent == "execute_only" and stored
                            and plan == [step for step in stored if step not in {"analysis", "case_design", "authoring"}]):
                        raise ValueError("Agent task activity plan differs")
                    row.state = {**row.state, "activity_plan": plan}
                    row.revision += 1
                    row.updated_at = timestamp
                if graph is not None and row.state.get("activity_dependencies") != graph:
                    raise ValueError("Agent task activity dependencies differ")
                # Intent only tightens. A task registered as execute_only never
                # re-enters design, so a later start call cannot widen it.
                if intent == "execute_only" and row.state.get("intent") != "execute_only":
                    row.state = {**row.state, "intent": "execute_only"}
                    row.revision += 1
                    row.updated_at = timestamp
                if intent == "execute_only" and row.state.get("phase") in {"analysis", "case_design", "authoring"}:
                    # The design position of a legacy task is no longer true once
                    # the task is execute_only; its action text described the
                    # dropped work, so clear it rather than replay it as history.
                    steps = row.state.get("activity_plan") or [""]
                    row.state = {**row.state, "phase": steps[0],
                                 "current_action": "", "next_action": ""}
                    row.revision += 1
                    row.updated_at = timestamp
        else:
            row = AgentTask(owner_user_id=owner, task_id=task_id, project_id=project_id,
                            state={"title": title, "scope": scope, "environment": environment, "intent": intent or "full", "phase": "", "activity_plan": plan, "activity_dependencies": graph, "next_action": "", "startup_delivered": False, "source": source, "status": "running", "current_action": "",
                                   "lifecycle_status": "running", "task_outcome": "",
                                   "started_at": timestamp, "finished_at": "", "last_heartbeat_at": timestamp,
                                   "active_calls": {}, "questions": [], "links": [], "request_id": "",
                                   "project_binding": {"kind": "explicit" if project_id else "inferred", "id": project_id}},
                            updated_at=timestamp, revision=0, next_seq=1)
            db.add(row)
            _append(db, row, "start", {"kind": "task_started", "summary": title}, timestamp)
        receipt = {**view(row, db), 'registration': {
            'mode': 'created' if created else 'existing',
            'created_at': row.state['started_at'], 'task_record_exists': True,
            'project_bound': bool(row.project_id), 'new_task_created': created,
            'execution_or_verdict_proven': False}}
    # Inventory uses separate readers and the node registry; never hold the registration writer.
    return _attach_readiness(owner, receipt, bool(include_readiness))


def get(owner, task_id):
    with session_scope() as db:
        return view(_row(db, owner, task_id), db)


def listing(owner, project_id="", limit=50, offset=0, view_kind="tasks", detail='full'):
    if detail not in {'full', 'summary'}:
        raise ValueError('Invalid agent task detail')
    with session_scope() as db:
        query = db.query(AgentTask).filter(AgentTask.owner_user_id == owner)
        if project_id:
            query = query.filter(AgentTask.project_id == project_id)
        if view_kind not in {"tasks", "calls", "all"}:
            raise ValueError("Invalid agent task view")
        if view_kind != "all":
            query = query.filter(AgentTask.state["source"].as_string() == "tool_call" if view_kind == "calls" else AgentTask.state["source"].as_string() != "tool_call")
        total = query.count()
        rows = query.order_by(sql_case((AgentTask.state["status"].as_string().in_(TERMINAL), 1), else_=0), AgentTask.updated_at.desc(), AgentTask.task_id).offset(offset).limit(limit).all()
        items = []
        for row in rows:
            if detail == 'summary':
                item = view(row, db, include_presentation=False)
                item = {k: item[k] for k in ('task_id', 'project_id', 'title', 'status', 'reported_status',
                    'lifecycle_status', 'runtime_status', 'task_outcome',
                    'phase', 'intent', 'updated_at', 'liveness', 'requires_visible_startup')}
                item['title'] = item['title'][:300]
                item.update(detail_required=True, detail_tool='agent_task_get')
                if items and len(json.dumps(items + [item], ensure_ascii=False).encode()) > 40000:
                    break
                items.append(item)
                continue
            item = view(row, db)
            item["pending_questions"] = sum(q["status"] == "open" and q["actionable"] for q in item.pop("questions")) + (0 if item["status"] in TERMINAL else sum(not q.get("answer") for flow in item["presentation"].get("workflows", []) for q in flow["help_requests"]))
            item.pop("active_calls")
            items.append(item)
        return {"items": items, "total": total, 'detail': detail, 'offset': offset,
                'next_offset': offset + len(items), 'has_more': offset + len(items) < total}


def events(owner, task_id, before_seq=0, limit=100, after_seq=None):
    if before_seq and after_seq is not None:
        raise ValueError("Use before_seq or after_seq, not both")
    with session_scope() as db:
        row = _row(db, owner, task_id)
        query = db.query(AgentTaskEvent).filter_by(owner_user_id=owner, task_id=task_id)
        if before_seq:
            query = query.filter(AgentTaskEvent.seq < before_seq)
        if after_seq is not None:
            query = query.filter(AgentTaskEvent.seq > after_seq)
        rows = query.order_by(AgentTaskEvent.seq.asc() if after_seq is not None else AgentTaskEvent.seq.desc()).limit(limit + 1).all()
        return {"items": [{"seq": e.seq, "event_id": e.event_id, "created_at": e.created_at,
                           **deepcopy(e.payload)} for e in rows[:limit]],
                "has_more": len(rows) > limit, "high_watermark": row.next_seq - 1}


def touch_heartbeat(owner, task_id, *, db):
    row = _row(db, owner, task_id)
    state = row.state
    if state["status"] in TERMINAL:
        return False
    timestamp = now()
    if timestamp > state["last_heartbeat_at"]:
        row.state = {**state, "last_heartbeat_at": timestamp}
        row.updated_at = max(str(row.updated_at or ""), timestamp)
    return True


def mutate(owner, task_id, operation, args):
    timestamp = now()
    with session_scope() as db:
        db.execute(sql("BEGIN IMMEDIATE"))
        row = _row(db, owner, task_id)
        state = deepcopy(row.state)
        if operation == "heartbeat":
            if state["status"] not in TERMINAL:
                state["last_heartbeat_at"] = timestamp
                row.state, row.updated_at = state, timestamp
            return view(row, db)
        event_id = text(args.get("event_id"), "event_id", 128)
        if operation in {"event", "resume"}:
            resume = operation == "resume"
            if resume and (args.get("expected_revision") is None or args.get("status", "running") != "running"
                           or set(args) - {"event_id", "expected_revision", "status", "summary"}):
                raise ValueError("agent_task_resume_control_invalid")
            expected_revision = args.get("expected_revision")
            if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
                raise ValueError("expected_revision must be a nonnegative integer")
            status = args.get("status", "running")
            if status not in STATUSES:
                raise ValueError("Invalid agent task status")
            if state["active_calls"] and status in TERMINAL:
                raise ValueError("Reconcile active tool calls before ending agent task")
            effective_status = ("paused" if lifecycle(state) == "paused" and status not in TERMINAL
                                and not resume else status)
            from mino_nexus.contract.agent_task_policy import PHASES, normalize_activity_plan, activity_event
            extra = {}
            plan = state.get("activity_plan")
            if "activity_plan" in args:
                proposed = normalize_activity_plan(args["activity_plan"])
                if state.get("intent") == "execute_only" and set(proposed) & {"analysis", "case_design", "authoring"}:
                    raise ValueError("execute_only_scope: 已锁定用例的执行任务不能改回设计阶段；需求变化先走 agent_workflow_execution(action=impact)")
                if plan is not None and proposed != plan:
                    raise ValueError("Agent task activity plan is immutable")
                plan = extra["activity_plan"] = proposed
            if "phase" in args:
                if args["phase"] not in PHASES or (plan and args["phase"] not in plan):
                    raise ValueError("Invalid task phase")
                if state.get("intent") == "execute_only" and args["phase"] in {"analysis", "case_design", "authoring"}:
                    raise ValueError("execute_only_scope: 任务以 execute_only 登记，需求与用例已锁定；直接执行 preparation/verification/report。需求变化先做 impact 修订")
                extra["phase"] = args["phase"]
            graph = state.get("activity_dependencies")
            if "activity_status" in args:
                if graph is None and plan:
                    graph = {step: ([plan[i - 1]] if i else []) for i, step in enumerate(plan)}
                if graph is None:
                    raise ValueError("Task has no activity dependency graph")
                extra["activity_status"] = args["activity_status"]
            event_progress = state.get("activity_progress", {})
            for field in ("next_action", "scope", "environment"):
                if field in args:
                    extra[field] = text(args[field], field)
            if "startup_delivered" in args:
                if args["startup_delivered"] is not True:
                    raise ValueError("startup_delivered must be true")
                url = view(row, db)["board_url"]
                if not url or url not in str(args.get("summary") or ""):
                    raise ValueError("Post the startup message with the board URL, then acknowledge that exact URL")
                extra["startup_delivered"] = True
            payload = {**extra, "kind": "agent_activity", "summary": text(args.get("summary"), "summary"),
                       "status": status, "evidence": facts(args.get("evidence", []))}
            if resume:
                payload.update(control="resume", expected_revision=expected_revision)
            if state["status"] in TERMINAL:
                previous = db.query(AgentTaskEvent).filter_by(owner_user_id=owner, task_id=task_id, event_id=event_id).first()
                if _activity_payload_matches(previous, payload):
                    return view(row, db)
                raise ValueError("Ended agent task is immutable; start a new task")
            previous = db.query(AgentTaskEvent).filter_by(owner_user_id=owner, task_id=task_id, event_id=event_id).first()
            if _activity_payload_matches(previous, payload):
                return view(row, db)
            if expected_revision is not None and expected_revision != row.revision:
                raise ValueError("agent_task_revision_conflict")
            if resume and lifecycle(state) != "paused":
                raise ValueError("agent_task_not_paused")
            if "phase" in extra:
                blocked = _design_not_required(db, owner, state, extra["phase"])
                if blocked:
                    raise ValueError(blocked)
            if "activity_status" in extra:
                event_progress = activity_event(graph, event_progress, extra.get("phase"), extra["activity_status"])
            elif "phase" in extra and effective_status in ACTIVE | {"waiting_user"}:
                if graph is None and plan:
                    graph = {step: ([plan[i - 1]] if i else []) for i, step in enumerate(plan)}
                phase = extra["phase"]
                if (graph is not None and event_progress.get(phase, "pending") == "pending"
                        and all(event_progress.get(dep) == "completed" for dep in graph[phase])):
                    event_progress = activity_event(graph, event_progress, phase, "running")
            if (status == 'completed' and state['source'] == 'external_agent' and plan and len(plan) > 1
                    and set(plan) & {'preparation', 'authoring', 'verification', 'exploration'}):
                if not state.get('phase') or not state.get('next_action'):
                    raise ValueError('agent_startup_incomplete: actual phase and next_action required before completion')
            if (status == 'completed' and state['source'] == 'external_agent' and plan and len(plan) > 1
                    and set(plan) & {'preparation', 'authoring', 'verification', 'exploration'}):
                current = view(row, db)['startup_protocol']
                if not current['startup_ready']:
                    raise ValueError('agent_startup_incomplete: startup declaration, actual phase, owned workflow '
                                     'and accepted progression must precede task completion; stage=' + current['stage'])
            if status == "completed" and state["source"] == "external_agent" and plan:
                if set(plan) & {"analysis", "case_design"} and not set(plan) & {"verification", "exploration"}:
                    if not any(link["kind"] == "design_baseline" and link.get("relation", "scope") == "scope"
                               for link in state["links"]):
                        raise ValueError("Published design baseline required before completing design task")
            if status in TERMINAL and state["source"] == "external_agent":
                for reference in state["links"]:
                    if reference["kind"] != "workflow" or reference.get("relation", "scope") != "scope":
                        continue
                    workflow = db.get(AgentWorkflow, (owner, reference["id"]))
                    if workflow is None or not workflow.state.get('reports'):
                        raise ValueError(("Final workflow report required before completing Agent task: " if status == "completed" else "Workflow phase report required before ending Agent task: ") + reference["id"])
                    if status == 'completed' and not any(r.get('final') for r in workflow.state['reports']):
                        raise ValueError("Final workflow report required before completing Agent task: " + reference["id"])
                    if status == "completed":
                        from mino_nexus.contract.agent_workflow import coverage
                        from mino_nexus.assistant.workflow_sheet_writeback import sync_native_uncertainty
                        workflow_state = deepcopy(workflow.state)
                        sync_native_uncertainty(db, owner, workflow_state)
                        if coverage(workflow_state)["delivery_blocked"] or workflow_state.get("unresolved_writes") or workflow_state["delivery_status"] == "delivered_with_gaps":
                            raise ValueError("Unfinished workflow cannot complete Agent task: " + reference["id"])
            if status == "completed" and graph is not None and any(event_progress.get(p) != "completed" for p in graph):
                raise ValueError("Activity plan is not completed")
            if _append(db, row, event_id, payload, timestamp):
                state.update(extra)
                if graph is not None:
                    state["activity_dependencies"] = graph
                    state["activity_progress"] = event_progress
                record_lifecycle(state, effective_status)
                state["status"] = "paused" if state["lifecycle_status"] == "paused" else status
                if not extra.get("startup_delivered") or {"phase", "next_action", "activity_status"} & extra.keys():
                    state["current_action"] = payload["summary"]
                if effective_status in {"paused", "running"}:
                    for call in state["active_calls"].values():
                        call["return_status"] = effective_status
                state["last_heartbeat_at"] = timestamp
                if payload['evidence']:
                    from mino_nexus.core.stable_digest import digest
                    fingerprint = digest(sorted(payload['evidence']))
                    seen = state.setdefault('progress_evidence_fingerprints', [])
                    if fingerprint not in seen:
                        state['last_progress_at'] = timestamp
                        seen.append(fingerprint)
                if status in TERMINAL:
                    state["finished_at"] = timestamp
        elif operation == "question":
            if state["status"] in TERMINAL:
                raise ValueError("Ended agent task cannot ask a question")
            if internal_question(args.get("missing")):
                raise ValueError("agent_internal_parameter_requires_repair_not_user_question")
            business = business_fields(args, state, db, owner)
            question_id = text(args.get("question_id"), "question_id", 128)
            payload = {"kind": "question", "question_id": question_id,
                       "summary": text(args.get("question"), "question"),
                       "missing": text(args.get("missing", ""), "missing", required=False),
                       "evidence": facts(args.get("evidence", [])), **business}
            duplicate = next((q for q in state["questions"] if q.get("fingerprint") == business["fingerprint"]), None)
            if duplicate and duplicate["question_id"] != question_id:
                return {**view(row, db), "deduplicated_question_id": duplicate["question_id"]}
            existing = next((q for q in state["questions"] if q["question_id"] == question_id), None)
            if existing and any(existing.get(k) != v for k, v in payload.items()):
                raise ValueError("Question is immutable")
            if not existing and len(state["questions"]) >= 1000:
                raise ValueError("Agent question limit reached")
            if not existing and _append(db, row, event_id, payload, timestamp):
                state["questions"].append({**payload, "status": "open", "answer": "", "answered_at": "", "acknowledged_at": "", "question_revision": 1, "answer_history": [], "created_at": timestamp})
                _sync_business_gap(db, owner, task_id, payload, 'open')
                if state["status"] != "paused" and business["blocks_task"]:
                    state["status"] = "waiting_user"
        elif operation in {"answer", "acknowledge", "verify_answer"}:
            question = next((q for q in state["questions"] if q["question_id"] == args.get("question_id")), None)
            if not question:
                raise ValueError("Agent question not found")
            answer = text(args.get("answer"), "answer") if operation == "answer" else ""
            previous = db.query(AgentTaskEvent).filter_by(owner_user_id=owner, task_id=task_id, event_id=event_id).first()
            replay = ({'kind': 'answer_verified', 'question_id': question['question_id'],
                       'accepted': args.get('accepted'), 'evidence': facts(args.get('evidence', [])),
                       'summary': text(args.get('summary'), 'summary')} if operation == 'verify_answer' else
                      {'kind': operation, 'question_id': question['question_id'],
                       'summary': answer if answer else 'Answer read by agent'})
            if previous:
                if previous.payload != replay:
                    raise ValueError('Agent event ID already used for different content')
                return view(row, db)
            if state['status'] in TERMINAL:
                raise ValueError('Ended agent task is immutable; start a new task')
            if operation == 'acknowledge' and question['status'] != 'answered':
                raise ValueError('business_answer_state_invalid')
            if operation == "answer" and question["answer"] and question["answer"] != answer:
                raise ValueError("Answer is immutable")
            if args.get('question_revision') is not None and args['question_revision'] != question.get('question_revision', 1):
                raise ValueError('business_question_revision_conflict')
            if operation == 'verify_answer':
                if question['status'] != 'acknowledged':
                    raise ValueError('business_answer_acknowledgement_required')
                evidence = facts(args.get('evidence', []))
                accepted = args.get('accepted')
                if type(accepted) is not bool or not evidence:
                    raise ValueError('business_answer_verification_evidence_required')
                payload = {'kind': 'answer_verified', 'question_id': question['question_id'], 'accepted': accepted,
                           'evidence': evidence, 'summary': text(args.get('summary'), 'summary')}
                if _append(db, row, event_id, payload, timestamp):
                    question.setdefault('answer_history', []).append({'answer': question['answer'], **payload, 'at': timestamp})
                    _sync_business_gap(db, owner, task_id, question, 'resolved' if accepted else 'open')
                    question.update(status='resolved' if accepted else 'open', verified_at=timestamp, verification=payload,
                                    question_revision=question.get('question_revision', 1) + 1)
                    if not accepted:
                        question['answer'] = ''
                    if state['status'] != 'paused':
                        state['status'] = ('waiting_tool' if state['active_calls'] else 'waiting_user'
                            if any(q.get('blocks_task', True) and q['status'] != 'resolved' for q in state['questions']) else 'running')
                row.state = state
                return view(row, db)
            if operation == "acknowledge" and not question["answer"]:
                raise ValueError("Question must be answered before acknowledgement")
            payload = {"kind": operation, "question_id": question["question_id"], "summary": answer if answer else "Answer read by agent"}
            if state["status"] in TERMINAL:
                previous = db.query(AgentTaskEvent).filter_by(owner_user_id=owner, task_id=task_id, event_id=event_id).first()
                if previous and previous.payload == payload:
                    return view(row, db)
                raise ValueError("Ended agent task is immutable; start a new task")
            if _append(db, row, event_id, payload, timestamp):
                if operation == "answer":
                    if question['status'] not in {'open', 'answered'}:
                        raise ValueError('business_answer_state_invalid')
                    question.update(answer=answer, status="answered", answered_at=timestamp,
                                    question_revision=question.get('question_revision', 1) + 1)
                    _sync_business_gap(db, owner, task_id, question, "answered")
                else:
                    question.update(status="acknowledged", acknowledged_at=timestamp,
                                    question_revision=question.get("question_revision", 1) + 1)
                    _sync_business_gap(db, owner, task_id, question, "acknowledged")
                    if state["status"] != "paused":
                        state["status"] = ('waiting_tool' if state['active_calls'] else 'waiting_user'
                            if any(q.get('blocks_task', True) and q['status'] != 'resolved' for q in state['questions']) else 'running')
                    state["last_heartbeat_at"] = timestamp
        else:
            raise ValueError("Invalid agent task operation")
        row.state = state
        return view(row, db)


def reconfigure(owner, task_id, args):
    from mino_nexus.contract.agent_task_policy import normalize_activity_plan, normalize_activity_dependencies
    allowed = {"event_id", "expected_revision", "intent", "activity_plan", "activity_dependencies", "summary", "project_id"}
    if set(args) - allowed:
        raise ValueError("Task reconfiguration cannot change identity, source, scope or evidence")
    event_id = text(args.get("event_id"), "event_id", 128)
    revision = args.get("expected_revision")
    if type(revision) is not int or revision < 0:
        raise ValueError("expected_revision must be a nonnegative integer")
    intent = args.get("intent")
    if intent not in {"full", "execute_only"}:
        raise ValueError("Invalid agent task intent")
    plan = normalize_activity_plan(args.get("activity_plan"))
    if intent == "execute_only" and set(plan) & {"analysis", "case_design", "authoring"}:
        raise ValueError("execute_only_scope: implemented scripts required; use full for script authoring")
    deps = args.get("activity_dependencies")
    graph = normalize_activity_dependencies(deps, plan) if deps is not None else None
    payload = {"kind": "task_reconfigured", "summary": text(args.get("summary"), "summary"),
               "expected_revision": revision, "intent": intent, "activity_plan": plan,
               "activity_dependencies": graph}
    if "project_id" in args:
        project = text(args["project_id"], "project_id", 128)
        from mino_nexus.resources.project_store import require_project
        from mino_nexus.platform.identity import execution_user
        with execution_user(owner):
            require_project(project)
        payload["project_id"] = project
    timestamp = now()
    with session_scope() as db:
        db.execute(sql("BEGIN IMMEDIATE"))
        row = _row(db, owner, task_id)
        previous = db.query(AgentTaskEvent).filter_by(owner_user_id=owner, task_id=task_id, event_id=event_id).first()
        if previous:
            if {key: previous.payload.get(key) for key in payload} != payload:
                raise ValueError("Agent event ID already used for different content")
            return view(row, db)
        if row.revision != revision:
            raise ValueError("agent_task_revision_conflict: read original task and retry with its current revision")
        state = deepcopy(row.state)
        if state["source"] != "external_agent" or state["status"] in TERMINAL:
            raise ValueError("Only an active external Agent task can be reconfigured")
        for phase in set(plan) - set(state.get("activity_plan") or []):
            if phase in {"analysis", "case_design"}:
                blocked = _design_not_required(db, owner, state, phase)
                if blocked:
                    raise ValueError(blocked)
        old_plan = state.get("activity_plan") or []
        old_graph = state.get("activity_dependencies")
        if old_graph is None:
            old_graph = {step: ([old_plan[i - 1]] if i else []) for i, step in enumerate(old_plan)}
        if deps is None:
            graph = {step: [dep for dep in old_graph.get(step, []) if dep in plan[:plan.index(step)]] for step in plan}
            if "authoring" in plan and "authoring" not in old_plan and "verification" in plan:
                graph["verification"] = list(dict.fromkeys([*graph["verification"], "authoring"]))
            graph = normalize_activity_dependencies(graph, plan)
        progress = {}
        for phase in plan:
            old = (state.get("activity_progress") or {}).get(phase, "pending")
            prior_deps = [dep for dep in old_graph.get(phase, []) if dep in plan]
            if old == "completed" and phase in old_plan and prior_deps == graph[phase] and all(progress.get(d) == "completed" for d in graph[phase]):
                progress[phase] = "completed"
            else:
                progress[phase] = "pending"
        if "project_id" in payload:
            project = payload["project_id"]
            if any(link.get("relation", "scope") == "scope" and link.get("project_id") and link["project_id"] != project for link in state["links"]):
                raise ValueError("Agent project correction conflicts with remaining scope links")
            target = state.get("target") or {}
            if target.get("app_id"):
                from mino_nexus.resources.project_store import require_app
                with execution_user(owner):
                    app = require_app(target["app_id"])
                if app.get("project_id") != project:
                    raise ValueError("Agent project correction conflicts with current target")
            state["project_binding"] = {"kind": "explicit", "id": project}
        recovery = {}
        if intent == "full" and "authoring" in plan:
            for link in state.get("links", []):
                if link.get("kind") == "workflow" and link.get("relation", "scope") == "scope":
                    workflow = db.get(AgentWorkflow, (owner, link["id"]))
                    if workflow and workflow.state.get("source_read_id"):
                        recovery[link["id"]] = workflow.state["source_read_id"]
        state.update(intent=intent, activity_plan=plan, activity_dependencies=graph,
                     activity_progress=progress, authoring_recovery=recovery, phase="", current_action=payload["summary"],
                     next_action="Continue the original workflow; inspect or implement missing scripts and repair verified bindings")
        payload["previous_configuration"] = {key: deepcopy(row.state.get(key)) for key in
                                              ("intent", "activity_plan", "activity_dependencies", "activity_progress", "phase")}
        payload["previous_configuration"]["project_id"] = row.project_id
        payload["configuration"] = {key: deepcopy(state.get(key)) for key in ("intent", "activity_plan", "activity_dependencies", "activity_progress")}
        if "project_id" in payload:
            row.project_id = payload["project_id"]
        _append(db, row, event_id, payload, timestamp)
        row.state = state
        return view(row, db)


def _refresh_inferred_project(row, state):
    if (state.get("project_binding") or {}).get("kind") != "inferred":
        return
    projects = {link["project_id"] for link in state.get("links", [])
                if link.get("relation", "scope") == "scope" and link.get("project_id")}
    if len(projects) <= 1:
        row.project_id = next(iter(projects), "")
        state["project_binding"] = {"kind": "inferred", "id": row.project_id}


def unlink(owner, task_id, kind, reference, event_id, expected_revision=None):
    if kind not in {"workflow", "execution", "debug", "design_baseline"}:
        raise ValueError("Invalid agent link kind")
    reference = text(reference, "reference", 128)
    event_id = text(event_id, "event_id", 128)
    payload = {"kind": "unlink", "summary": reference, "reference": {"kind": kind, "id": reference}, "expected_revision": expected_revision}
    with session_scope() as db:
        db.execute(sql("BEGIN IMMEDIATE"))
        row = _row(db, owner, task_id)
        state = deepcopy(row.state)
        prior = db.query(AgentTaskEvent).filter_by(owner_user_id=owner, task_id=task_id, event_id=event_id).first()
        if prior:
            if prior.payload != payload:
                raise ValueError("Agent event ID already used for different content")
            return view(row, db)
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision != row.revision):
            raise ValueError("agent_task_revision_conflict: refresh the association before repair")
        if not _append(db, row, event_id, payload, now()):
            return view(row, db)
        state["links"] = [item for item in state["links"] if (item["kind"], item["id"]) != (kind, reference)]
        _refresh_inferred_project(row, state)
        row.state = state
        return view(row, db)


def link(owner, task_id, kind, reference, relation=None, event_id=None, expected_revision=None):
    if relation not in {None, "scope", "reference", "dependency"}:
        raise ValueError("Invalid agent link relation")
    from mino_nexus.platform.identity import execution_user
    reference = text(reference, "reference", 128)
    request = {"kind": kind, "reference": reference, "relation": relation, "expected_revision": expected_revision}
    if event_id is not None:
        event_id = text(event_id, "event_id", 128)
        with session_scope() as db:
            row = _row(db, owner, task_id)
            previous = db.query(AgentTaskEvent).filter_by(owner_user_id=owner, task_id=task_id, event_id=event_id).first()
            if previous:
                if previous.payload.get("request") != request:
                    raise ValueError("Agent event ID already used for different content")
                return view(row, db)
    with execution_user(owner):
        if kind == "workflow":
            from mino_nexus.assistant.agent_workflow import operate
            obj = operate(owner, reference, "get", {})
        elif kind == "design_baseline":
            from mino_nexus.casework.quality_baselines import detail
            with session_scope() as db:
                project_id = _row(db, owner, task_id).project_id
            if not project_id:
                raise ValueError("Assign a project before linking a design baseline")
            obj = detail(project_id, reference, limit=1)
            obj["project_id"] = project_id
            if obj.get("kind") != "design":
                raise ValueError("Linked baseline is not a design baseline")
        elif kind == "execution":
            from mino_nexus.casework import run_store
            obj = run_store.get(reference)
        elif kind == "debug":
            from mino_nexus.resources.scout_record_store import get as record_get
            obj = record_get(reference)
            if obj:
                obj = {**obj, "project_id": (obj.get("payload") or {}).get("project_id", "")}
        else:
            raise ValueError("Invalid agent link kind")
    if obj is None:
        raise ValueError("Linked object not found")
    project = str(obj.get("project_id") or "")
    with session_scope() as db:
        db.execute(sql("BEGIN IMMEDIATE"))
        row = _row(db, owner, task_id)
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision != row.revision):
            raise ValueError("agent_task_revision_conflict: refresh the association before repair")
        state = deepcopy(row.state)
        item = {"kind": kind, "id": reference, "project_id": project, "app_id": str(obj.get("app_id") or "")}
        existing = next((link for link in state["links"] if link["kind"] == kind and link["id"] == reference), None)
        item["relation"] = relation or (existing or {}).get("relation", "scope")
        if item["relation"] == "scope" and row.project_id and project and row.project_id != project:
            raise ValueError("Agent link project mismatch")
        if kind == "design_baseline":
            target = state.get("target") or {}
            manifest = obj["manifest"]
            if target.get("requirement_id") and target["requirement_id"] != manifest["requirement_id"]:
                raise ValueError("Agent link requirement mismatch")
            if target.get("app_id") and not any(t["app_id"] == target["app_id"] and t["platform"] == target["platform"]
                                               for t in manifest["targets"]):
                raise ValueError("Agent link design target mismatch")
            item.update(content_hash=obj["content_hash"], test_conclusion="not_requested")

        if kind == "debug":
            item["task_id"] = str(obj.get("task_id") or "")
        if existing is not None and all(item.get(k) == v for k, v in existing.items()) and item["relation"] == existing.get("relation", "scope"):
            if event_id:
                _append(db, row, event_id, {"kind": "link", "summary": reference, "reference": item, "request": request}, now())
            return view(row, db)
        if existing is None and len(state["links"]) >= 1000:
            raise ValueError("Agent link limit reached")
        if item not in state["links"]:
            if not _append(db, row, event_id or "link:" + str(row.revision) + ":" + kind + ":" + reference,
                           {"kind": "link", "summary": reference, "reference": item, "request": request}, now()):
                return view(row, db)
            state["links"] = [link for link in state["links"] if (link["kind"], link["id"]) != (kind, reference)]
            state["links"].append(item)
            row.state = state
            if item["relation"] == "scope" and not row.project_id:
                row.project_id = project
                state["project_binding"] = {"kind": "inferred", "id": project}
            _refresh_inferred_project(row, state)
            row.state = state
        return view(row, db)


class PausedBeforeTool(ValueError):
    pass


_ACTIVE_CALL_LIMIT = 64
_STOP_CALL_RESERVE = 2
_STOP_SCOPES = {"task.cancel": ("execution", "task_id"),
                "debug.case.cancel": ("debug", "session_id"),
                "debug.case.close": ("debug", "session_id")}


def tool_begin(owner, task_id, call_id, name, label, *, allow_paused=False, args=None):
    timestamp = now()
    with session_scope() as db:
        db.execute(sql("BEGIN IMMEDIATE"))
        row = _row(db, owner, task_id)
        if row.state["status"] in TERMINAL:
            raise ValueError("Ended agent task cannot start a tool")
        bound_stop = False
        if name in _STOP_SCOPES:
            kind, field = _STOP_SCOPES[name]
            target = (args or {}).get(field)
            bound_stop = bool(target and any(link["kind"] == kind and link["id"] == target
                              and link.get("relation", "scope") == "scope" for link in row.state["links"]))
            if row.state["status"] == "paused" and not bound_stop:
                raise PausedBeforeTool("agent_task_stop_target_not_bound")
            if name == "debug.case.close" and (args or {}).get("review_unknown", False) is not False:
                bound_stop = False  # Explicit review can authorize resource reuse; it is not just a stop.
        if row.state["status"] == "paused" and not (allow_paused or bound_stop):
            raise PausedBeforeTool("agent_task_paused")
        state = deepcopy(row.state)
        # A full board must still have admission for original stop requests.
        if len(state["active_calls"]) >= _ACTIVE_CALL_LIMIT + (_STOP_CALL_RESERVE if bound_stop else 0):
            raise ValueError("Agent active call limit reached")
        _append(db, row, call_id + ":start", {"kind": "tool_started", "tool": name, "call_id": call_id, "summary": label}, timestamp)
        state['last_tool_activity_at'] = timestamp
        state['tool_activity_count'] = int(state.get('tool_activity_count', 0)) + 1
        state["active_calls"][call_id] = {"tool": name, "started_at": timestamp, "return_status": state["status"]}
        state.update(status="paused" if state["status"] == "paused" else "waiting_tool", last_heartbeat_at=timestamp)
        row.state = state


def retire_server_calls():
    """Clear dead server-local call slots, recording uncertainty instead of success."""
    timestamp = now()
    with session_scope() as db:
        db.execute(sql("BEGIN IMMEDIATE"))
        rows = db.query(AgentTask).filter(
            sql("json_type(state, '$.active_calls') = 'object' AND json_extract(state, '$.active_calls') != '{}'"),
        )
        retired = 0
        for row in rows.yield_per(64):
            state = deepcopy(row.state)
            calls = state.get("active_calls") or {}
            for call_id, call in calls.items():
                _append(db, row, call_id + ":end", {
                    "kind": "tool_finished", "call_id": call_id, "tool": call["tool"],
                    "ok": False, "elapsed_ms": 0, "status_code": 503,
                    "reason_code": "nexus_restarted_outcome_unknown", "outcome_unknown": True,
                    "summary": "Nexus 已重启，工具结果未确认；先查原回执，不自动重放",
                }, timestamp)
                retired += 1
            state["active_calls"] = {}
            if state["status"] == "waiting_tool":
                awaiting = any(q.get("blocks_task", True) and q["status"] != "resolved" for q in state["questions"])
                state["status"] = "waiting_user" if awaiting else "running"
            row.state = state
        return retired


def tool_end(owner, task_id, call_id, name, ok, elapsed_ms, status_code=0, reason_code="", *, progress=False):
    timestamp = now()
    with session_scope() as db:
        db.execute(sql("BEGIN IMMEDIATE"))
        row = _row(db, owner, task_id)
        if row.state["status"] in TERMINAL:
            raise ValueError("Ended agent task cannot receive a new tool result")
        state = deepcopy(row.state)
        payload = {"kind": "tool_finished", "tool": name, "call_id": call_id,
                "ok": ok, "elapsed_ms": elapsed_ms, "status_code": status_code, "reason_code": str(reason_code)[:128], "summary": "工具返回成功" if ok else "工具返回失败"}
        if call_id not in state["active_calls"]:
            previous = db.query(AgentTaskEvent).filter_by(owner_user_id=owner, task_id=task_id, event_id=call_id + ":end").first()
            if previous and previous.payload == payload:
                return
            raise ValueError("agent_tool_receipt_conflict" if previous else "agent_tool_call_missing")
        if state["active_calls"][call_id]["tool"] != name:
            raise ValueError("agent_tool_call_identity_mismatch")
        _append(db, row, call_id + ":end", payload, timestamp)
        if ok and isinstance(progress, dict) and progress.get('workflow_id'):
            state['startup_progress'] = {'tool': name, 'call_id': call_id, 'finished_at': timestamp,
                                         'workflow_id': progress['workflow_id']}
        finished = state["active_calls"].pop(call_id)
        awaiting = any(q.get("blocks_task", True) and q["status"] != "resolved" for q in state["questions"])
        paused = state["status"] == "paused" or finished.get("return_status") == "paused"
        state.update(status="paused" if paused else "waiting_tool" if state["active_calls"] else "waiting_user" if awaiting else "running", last_heartbeat_at=timestamp)
        row.state = state


def bind_request(owner, task_id, request):
    with session_scope() as db:
        db.execute(sql("BEGIN IMMEDIATE"))
        row = _row(db, owner, task_id)
        state = deepcopy(row.state)
        state["request_id"] = request["id"]
        state["native_request"] = deepcopy(request)
        row.state = state
        row.revision += 1
        row.updated_at = now()


def for_request(owner, request_id):
    with session_scope() as db:
        row = db.query(AgentTask).filter(AgentTask.owner_user_id == owner,
                AgentTask.state["request_id"].as_string() == request_id).order_by(AgentTask.updated_at.desc()).first()
        return row.task_id if row else ""


def assign_project(owner, task_id, project_id):
    from mino_nexus.platform.identity import execution_user
    from mino_nexus.resources.project_store import require_project
    with execution_user(owner):
        require_project(project_id)
    with session_scope() as db:
        db.execute(sql("BEGIN IMMEDIATE"))
        row = _row(db, owner, task_id)
        if row.project_id and row.project_id != project_id:
            raise ValueError("Agent task project mismatch")
        if not row.project_id:
            row.state = {**row.state, "project_binding": {"kind": "inferred", "id": project_id}}
            row.project_id = project_id
            _append(db, row, "project:" + project_id, {"kind": "project", "summary": project_id}, now())


def _supervision(state, presentation, current):
    flows = presentation.get('workflows', [])
    last = max([state.get('last_progress_at') or '', *(f.get('last_evidence_at') or '' for f in flows)]) or None
    seconds = None
    if last:
        seconds = max(0, (current - datetime.fromisoformat(last.replace('Z', '+00:00'))).total_seconds())
    measured = [f for f in flows if (f.get('business_progress') or {}).get('authority') == 'original_admitted_formal_receipts']
    formal_at = max(((f.get('business_progress') or {}).get('last_decision_at') or '' for f in measured), default='')
    start = max(formal_at, state.get('started_at', ''))
    formal_seconds = None
    if start and measured:
        formal_seconds = max(0, (current - datetime.fromisoformat(start.replace('Z', '+00:00'))).total_seconds())
    tool_at = state.get('last_tool_activity_at', '')
    eligible = state['status'] not in TERMINAL | {'paused'} and any(
        f.get('source_status') != 'drafting' and not f['business_progress'].get('all_targets_decided') for f in measured)
    stalled = bool(eligible and tool_at and tool_at > start and formal_seconds is not None and formal_seconds >= 300)
    return {'last_progress_at': last, 'stagnant_seconds': round(seconds) if seconds is not None else None,
            'last_formal_verdict_at': formal_at or None,
            'verdict_stagnant_seconds': round(formal_seconds) if formal_seconds is not None else None,
            'verdict_stalled': stalled, 'verdict_stall_reason': 'tool_activity_without_new_formal_verdict' if stalled else '',
            'diagnostic_only': True, 'automatic_action': None,
            'progress_source': 'evidence_backed_activity_not_heartbeat',
            'validation': [{'workflow_id': f['workflow_id'], 'expected': f['coverage']['expected'],
                            'business_progress': f.get('business_progress'),
                            'implemented': f['coverage']['implemented'], 'judged': f['coverage'].get('fully_judged'),
                            'passed': f['coverage']['formal_verified'], 'blocked': f['coverage']['blocked'],
                            'business_gaps': f['coverage'].get('unresolved_business_gaps', 0),
                            'delivery_blocked': bool(f['coverage'].get('delivery_blocked', f.get('delivery_blocked', False)))} for f in flows],
            'current': next((f.get('attention') for f in flows if f.get('attention')), None),
            'waiting_questions': sum(q['status'] == 'open' for q in state['questions']),
            'answers_awaiting_agent': sum(q['status'] == 'answered' for q in state['questions']),
            'answers_awaiting_verification': sum(q['status'] == 'acknowledged' for q in state['questions'])}


def inbox(owner, task_id, after_seq=0):
    with session_scope() as db:
        row = _row(db, owner, task_id)
        current_view = view(row, db)
        changes = db.query(AgentTaskEvent).filter(AgentTaskEvent.owner_user_id == owner,
            AgentTaskEvent.task_id == task_id, AgentTaskEvent.seq > after_seq).order_by(AgentTaskEvent.seq).limit(100).all()
        high = max([after_seq, *(e.seq for e in changes)])
        workflow_answers = []
        for ref in row.state.get('links', []):
            if ref['kind'] == 'workflow' and ref.get('relation', 'scope') == 'scope':
                flow = db.get(AgentWorkflow, (owner, ref['id']))
                if flow:
                    workflow_answers.append({'workflow_id': ref['id'], 'answers': deepcopy(flow.state.get('answers', {}))})
        return {'task_id': task_id, 'after_seq': after_seq, 'next_seq': high, 'has_more': high < row.next_seq - 1,
                'answers': current_view['answer_inbox']['pending'], 'workflow_answers': workflow_answers,
                'events': [{'seq': e.seq, **deepcopy(e.payload), 'at': e.created_at} for e in changes if e.payload['kind'] in {'question', 'answer', 'acknowledge', 'answer_verified'}],
                'instruction': 'Read and acknowledge answers, then verify against current conditions. Resume only affected cases after verification; do not replay unknown writes.'}


def _sync_business_gap(db, owner, task_id, question, status):
    workflow_id = question.get('workflow_id')
    if not workflow_id:
        return
    row = db.get(AgentWorkflow, (owner, workflow_id))
    if row is None:
        raise ValueError('business_question_workflow_missing')
    state = deepcopy(row.state)
    gaps = state.setdefault('business_gaps', {})
    gaps[task_id + ':' + question['question_id']] = {'question_id': question['question_id'], 'agent_task_id': task_id,
        'blocks_task': question.get('blocks_task', True),
        'affected_units': deepcopy(question.get('affected_units') or (row.state.get('expected_units', []) if question.get('blocks_task') else [])), 'category': question.get('category', 'other'),
        'status': status, 'summary': question.get('summary', ''), 'updated_at': now()}
    if status != 'resolved':
        state['delivery_status'] = 'in_progress'
    row.state, row.revision, row.updated_at = state, row.revision + 1, now()
