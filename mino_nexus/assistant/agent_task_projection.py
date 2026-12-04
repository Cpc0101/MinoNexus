"""Human-readable facts from owned, explicitly linked ledgers."""
from copy import deepcopy
from datetime import datetime, timezone
from mino_nexus.contract.agent_question_policy import internal_question
from mino_nexus.contract.agent_workflow import summary, pending_impact_units
from mino_nexus.contract.case_receipts import project as receipts
from mino_nexus.models.agent_workflow import AgentWorkflow
from mino_nexus.models.run import AppRegressionRun

LABELS = {'analysis': '理解需求', 'case_design': '设计人工用例', 'authoring': '编写与调试脚本',
          'preparation': '准备环境与数据', 'verification': '正式测试', 'report': '交付报告',
          'exploration': '遍历与探索测试', 'impact_analysis': '分析需求变更'}

_DERIVATION_ORDER = ('analysis', 'authoring', 'preparation', 'verification')


def _derived_activities(workflow_state, cov):
    """Recover the real activity combination from a linked workflow when none was declared.

    Only a locked workflow gives a trustworthy sequence: while the source is still
    being drafted the work is design, and a closed run only delivers the report.
    """
    if not workflow_state.get('expected_units'):
        return None
    if not workflow_state.get('source_read_id'):
        return ['analysis', 'case_design']
    if cov.get('testing_closed') and not pending_impact_units(workflow_state):
        return ['report']
    stages = {row.get('stage') for row in cov.get('next_actions') or []}
    stages.update(row.get('stage') for row in workflow_state.get('attempts', []) if not row.get('outcome'))
    if pending_impact_units(workflow_state):
        stages.update({'analysis', 'authoring'})
    steps = [stage for stage in _DERIVATION_ORDER if stage in stages]
    if 'exploration' in stages:
        steps.append('exploration')
    if not steps:
        # A sealed workflow can have no pending attempt or next_action while its
        # linked task carries no declared plan yet. Derive the real run sequence
        # from coverage instead of pretending only the delivery report remains.
        if cov.get('missing'):
            steps = ['authoring', 'preparation', 'verification']
        elif cov.get('verification_missing') or cov.get('pending_dependencies'):
            steps = ['preparation', 'verification']
    return steps + ['report']


DESIGN_STAGES = {'analysis', 'case_design', 'authoring'}


def _design_open(workflow_state, cov):
    """True when a linked, sealed workflow still has design work for some unit.

    Used to keep an agent's declared activity plan honest: a plan that still
    promises 理解需求/编写 for a run-only workflow would show steps the server
    refuses to accept.
    """
    if not workflow_state.get('expected_units') or not workflow_state.get('source_read_id'):
        return None
    if pending_impact_units(workflow_state):
        return True
    if any(row.get('stage') in DESIGN_STAGES for row in cov.get('next_actions') or []):
        return True
    return any(not row.get('outcome') and row.get('stage') in DESIGN_STAGES
               for row in workflow_state.get('attempts') or [])


