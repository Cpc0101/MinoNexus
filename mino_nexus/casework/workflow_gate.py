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


def _business_admission(state, requested):
    from mino_nexus.contract.agent_workflow import _business_gap_units
    writes = state.get('native_writes', {})
    if any(r.get('case_id') in requested and r['status'] == 'unknown' and
           not any(v.get('reconciles_request_id') == request and v['status'] == 'verified' for v in writes.values())
           for request, r in writes.items()):
        raise RunScopeRejected('原外部写入结果未知，先只读核对原请求', reason_code='native_write_original_reconciliation_required')
    gaps = [g for g in state.get('business_gaps', {}).values() if g['status'] != 'resolved']
    pending = [g for g in gaps if requested.intersection(_business_gap_units(state, g))]
    if pending:
        raise RunScopeRejected('业务信息尚未核验：' + ', '.join(g['question_id'] for g in pending),
                               reason_code='workflow_business_answer_verification_required')
    policy = state.get('execution_policy') or {}
    if not state.get('testing_plan') and policy.get('blocked_policy') == 'strict_wait' and gaps:
        selected = (state.get('selection') or {}).get('case_ids') or state['expected_units']
        ordered = [u for u in state.get('source_order') or state['expected_units'] if u in selected]
        waiting = {u for g in gaps for u in _business_gap_units(state, g)}
        first = next((u for u in ordered if u in waiting), None)
        if first and any(ordered.index(u) > ordered.index(first) for u in requested if u in ordered):
            raise RunScopeRejected('strict_wait 要求先解决前序用例业务缺口', reason_code='workflow_strict_wait')


