"""Human-readable facts from owned, explicitly linked ledgers."""
from copy import deepcopy
from mino_nexus.contract.agent_question_policy import internal_question
from mino_nexus.contract.agent_workflow import summary
from mino_nexus.contract.case_receipts import project as receipts
from mino_nexus.models.agent_workflow import AgentWorkflow
from mino_nexus.models.run import AppRegressionRun

LABELS = {'analysis': '理解需求', 'case_design': '设计人工用例', 'authoring': '编写与调试脚本',
          'preparation': '准备环境与数据', 'verification': '正式测试', 'report': '交付报告',
          'exploration': '遍历与探索测试', 'impact_analysis': '分析需求变更'}


def project(db, row):
    state = row.state
    workflows, execution = [], None
    for ref in reversed(state.get('links', [])):
        if ref['kind'] == 'workflow':
            workflow = db.get(AgentWorkflow, (row.owner_user_id, ref['id']))
            if workflow:
                from mino_nexus.contract.workflow_paging import compact
                from mino_nexus.contract.testing_plan import brief_progress
                workflow_state = deepcopy(workflow.state)
                if workflow_state.get('testing_plan'):
                    from mino_nexus.contract.testing_plan import sync_receipts
                    run_rows = {tid: db.get(AppRegressionRun, tid) for tid in workflow_state.get('task_contexts', {})}
                    sync_receipts(workflow_state, {tid: r.payload for tid, r in run_rows.items() if r and r.owner_user_id == row.owner_user_id}, row.owner_user_id)
                full = summary(workflow_state)
                facts = compact(full, preview_limit=3, maximum=15000)
                workflows.append({'workflow_id': ref['id'],
                    'testing_plan_progress': brief_progress(full['coverage'].get('testing_plan')),
                    'recovery': facts.get('recovery'), **{k: facts[k] for k in
                    ('scope', 'source_status', 'coverage', 'units', 'help_requests', 'delivery_status', 'draft_actions', 'findings', 'closeout', 'dependencies')},
                    'pages': facts['pages'], 'response_complete': facts['response_complete'],
                    'pending_questions': sum(not q.get('answer') for q in full['help_requests']),
                    'active_attempts': [a for a in full['attempts'] if not a['outcome']][-10:]})
        elif ref['kind'] == 'execution' and execution is None:
            run = db.get(AppRegressionRun, ref['id'])
            if run and run.owner_user_id == row.owner_user_id:
                doc = run.payload or {}
                execution = {'task_id': ref['id'], 'status': doc.get('status'), **receipts(doc)}
    phase = state.get('phase', '')
    action = state.get('current_action', '')
    if workflows:
        flow = workflows[0]
        if flow['source_status'] == 'drafting':
            phase = 'case_design'
            if flow['draft_actions']:
                action = flow['draft_actions'][-1]['action']
        elif flow['active_attempts']:
            attempt = flow['active_attempts'][-1]
            phase = attempt['stage']
            action = f"{attempt['unit']}：{attempt['action']}"
    active = (execution or {}).get('active_cases', [])
    if active:
        action = '；'.join(f"{c['case_id']}：{c['step'] or '设备未上报具体步骤'}" for c in active[:3])
    workflow_questions = [q for flow in workflows for q in flow['help_requests'] if not q.get('answer')]
    actionable = [q for q in state.get('questions', []) if not internal_question(q.get('missing'))]
    questions = [q for q in actionable if q['status'] == 'open']
    next_action = state.get('next_action', '')
    if state['status'] in {'completed', 'failed', 'cancelled'}:
        next_action = '任务已结束；沟通记录仅作历史保留，未读取不代表仍需回答。'
    elif questions or any(flow['pending_questions'] for flow in workflows):
        next_action = f"请回答下方 {len(questions) + sum(flow['pending_questions'] for flow in workflows)} 个问题；答案提交后等待 Agent 读取并核验"
    elif any(internal_question(q.get('missing')) and q['status'] != 'acknowledged' for q in state.get('questions', [])):
        next_action = '内部工具参数由 Agent 查询配置并修正，无需用户补充。'
    elif any(q['status'] == 'answered' for q in actionable):
        next_action = '答案已提交，等待 Agent 读取并核验'
    target = state.get('target') or {}
    environment = state.get('environment') or ''
    if target.get('app_id'):
        from mino_nexus.models.project import App
        app = db.get(App, target['app_id'])
        environment = ' · '.join([app.name if app else target['app_id'], target['platform'], target['environment']])
    return {'activities': [{'phase': step, 'label': LABELS[step],
                                 **({'status': state.get('activity_progress', {}).get(step, 'pending'),
                                     'depends_on': state['activity_dependencies'][step]}
                                    if state.get('activity_dependencies') is not None else {})}
                           for step in (state.get('activity_plan') or [])],
            'target': target, 'phase': phase, 'phase_label': LABELS.get(phase, '阶段尚未上报'),
            'action': action or '尚未收到业务进度上报', 'next_action': next_action or '下一步尚未上报',
            'scope': state.get('scope') or (workflows[0]['scope'] if workflows else state['title']),
            'environment': environment or '环境尚未上报',
            'workflows': workflows, 'execution': execution}
