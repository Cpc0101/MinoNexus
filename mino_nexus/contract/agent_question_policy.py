"""Technical tool parameters are Agent repairs, not operator decisions."""
import re

INTERNAL_FIELDS = frozenset({"session_id", "client_request_id", "attempt_id", "plugin", "command",
    "workflow_id", "agent_task_id", "node_id", "operation_id", "revision", "expected_revision",
    "request_id", "source_hash", "script_targets", "execution_id", "task_id", "run_id"})


def internal_question(field):
    parts = set(re.split(r"[\s,、]+", str(field or "").strip().lower())) - {""}
    return bool(parts & INTERNAL_FIELDS)


CATEGORIES = {'requirement', 'expectation', 'ui', 'resource', 'environment', 'configuration', 'data', 'other'}


def business_fields(args, state, db, owner):
    from mino_nexus.contract.agent_workflow import text, facts
    from mino_nexus.core.stable_digest import digest
    category = args.get('category', 'other')
    if category not in CATEGORIES:
        raise ValueError('business_question_category_invalid')
    affected = args.get('affected_units', [])
    if not isinstance(affected, list) or len(affected) > 1000 or any(not isinstance(u, str) or not u.strip() or len(u) > 128 for u in affected) or len(set(affected)) != len(affected):
        raise ValueError('business_question_units_invalid')
    workflow_id = args.get('workflow_id', '')
    if affected or workflow_id:
        from mino_nexus.models.agent_workflow import AgentWorkflow
        workflow = db.get(AgentWorkflow, (owner, workflow_id))
        if not workflow or workflow.state.get('project_id') != state.get('project_binding', {}).get('id') or not set(affected) <= set(workflow.state.get('expected_units', [])):
            raise ValueError('business_question_workflow_scope_mismatch')
        if not any(l['kind'] == 'workflow' and l['id'] == workflow_id and l.get('relation', 'scope') == 'scope' for l in state.get('links', [])):
            raise ValueError('business_question_workflow_link_required')
    blocks = args.get('blocks_task', not bool(affected))
    if type(blocks) is not bool:
        raise ValueError('business_question_blocks_invalid')
    value = {'category': category, 'workflow_id': workflow_id, 'affected_units': affected,
             'needed_answer': text(args.get('needed_answer', ''), 'needed_answer', required=False),
             'independent_actions': facts(args.get('independent_actions', [])), 'blocks_task': blocks,
             'conditions': text(args.get('conditions', ''), 'conditions', required=False)}
    value['fingerprint'] = digest({'category': category, 'workflow': workflow_id, 'units': sorted(affected),
        'question': ' '.join(str(args.get('question', '')).lower().split()),
        'missing': ' '.join(str(args.get('missing', '')).lower().split()), 'conditions': value['conditions']})
    return value