def require_run_scope(
    owner_user_id: str,
    workflow_id: str,
    *,
    project_id: str,
    targets: list[dict[str, Any]],
    environment: str = "",
    plan_part_id: str = "",
    revision: str = "",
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
        # The receipt is the only authoritative case list. A workflow may never
        # lock a subset of it: that is how pre "locked 31" while test had 80.
        canonical_units = sorted(str(unit) for unit in canonical.get("expected_units") or [])
        locked_sorted = sorted(locked)
        if not canonical_units or canonical_units != locked_sorted:
            canonical_set, locked_set = set(canonical_units), set(locked_sorted)
            missing = sorted(canonical_set - locked_set)
            extra = sorted(locked_set - canonical_set)
            raise RunScopeRejected(
                "workflow expected_units 与成功来源回执不一致："
                f"receipt={len(canonical_units)} locked={len(locked_sorted)}"
                + (f" missing={', '.join(missing[:10])}" if missing else "")
                + (f" extra={', '.join(extra[:10])}" if extra else ""),
                reason_code="workflow_scope_source_mismatch",
            )
        for source_project in (state.get("project_id"), canonical.get("project_id")):
            if source_project and str(source_project) != str(project_id or ""):
                raise RunScopeRejected("workflow 来源项目与本次执行应用不一致", reason_code="workflow_project_mismatch")
        if not state.get('target_matrix'):
            raise RunScopeRejected('workflow_target_matrix_required')
        case_first = (state.get('execution_policy') or {}).get('execution_strategy') == 'case_first'
        if not case_first and set(state.get('obligation_index', {})) != set(locked):
            raise RunScopeRejected('workflow_obligation_source_incomplete')
        selection = state.get('selection') if isinstance(state.get('selection'), dict) else {}
        selection_kind = selection.get('kind') if selection.get('kind') in {'full', 'smoke'} else 'full'
        selected = [str(unit) for unit in (selection.get('case_ids') or [])] if selection_kind == 'smoke' else list(locked)
        if not selected or not set(selected) <= set(locked):
            raise RunScopeRejected('workflow_selection_invalid')
        if state.get('testing_plan'):
            from mino_nexus.contract.testing_plan import part_for
            part = part_for(state, plan_part_id)
            if part['target']['environment'] != environment:
                raise RunScopeRejected('testing_plan_environment_mismatch')
            selected = sorted({r['case_id'] for r in part['rows']})
            if state.get('testing_control', {}).get('status', 'running') != 'running':
                raise RunScopeRejected('testing_plan_not_running')
        elif plan_part_id:
            raise RunScopeRejected('testing_plan_required')
        requested = {str(cid) for target in targets for cid in target.get("case_ids") or []}
        unknown = sorted(requested - set(selected))
        if unknown:
            raise RunScopeRejected(
                "本次用例不在 workflow selection 内：" + ", ".join(unknown),
                reason_code="case_not_in_selection_scope",
            )
        if not requested <= set(state.get('obligation_index', {})):
            raise RunScopeRejected('workflow_obligation_source_incomplete')
        _business_admission(state, requested)
        if not requested:
            raise RunScopeRejected('formal_case_ids_required')
        # A run is admitted only against a machine-generated reuse plan for its
        # environment. This catches scripts that exist but belong to a different
        # requirement, source revision, or selection before a device is touched.
        plan_record = state.get('reuse_plan') if isinstance(state.get('reuse_plan'), dict) else {}
        plans = plan_record.get('envs') if isinstance(plan_record.get('envs'), dict) else {}
        incremental = (state.get('incremental_bindings') or {}).get(environment, {})
        if case_first and incremental and not state.get('testing_plan'):
            if not requested <= set(incremental):
                raise RunScopeRejected('workflow_case_script_binding_missing')
            if any(incremental[u]['source_read_id'] != read_id or incremental[u]['source_content_hash'] != canonical['content_hash'] for u in requested):
                raise RunScopeRejected('workflow_reuse_plan_source_mismatch')
            if any(incremental[u]['script_revision'] != revision for u in requested):
                raise RunScopeRejected('workflow_reuse_plan_script_revision_mismatch')
            plans = {environment: {'scope': 'batch', 'script_revision': revision, 'requirement_id': state.get('requirement_id', ''),
                'cases': {u: incremental[u]['script_path'] for u in requested}, 'case_count': len(requested), 'selected': sorted(requested),
                'source': {'content_sha256': canonical['content_hash'], 'read_id': read_id, 'expected_units': list(locked)}}}
        if not plans:
            raise RunScopeRejected(
                'workflow_reuse_plan_required',
                reason_code='workflow_reuse_plan_required',
            )
        plan_env = str(environment or '').strip()
        if plan_env:
            candidate = plans.get(plan_env)
            if not isinstance(candidate, dict):
                raise RunScopeRejected(
                    f'workflow 复用计划缺少环境 {plan_env}',
                    reason_code='workflow_reuse_plan_env_mismatch',
                )
            candidates = [candidate]
        else:
            candidates = [plan for plan in plans.values() if isinstance(plan, dict)]
        content_hash = str(canonical.get('content_hash') or '')
        if not content_hash:
            raise RunScopeRejected('workflow_reuse_plan_source_mismatch', reason_code='workflow_reuse_plan_source_mismatch')
        for plan in candidates:
            if plan.get("script_revision") and plan["script_revision"] != revision:
                raise RunScopeRejected("workflow_reuse_plan_script_revision_mismatch",
                                       reason_code="workflow_reuse_plan_script_revision_mismatch")
            source = plan.get('source') if isinstance(plan.get('source'), dict) else {}
            if str(source.get('content_sha256') or '') != content_hash:
                raise RunScopeRejected(
                    'workflow 复用计划与当前用例源哈希不一致',
                    reason_code='workflow_reuse_plan_source_mismatch',
                )
            plan_read = str(source.get('read_id') or '')
            if plan_read and plan_read != read_id:
                raise RunScopeRejected(
                    'workflow 复用计划来自另一份来源回执',
                    reason_code='workflow_reuse_plan_source_mismatch',
                )
            plan_units = source.get('expected_units')
            if isinstance(plan_units, list) and plan_units:
                if set(map(str, plan_units)) != set(locked):
                    raise RunScopeRejected(
                        'workflow 复用计划锁定的 expected_units 与当前来源不一致',
                        reason_code='workflow_reuse_plan_source_mismatch',
                    )
            batch = plan.get('scope') == 'batch' and not state.get('testing_plan') and (selection_kind == 'full' or case_first and bool(incremental))
            if batch and (not plan_env or not plan.get('script_revision') or plan_read != read_id
                          or not isinstance(plan_units, list) or set(plan_units) != set(locked)):
                raise RunScopeRejected('workflow_batch_reuse_binding_incomplete')
            if not batch and plan.get('scope') != ('environment' if state.get('testing_plan') else selection_kind):
                raise RunScopeRejected(
                    'workflow 复用计划与本次 selection 范围不一致',
                    reason_code='workflow_reuse_plan_scope_mismatch',
                )
            planned = set((plan.get('cases') or {}).keys()) if isinstance(plan.get('cases'), dict) else set()
            if state.get('testing_plan'):
                env_selected = {cid for t in state['target_matrix'] if t['environment'] == plan.get('env') for cid in t['case_ids']}
                if planned != env_selected:
                    raise RunScopeRejected('workflow_environment_reuse_scope_mismatch')
            if not batch and not set(selected) <= planned:
                raise RunScopeRejected(
                    'workflow 复用计划未覆盖 selected_units',
                    reason_code='workflow_reuse_plan_incomplete',
                )
            if not requested <= planned:
                raise RunScopeRejected(
                    'workflow 复用计划未覆盖本次派单用例',
                    reason_code='workflow_reuse_plan_incomplete',
                )
        if not requested <= set(state.get('verification_plans', {})):
            raise RunScopeRejected('verification_plan_required')
        return {
            'verification_plans': {unit: state['verification_plans'][unit] for unit in requested},
            "workflow_id": workflow_id,
            **({'plan_part_id': plan_part_id, 'plan_hash': state['testing_plan']['plan_hash']} if state.get('testing_plan') else {}),
            "source_read_id": read_id,
            "expected_units": locked,
            "selected_units": sorted(selected),
            "selection_kind": selection_kind,
            "requested_units": sorted(requested),
            "reuse_plan_env": plan_env,
            "source_content_hash": content_hash,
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
    selection = state.get('selection') if isinstance(state.get('selection'), dict) else {}
    selected = [str(unit) for unit in (selection.get('case_ids') or [])] if selection.get('kind') == 'smoke' else list(state['expected_units'])
    if not selected or not set(selected) <= set(state['expected_units']):
        raise RunScopeRejected('workflow_selection_invalid')
    plan_admission = {}
    if state.get('testing_plan'):
        from mino_nexus.contract.testing_plan import admission, part_for
        if binding.get('plan_hash') != state['testing_plan']['plan_hash']:
            raise RunScopeRejected('testing_plan_changed')
        from mino_nexus.contract.testing_plan import sync_receipts
        from mino_nexus.models.run import AppRegressionRun
        task_rows = {tid: db.get(AppRegressionRun, tid) for tid in state.get('task_contexts', {})}
        sync_receipts(state, {tid: r.payload for tid, r in task_rows.items() if r and r.owner_user_id == owner_user_id}, owner_user_id)
        plan_admission = admission(state, task)
        selected = sorted({r['case_id'] for r in part_for(state, plan_admission['plan_part_id'])['rows']})
    executions = []
    for case in task['cases']:
        if case['case_id'] not in selected:
            raise RunScopeRejected('case_not_in_selection_scope')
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
    _business_admission(state, {e['unit'] for e in executions})
    if not state.get('testing_plan') and (state.get('execution_policy') or {}).get('execution_strategy') == 'case_first':
        for execution in executions:
            binding = ((state.get('incremental_bindings') or {}).get(execution['target']['environment']) or {}).get(execution['unit'])
            if binding and (binding['script_revision'] != execution['script_commit'] or binding['source_read_id'] != state['source_read_id']):
                raise RunScopeRejected('workflow_case_script_binding_changed')
    admitted = {execution['unit'] for execution in executions}
    if admitted != set(selected):
        state.setdefault('partial_batches', {})[task_id] = {
            'admitted': sorted(admitted), 'missing': sorted(set(selected) - admitted),
            'selected': len(selected), 'admitted_count': len(admitted),
            'started_at': task['started_at'],
        }
    contexts[task_id] = {**plan_admission, 'sequence': max((c.get('sequence', 0) for c in contexts.values()), default=0) + 1,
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
