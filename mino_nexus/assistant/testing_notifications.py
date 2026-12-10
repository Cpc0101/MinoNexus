"""Important workflow events use the existing owner-bound durable IM delivery."""
from copy import deepcopy

from sqlalchemy import and_, or_
from mino_nexus.core.database import session_scope
from mino_nexus.models.agent_workflow import AgentWorkflow
from mino_nexus.contract.quality import digest
from mino_nexus.platform.identity import execution_user
from mino_nexus.assistant import store
from mino_nexus.assistant.assistant_notify import wake

_CURSOR = ("", "")
_PAGE = 12


def events(view):
    plan = view['coverage'].get('testing_plan')
    if not plan:
        return []
    result = []
    for part in plan['parts']:
        if part['testing_closed']:
            result.append(('part:' + part['part_id'] + ':' + part['run_id'],
                f"{part['title']}：完整判定 {part['judged']}/{part['expected']}，通过 {part['passed']}，失败 {part['failed']}。"))
    if plan['testing_closed']:
        result.append(('complete:' + plan['plan_hash'], '测试计划已完整判定。' + ('约定范围通过。' if plan['all_verified'] else '存在未通过项。')))
    if plan['unsafe_execution_count'] or plan['unsafe_preparation_count']:
        result.append(('unsafe:' + plan['plan_hash'] + ':' + str(plan['unsafe_execution_count']) + ':' + str(plan['unsafe_preparation_count']), '存在未知写入或未完成清理；已停止后续派单，请核对原任务。'))
    managed = (view.get('recovery') or {}).get('managed') or {}
    if managed.get('status') in {'needs_attention', 'reconcile_original_admission', 'revision_requires_rearm', 'job_limit'}:
        result.append(('attention:' + digest({'status': managed.get('status'), 'plan_hash': plan['plan_hash'], 'jobs': [(j['request_id'], j['status'], j['error']) for j in managed.get('jobs', [])]}), '持久调度需要处理：' + managed['status'] + '。未声明测试完成。'))
    return result


def tick():
    """Materialize a bounded keyset page; this producer never sends an IM."""
    from mino_nexus.assistant.agent_workflow import operate

    global _CURSOR
    cursor_owner, cursor_workflow = _CURSOR
    with session_scope() as db:
        query = (db.query(AgentWorkflow).filter(AgentWorkflow.state['testing_notification']['enabled'].as_boolean() == True)
                 .filter(or_(AgentWorkflow.owner_user_id > cursor_owner,
                     and_(AgentWorkflow.owner_user_id == cursor_owner, AgentWorkflow.workflow_id > cursor_workflow)))
                 .order_by(AgentWorkflow.owner_user_id, AgentWorkflow.workflow_id).limit(_PAGE))
        flows = [(row.owner_user_id, row.workflow_id, deepcopy(row.state['testing_notification'])) for row in query]
    for owner, wid, config in flows:
        _CURSOR = owner, wid
        with execution_user(owner):
            view = operate(owner, wid, 'get', {})
            destination = config['destination']
            for key, message in events(view):
                event_id = 'workflow-' + digest([wid, key])
                ctx = {**destination['reply_ctx'], '_workflow_event': {'workflow_id': wid, 'message': message}}
                store.add_subscription({**destination, 'user_id': owner, 'kind': 'workflow_event',
                                        'target_id': event_id, 'reply_ctx': ctx})
                wake()
    if len(flows) < _PAGE:
        _CURSOR = ("", "")