def project(db, row):
    state = row.state
    workflows, execution, derived = [], None, None
    related_workflows = []
    design_open = False
    for ref in reversed(state.get('links', [])):
        if ref.get('relation', 'scope') != 'scope':
            if ref['kind'] == 'workflow':
                related = db.get(AgentWorkflow, (row.owner_user_id, ref['id']))
                if related:
                    related_workflows.append({'workflow_id': ref['id'],
                    'business_progress': deepcopy(full['coverage'].get('business_progress')), 'scope': related.state.get('scope', ''),
                                              'relation': ref['relation']})
            continue
        if ref['kind'] == 'workflow':
            workflow = db.get(AgentWorkflow, (row.owner_user_id, ref['id']))
            if workflow:
                from mino_nexus.contract.workflow_paging import compact
                from mino_nexus.contract.testing_plan import brief_progress
                workflow_state = deepcopy(workflow.state)
                from mino_nexus.contract.workflow_receipts import reduce_receipts
                run_rows = {tid: db.get(AppRegressionRun, tid) for tid in workflow_state.get('task_contexts', {})}
                tasks = {tid: r.payload for tid, r in run_rows.items() if r and r.owner_user_id == row.owner_user_id}
                dispositions, execution_receipts = reduce_receipts(workflow_state, tasks, owner=row.owner_user_id)
                workflow_state.update(observed_dispositions=dispositions, execution_receipts=execution_receipts)
                if workflow_state.get('testing_plan'):
                    from mino_nexus.contract.testing_plan import sync_receipts
                    sync_receipts(workflow_state, tasks, row.owner_user_id)
                from mino_nexus.assistant.workflow_calibration_reuse import refresh_dependencies
                refresh_dependencies(db, workflow_state, row.owner_user_id, datetime.now(timezone.utc).isoformat())
                from mino_nexus.assistant.workflow_sheet_writeback import sync_native_uncertainty
                sync_native_uncertainty(db, row.owner_user_id, workflow_state)
                full = summary(workflow_state, datetime.now(timezone.utc).isoformat())
                facts = compact(full, preview_limit=3, maximum=15000)
                workflows.append({'workflow_id': ref['id'],
                    'business_progress': deepcopy(full['coverage'].get('business_progress')),
                    'testing_plan_progress': brief_progress(full['coverage'].get('testing_plan')),
                    'last_evidence_at': max((receipt.get('finished_at', '') for rows in full.get('execution_receipts', {}).values() for receipt in rows if receipt.get('evidence_bound')), default=''), 'attention': deepcopy(full.get('attention')), 'standards': deepcopy(full.get('standards')), 'recovery': facts.get('recovery'), **{k: facts.get(k) for k in
                    ('scope', 'source_status', 'coverage', 'units', 'help_requests', 'delivery_status', 'delivery_blockers', 'business_gaps', 'unresolved_business_gaps', 'native_writes', 'draft_actions', 'findings', 'calibrations', 'calibration_metrics', 'closeout', 'dependencies')},
                    'delivery_blocked': full['delivery_blocked'],
                    'pages': facts['pages'], 'response_complete': facts['response_complete'],
                    'pending_questions': sum(not q.get('answer') for q in full['help_requests']),
                    'active_attempts': [a for a in full['attempts'] if not a['outcome']][-10:]})
                if derived is None:
                    derived = _derived_activities(workflow_state, full['coverage'])
                # None means the source is not locked yet: the real sequence is still design.
                pending = _design_open(workflow_state, full['coverage'])
                if (pending is None or pending or
                        (state.get("intent") == "full" and (state.get("authoring_recovery") or {}).get(ref["id"]) == workflow_state.get("source_read_id"))):
                    design_open = True
        elif ref['kind'] == 'execution' and execution is None:
            run = db.get(AppRegressionRun, ref['id'])
            if run and run.owner_user_id == row.owner_user_id:
                doc = run.payload or {}
                execution = {'task_id': ref['id'], 'status': doc.get('status'), **receipts(doc)}
    # An execute_only task is registered after requirement and case work are
    # locked. Even without a linked workflow it must never derive or display the
    # design stages, because the server also refuses those phases.
    intent = state.get('intent') or 'full'
    if intent == 'execute_only':
        design_open = False
        if derived is not None:
            derived = [step for step in derived if step not in DESIGN_STAGES] or ['report']
    phase = state.get('phase', '')
    action = state.get('current_action', '')
    phase_source = 'phase_report' if phase and (action or state.get('next_action')) else ''
    design_phase_stale = intent == 'execute_only' and phase in DESIGN_STAGES
    if design_phase_stale:
        # Legacy tasks registered before execute_only existed can still carry
        # the design action text; the plan gate says that work never ran.
        action = ''
        phase_source = ''
    if workflows:
        flow = workflows[0]
        if flow['source_status'] == 'drafting':
            phase = 'case_design'
            if flow['draft_actions']:
                action = flow['draft_actions'][-1]['action']
                phase_source = 'workflow_draft'
            else:
                phase_source = ''
        elif flow['active_attempts']:
            attempt = flow['active_attempts'][-1]
            phase = attempt['stage']
            action = f"{attempt['unit']}：{attempt['action']}"
            phase_source = 'workflow_attempt'
    declared = state.get('activity_plan') or []
    if declared and (intent == 'execute_only' or (derived is not None and not design_open)):
        declared = [step for step in declared if step not in DESIGN_STAGES]
    if derived is not None and not declared and phase not in derived and state['status'] not in {'completed', 'failed', 'cancelled'}:
        # A stale phase declaration cannot override the linked workflow's pending work.
        phase = derived[0]
        action = ''
        phase_source = ''
    active = (execution or {}).get('active_cases', [])
    debug_sessions = {(c['case_id'], c['session_id']) for c in (execution or {}).get('debug_sessions', [])}
    formal = [c for c in active if (c['case_id'], c['session_id']) not in debug_sessions]
    if formal:
        phase = 'verification'
        phase_source = 'scout_execution'
        action = '；'.join(f"{c['case_id']}：{c['step'] or '设备未上报具体步骤'}" for c in formal[:3])
    elif active:
        phase = state.get('phase', '') if not design_phase_stale else ''
        phase_source = 'phase_report' if phase and not design_phase_stale and state.get('current_action') else ''
        action = 'Scout 调试取证中（非正式执行）'
    workflow_questions = [q for flow in workflows for q in flow['help_requests'] if not q.get('answer')]
    actionable = [q for q in state.get('questions', []) if not internal_question(q.get('missing'))]
    questions = [q for q in actionable if q['status'] == 'open']
    next_action = '' if design_phase_stale else state.get('next_action', '')
    if state['status'] in {'completed', 'failed', 'cancelled'}:
        next_action = '任务已结束；沟通记录仅作历史保留，未读取不代表仍需回答。'
    elif questions or any(flow['pending_questions'] for flow in workflows):
        next_action = f"请回答下方 {len(questions) + sum(flow['pending_questions'] for flow in workflows)} 个问题；答案提交后等待 Agent 读取并核验"
        if questions and not workflow_questions and not any(q.get('blocks_task', True) for q in questions):
            next_action += '；仅受影响用例等待，Agent 继续独立工作'
    elif any(internal_question(q.get('missing')) and q['status'] != 'acknowledged' for q in state.get('questions', [])):
        next_action = '内部工具参数由 Agent 查询配置并修正，无需用户补充。'
    elif any(q['status'] == 'answered' for q in actionable):
        next_action = '答案已提交，等待 Agent 读取并核验'
        if not any(q.get('blocks_task', True) and q['status'] != 'resolved' for q in actionable):
            next_action += '；Agent 继续独立工作'
    target = state.get('target') or {}
    environment = state.get('environment') or ''
    if target.get('app_id'):
        from mino_nexus.models.project import App
        app = db.get(App, target['app_id'])
        environment = ' · '.join([app.name if app else target['app_id'], target['platform'], target['environment']])
    if (declared and phase and phase not in declared
            and state['status'] not in {'completed', 'failed', 'cancelled'}):
        # The declared plan is authoritative once design stages are filtered.
        # A stale phase declaration (e.g. analysis for a rerun) must not show a
        # step the plan and admission gate do not contain.
        progress = state.get('activity_progress') or {}
        phase = next((step for step in declared if progress.get(step) in {'running', 'failed'}), '')
        if not phase:
            phase = next((step for step in declared if progress.get(step, 'pending') != 'completed'), declared[0])
        action = ''
        phase_source = ''
    initial = intent == 'execute_only' and not phase and state['status'] not in {'completed', 'failed', 'cancelled'}
    if initial:
        phase_source = ''
        phase = (declared or derived or ['preparation'])[0]
        action = action or '任务已登记，尚未收到正式执行回执'
        next_action = next_action or '核对已锁定工作流与首条用例的执行绑定；不能派单时报告具体缺口'
    if declared:
        graph = state.get('activity_dependencies')
        activities = [{'phase': step, 'label': LABELS[step],
                       'status': state.get('activity_progress', {}).get(step, 'pending'),
                       'depends_on': [dep for dep in (graph.get(step, []) if graph is not None
                           else [declared[i - 1]] if i else []) if dep in declared]}
                      for i, step in enumerate(declared)]
    elif derived is not None:
        activities = [{'phase': step, 'label': LABELS[step],
                       'status': state.get('activity_progress', {}).get(step, 'pending'), 'derived': True}
                      for step in derived]
    else:
        activities = []
    for activity in activities:
        activity['status_source'] = 'activity_event' if activity['status'] != 'pending' else ''
        if (activity['phase'] == phase and activity['status'] == 'pending' and phase_source
                and state['status'] not in {'completed', 'failed', 'cancelled'}):
            # An observed start is not a completed dependency or a ledger transition.
            activity.update(status='running', status_source=phase_source)
    return {'activities': activities,
            'phase_source': phase_source,
            'target': target, 'phase': phase, 'phase_label': (LABELS[phase] + '（待开始）' if initial and not active
                else LABELS.get(phase, '阶段尚未上报')),
            'action': action or '尚未收到业务进度上报', 'next_action': next_action or '下一步尚未上报',
            'scope': state.get('scope') or (workflows[0]['scope'] if workflows else state['title']),
            'environment': environment or '环境尚未上报',
            'workflows': workflows, 'related_workflows': related_workflows, 'execution': execution}
