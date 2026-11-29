"""正式脚本执行必须绑定已经锁定来源的 Agent workflow。

技能层的提示可以被跳过；这里把“来源回执 → expected_units → 本次 case_ids”
做成服务端硬门禁，任何带 script_targets 的正式执行都不能绕开。
"""
from __future__ import annotations

from typing import Any


class RunScopeRejected(ValueError):
    reason_code = "formal_run_requires_workflow_binding"

    def __init__(self, message: str, *, reason_code: str = ""):
        self.reason_code = reason_code or self.reason_code
        super().__init__(message)


def require_run_scope(
    owner_user_id: str,
    workflow_id: str,
    *,
    project_id: str,
    targets: list[dict[str, Any]],
) -> dict[str, Any]:
    workflow_id = str(workflow_id or "").strip()
    if not workflow_id:
        raise RunScopeRejected(
            "正式脚本执行必须绑定 workflow_id；先 case_source_list → case_source_read → "
            "agent_workflow_init 锁定 expected_units，再用 agent_workflow_get 的 workflow_id 开跑",
            reason_code="formal_run_requires_workflow_binding",
        )
    from mino_nexus.casework.case_sources import resolve_successful_read
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.agent_workflow import AgentWorkflow

    with session_scope() as db:
        row = db.get(AgentWorkflow, (owner_user_id, workflow_id))
        if row is None:
            raise RunScopeRejected("workflow 不存在或不属于当前用户", reason_code="workflow_not_found")
        state = row.state or {}
        locked = [str(unit) for unit in state.get("expected_units") or []]
        if not locked:
            raise RunScopeRejected("workflow 没有锁定 expected_units", reason_code="workflow_scope_unlocked")
        read_id = str(state.get("source_read_id") or "")
        if not read_id:
            raise RunScopeRejected("workflow 没有成功的 case_source_read 回执", reason_code="workflow_source_unverified")
        try:
            canonical = resolve_successful_read(read_id, owner_user_id, db=db)
        except ValueError as exc:
            raise RunScopeRejected(
                f"workflow 来源回执已失效：{exc}", reason_code="workflow_source_unverified"
            ) from exc
        for source_project in (state.get("project_id"), canonical.get("project_id")):
            if source_project and str(source_project) != str(project_id or ""):
                raise RunScopeRejected("workflow 来源项目与本次执行应用不一致", reason_code="workflow_project_mismatch")
        if not state.get('target_matrix'):
            raise RunScopeRejected('workflow_target_matrix_required')
        if set(state.get('obligation_index', {})) != set(locked):
            raise RunScopeRejected('workflow_obligation_source_incomplete')
        requested = {str(cid) for target in targets for cid in target.get("case_ids") or []}
        unknown = sorted(requested - set(locked))
        if unknown:
            raise RunScopeRejected(
                "本次用例不在 workflow expected_units 内：" + ", ".join(unknown),
                reason_code="case_not_in_workflow_scope",
            )
        if not requested:
            raise RunScopeRejected('formal_case_ids_required')
        if not requested <= set(state.get('verification_plans', {})):
            raise RunScopeRejected('verification_plan_required')
        return {
            'verification_plans': {unit: state['verification_plans'][unit] for unit in requested},
            "workflow_id": workflow_id,
            "source_read_id": read_id,
            "expected_units": locked,
            "requested_units": sorted(requested),
            "source_content_hash": canonical["content_hash"],
            "case_sources": canonical.get("case_sources", {}),
        }


def register_task(owner_user_id, task, *, db=None):
    """Persist immutable target admissions; no execution results are inferred here."""
    from copy import deepcopy
    from mino_nexus.contract.quality import digest, bounded
    from sqlalchemy import text
    from mino_nexus.core.database import session_scope
    from mino_nexus.models.agent_workflow import AgentWorkflow
    binding = task.get('workflow_binding') or {}
    if not binding:
        return
    if db is None:
        with session_scope() as transaction:
            transaction.execute(text('BEGIN IMMEDIATE'))
            return register_task(owner_user_id, task, db=transaction)
    row = db.get(AgentWorkflow, (owner_user_id, binding['workflow_id']))
    if row is None:
        raise RunScopeRejected('workflow_not_found')
    state = deepcopy(row.state)
    if (binding.get('source_read_id') != state.get('source_read_id') or
            binding.get('source_content_hash') != (state.get('source') or {}).get('content_hash')):
        raise RunScopeRejected('workflow_source_changed')
    if task.get('project_id') != state.get('project_id') or task.get('owner_user_id') != owner_user_id:
        raise RunScopeRejected('workflow_admission_scope_mismatch')
    if not state.get('target_matrix'):
        raise RunScopeRejected('workflow_target_matrix_required')
    executions = []
    for case in task['cases']:
        if case['case_id'] not in state['expected_units']:
            raise RunScopeRejected('case_not_in_workflow_scope')
        contract = case['execution_contract']
        if contract.get('verification_plan') != state.get('verification_plans', {}).get(case['case_id']) or not contract.get('verification_plan'):
            raise RunScopeRejected('verification_plan_admission_mismatch')
        declared = [t for t in state.get('target_matrix', []) if case['case_id'] in t['case_ids']]
        from mino_nexus.contract.workflow_results import target_matches
        if not declared or not any(target_matches(target, contract['target'], contract['inputs_hash']) for target in declared):
            raise RunScopeRejected('workflow_target_scope_mismatch')
        executions.append({'unit': case['case_id'], 'sn': case['sn'], 'target_id': case['execution_target_id'],
                           'target': contract['target'], 'inputs_hash': contract['inputs_hash'], 'contract_hash': digest(contract), 'script_commit': contract['script_commit']})
    contexts = state.setdefault('task_contexts', {})
    task_id = task['run_id']
    if task_id in contexts:
        if contexts[task_id]['executions'] != executions:
            raise RunScopeRejected('workflow_admission_conflict')
        return
    contexts[task_id] = {'sequence': max((c.get('sequence', 0) for c in contexts.values()), default=0) + 1,
                        'executions': executions, 'revision': task['revision'], 'app_id': task['app_id'],
                        'env_profile': task['env_profile'], 'admitted_at': task['started_at']}
    for execution in executions:
        rows = state.setdefault('execution_receipts', {}).setdefault(execution['unit'], [])
        rows[:] = [r for r in rows if r.get('target_id') != execution['target_id']]
        rows.append({'unit': execution['unit'], 'target_id': execution['target_id'], 'task_id': task_id,
                     'target': execution['target'], 'inputs_hash': execution['inputs_hash'], 'status': 'pending', 'disposition': 'unconfirmed',
                     'admitted_at': task['started_at'], 'executed': False, 'judged': False})
        state.setdefault('observed_dispositions', {})[execution['unit']] = 'unconfirmed'
    bounded(state, maximum=64_000_000)
    state['delivery_status'] = 'in_progress'
    row.state, row.revision = state, row.revision + 1
    from mino_nexus.contract.quality import now
    row.updated_at = now()
