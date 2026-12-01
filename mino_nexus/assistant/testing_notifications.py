"""Important workflow events use the existing owner-bound durable IM delivery."""
from copy import deepcopy
from mino_nexus.core.database import session_scope
from mino_nexus.models.agent_workflow import AgentWorkflow
from mino_nexus.contract.quality import digest
from mino_nexus.platform.identity import execution_user
from mino_nexus.assistant import store
from mino_nexus.assistant.assistant_notify import _SEND_LOCK, _claim_notification, _progress, _channel_capabilities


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
    from mino_nexus.assistant.agent_workflow import operate
    from mino_nexus.assistant.assistant_gateway import validated_source, send_to_chat
    from mino_nexus.assistant.assistant_reports import configuration
    with session_scope() as db:
        flows = [(r.owner_user_id, r.workflow_id, deepcopy(r.state['testing_notification'])) for r in db.query(AgentWorkflow).filter(
            AgentWorkflow.state['testing_notification']['enabled'].as_boolean() == True).all()]
    with _SEND_LOCK:
        for owner, wid, config in flows:
            with execution_user(owner):
                view = operate(owner, wid, 'get', {})
                dest = config['destination']
                base = configuration(owner)['effective_url'].rstrip('/')
                for key, message in events(view):
                    event_id = 'workflow-' + digest([wid, key])
                    ctx = {**dest['reply_ctx'], '_workflow_event': {'workflow_id': wid, 'message': message}}
                    store.add_subscription({**dest, 'user_id': owner, 'kind': 'workflow_event', 'target_id': event_id, 'reply_ctx': ctx})
                # Pending subscriptions retain their original bounded message after a crash.
                from mino_nexus.models.assistant import AssistantSubscription
                with session_scope() as db:
                    pending = [{c.name: deepcopy(getattr(r, c.name)) for c in r.__table__.columns} for r in db.query(AssistantSubscription).filter_by(user_id=owner, kind='workflow_event', status='active')]
                for sub in pending:
                    if (sub.get('reply_ctx', {}).get('_workflow_event') or {}).get('workflow_id') != wid:
                        continue
                    token, first = _claim_notification(sub, sub['target_id'])
                    if not token:
                        continue
                    sid, ctx = int(sub['id']), sub['reply_ctx']
                    try:
                        instance = str(ctx.get('instance_id') or ctx.get('bot_uuid') or '')
                        if validated_source({**sub, 'instance_id': instance}) != owner:
                            raise PermissionError('binding_revoked')
                        capability = _channel_capabilities(sub, instance)
                        message = ctx['_workflow_event']['message']
                        if ctx.get('chat_type') == 'group':
                            from mino_nexus.assistant.assistant_conversation import group_policy
                            policy = group_policy({**ctx, 'channel': sub['channel'], 'chat_id': sub['chat_id']})
                            if not policy.get('enabled') or not policy.get('allow_execute'):
                                raise PermissionError('binding_revoked')
                            if not policy.get('disclose_results'):
                                message = '测试计划状态已更新，详情请在私聊或 Workbench 查看。'
                        if base and ctx.get('chat_type') != 'group':
                            from urllib.parse import quote
                            message += '\n' + base + '/testing/projects/' + quote(view.get('project_id', ''), safe='') + '?tab=tasks&taskView=workflow&workflow=' + quote(wid, safe='')
                        from mino_nexus.assistant.assistant_notify import _clip
                        message = _clip(message, capability['max_characters'], capability['length_unit'])
                        if first == 0:
                            store.require_im_binding(owner, sub['channel'], sub['node_id'], ctx)
                            send_to_chat(channel=sub['channel'], node_id=sub['node_id'], chat_id=sub['chat_id'], sender_id=sub['sender_id'],
                                reply_ctx=ctx, text=message, delivery_id='notify-' + str(sid) + '-' + sub['target_id'] + '-0')
                        _progress(sid, token, delivered=1, state='done')
                    except PermissionError:
                        _progress(sid, token, state='revoked', error='binding_revoked')
                    except Exception as exc:
                        _progress(sid, token, state='uncertain' if '未知' in str(exc) else 'pending', error=type(exc).__name__)
