"""Startup presentation is not an external agent's terminal response."""


PROGRESS_TOOLS = frozenset({'agent_workflow_start', 'agent_workflow_plan', 'agent_workflow_draft',
    'agent_workflow_context', 'agent_workflow_execution', 'agent_workflow_finding',
    'resource_asset_prepare', 'resource_asset_prepared', 'debug_case', 'debug_case_execute', 'case_run'})


def progress_action(name, args):
    name = name.replace('.', '_')
    return (name in PROGRESS_TOOLS and not
            (name == 'agent_workflow_execution' and (args.get('execution') or {}).get('action') == 'query'))


def startup_protocol(task_id: str, board_url: str, required: bool, *, active: bool, phase: str = '',
                     workflow_ids=(), progress=None, next_action: str = '') -> dict:
    stage = ('registered' if required else 'announced' if not (phase and next_action) else
             'phase_reported' if not workflow_ids else 'workflow_bound' if not progress or progress.get('workflow_id') not in workflow_ids else 'progressing')
    return {
        "stage": stage,
        "phase_reported": bool(phase and next_action),
        "workflow_ids": list(workflow_ids),
        "progress_receipt": progress or None,
        "startup_ready": stage == 'progressing',
        "continuation_required": active,
        "completion_requires": "authoritative_current_scope_report_and_task_closeout_or_nonfinal_checkpoint",
        "contract": "agent_startup.v1",
        "required": required,
        "startup_is_completion": False,
        "progress_channel": "commentary",
        "continue_in_same_turn": active,
        "requires_current_request_binding": True,
        "compatible_transport": "startup_text_with_next_tool_call_not_content_only",
        "next_tool": "agent_task_event" if required and active else None,
        "task_id": task_id,
        "board_url": board_url,
        "declaration": {"startup_delivered": True, "summary_requires_board_url": True} if required and active else {},
        "after_declaration": "verify_current_workflow_binding_then_authorized_next_action" if active else None,
        "execution_authorized": False,
        "automatic_resume": False,
    }
