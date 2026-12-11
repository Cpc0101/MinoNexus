"""MCP task-bound entry points, independent of client or token heuristics."""
PHASES = ('analysis', 'case_design', 'authoring', 'preparation', 'verification', 'report', 'exploration', 'impact_analysis')
LIFECYCLES = frozenset({'not_started', 'running', 'paused', 'ended'})
TASK_OUTCOMES = frozenset({'completed', 'failed', 'cancelled'})
OPTIONAL_TASK_TOOLS = frozenset({'debug_case', 'debug_case_execute', 'debug_case_close', 'debug_case_cancel'})
BOUND_TOOLS = frozenset({'case_run', 'case_sheet_writeback',
                        'agent_workflow_sheet_output_bind', 'agent_workflow_bootstrap', 'agent_workflow_init', 'agent_workflow_start',
                        'agent_workflow_draft', 'agent_workflow_finish', 'agent_workflow_report', 'agent_workflow_finding',
                        'agent_workflow_context', 'agent_workflow_resolve', 'agent_workflow_dependency', 'agent_workflow_plan', 'agent_workflow_schedule', 'agent_workflow_execution',
                        'resource_asset_prepare', 'resource_asset_prepared'})


def requires_task(name):
    return name.replace('.', '_') in BOUND_TOOLS


def optional_task(name):
    return name.replace('.', '_') in OPTIONAL_TASK_TOOLS


def lifecycle(state):
    status = state.get('status')
    if status in TASK_OUTCOMES:
        return 'ended'
    if status == 'paused':
        return 'paused'
    saved = state.get('lifecycle_status')
    if saved in LIFECYCLES:
        return saved
    return 'running' if state.get('started_at') else 'not_started'


def record_lifecycle(state, status):
    previous = lifecycle(state)
    state['lifecycle_status'] = (
        'ended' if status in TASK_OUTCOMES else
        'paused' if status == 'paused' else
        'running' if status == 'running' else previous
    )
    state['task_outcome'] = status if status in TASK_OUTCOMES else ''


def normalize_activity_plan(value):
    if (not isinstance(value, list) or not 1 <= len(value) <= len(PHASES)
            or any(not isinstance(step, str) or step not in PHASES for step in value)
            or len(set(value)) != len(value)):
        raise ValueError("activity_plan must be a nonempty ordered list of distinct task phases")
    return list(value)


def normalize_activity_dependencies(value, plan):
    if not isinstance(value, dict) or not plan or any(key not in plan for key in value):
        raise ValueError("Invalid activity dependencies")
    for step, deps in value.items():
        if (not isinstance(deps, list)
                or any(not isinstance(dep, str) or dep not in plan[:plan.index(step)] for dep in deps)
                or len(set(deps)) != len(deps)):
            raise ValueError("Activity dependencies must refer to preceding distinct activities")
    return {step: list(value.get(step, [])) for step in plan}


def activity_event(graph, current, phase, status):
    if phase not in graph or status not in {'running', 'completed', 'failed'}:
        raise ValueError("Invalid activity update")
    before = current.get(phase, 'pending')
    if status == before:
        return dict(current)
    if before == 'pending' and status == 'running':
        if any(current.get(dep) != 'completed' for dep in graph[phase]):
            raise ValueError("Activity dependencies not completed")
    elif before != 'running' or status not in {'completed', 'failed'}:
        raise ValueError("Invalid activity transition")
    return {**current, phase: status}
