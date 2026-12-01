"""Freeze source, target, data and reviewed knowledge in the task admission."""
from copy import deepcopy

from mino_nexus.contract.quality import digest, now
from mino_nexus.core.database import session_scope
from mino_nexus.knowledge.quality_memory import applicable, rows_at, public
from mino_nexus.models.project_requirement import ProjectRequirement
from mino_nexus.models.quality_context import QualityContext
from mino_nexus.models.quality_baseline import QualityBaseline


def freeze_contracts(doc, *, case_sources=None):
    if doc.get('execution_kind') == 'debug':
        return
    with session_scope() as db:
        project = doc['project_id']
        pack_id = (doc.get('quality_binding') or {}).get('context_id', '')
        pack = db.get(QualityContext, pack_id) if pack_id else None
        if pack_id and (pack is None or pack.project_id != project):
            raise ValueError('quality_context_scope_mismatch')
        baseline_id = (doc.get('quality_binding') or {}).get('baseline_id', '')
        baseline = db.get(QualityBaseline, baseline_id) if baseline_id else None
        if baseline_id and (baseline is None or baseline.project_id != project):
            raise ValueError('quality_baseline_scope_mismatch')
        cutoff = now()
        approved = rows_at(db, project, cutoff, effective=True)
        for case in doc['cases']:
            if not case.get('script_path'):
                continue
            unit = str(case['case_id'])
            target = doc['device_targets'][case['sn']]
            build = str(doc.get('expected_build') or (doc.get('quality_binding') or {}).get('expected_target', {}).get('build') or '')
            identity = {'app_id': doc['app_id'], 'platform': case['platform'], 'environment': doc['env_profile'],
                        'surface': str(target.get('target_surface') or doc.get('env_surface') or ''),
                        'package': str(target.get('target_package') or doc.get('package') or ''), 'build': build, 'sn': case['sn']}
            if baseline:
                expected = (doc.get('quality_binding') or {}).get('expected_target') or {}
                if any(expected.get(k, '') != identity[k] for k in ('app_id', 'platform', 'environment', 'surface', 'build')) or baseline.manifest['script_commit'] != doc['revision']:
                    raise ValueError('quality_execution_target_mismatch')
            rid = str(case.get('requirement_id') or doc.get('requirement_id') or '')
            req = db.query(ProjectRequirement).filter_by(project_id=project, requirement_id=rid).one_or_none() if rid else None
            selected = [r for r in approved if applicable(r, feature_id=req.feature_id if req else '',
                requirement_uid=req.uid if req else '', app_id=doc['app_id'], platform=case['platform'],
                env=doc['env_profile'], build=build, baseline_id=baseline_id, at=cutoff)
                and (not (r.snapshot.get('binding') or {}).get('case_ids') or unit in r.snapshot['binding']['case_ids'])]
            memories = [public(r) for r in selected]
            if baseline:
                from mino_nexus.models.knowledge_revision import KnowledgeRevision
                rules = [db.get(KnowledgeRevision, r['revision_id']) for r in baseline.manifest['rules']
                         if any(all(t.get(k, '') == identity[k] for k in ('app_id', 'platform', 'environment', 'surface', 'build')) for t in r['targets'])]
                memories = [public(r) for r in rules if r] + [r for r in memories if r['kind'] != 'business_rule']
            if pack:
                if any(pack.manifest['target'].get(k, '') != identity[k] for k in ('app_id', 'platform', 'environment', 'surface', 'build')):
                    raise ValueError('quality_context_target_mismatch')
                packed = deepcopy(pack.sections['rules'] + pack.sections['memories'])
                critical = {r['revision_id'] for r in memories if r['kind'] in {'business_rule', 'correction'}}
                packed_critical = {r['revision_id'] for r in packed if r['kind'] in {'business_rule', 'correction'} and (not (r.get('binding') or {}).get('case_ids') or unit in r['binding']['case_ids'])}
                if critical != packed_critical:
                    raise ValueError('quality_context_refresh_required')
                memories = [r for r in packed if not (r.get('binding') or {}).get('case_ids') or unit in r['binding']['case_ids']]
            critical_memories = [r for r in memories if r['kind'] in {'business_rule', 'correction'}]
            if critical_memories:
                if not pack:
                    raise ValueError('quality_context_read_required')
                from mino_nexus.models.quality_context import QualityContextRead
                for item in critical_memories:
                    read = db.get(QualityContextRead, (doc['owner_user_id'], pack.id, item['revision_id']))
                    if not read or read.content_hash != item['content_hash'] or read.context_hash != pack.content_hash:
                        raise ValueError('quality_context_memory_not_read')
            source = (case_sources or {}).get(unit)
            if source is None:
                from mino_nexus.models.case import ProjectCase
                stored = db.query(ProjectCase).filter_by(project_id=project, case_id=unit).one_or_none()
                if stored is None:
                    raise ValueError('formal_case_source_snapshot_required')
                number = ((stored.extra or {}).get('source_binding') or {}).get('external_case_no') or unit
                text = {'case_id': number, 'preconditions': str(stored.precondition or '').strip(),
                        'steps': str(stored.steps_raw or '').strip(), 'expectations': str(stored.expected_raw or '').strip()}
                if not text['expectations']:
                    raise ValueError('formal_case_source_snapshot_required')
                source = {'text': text, 'text_hash': digest(text)}
            knowledge = {'as_of': cutoff, 'context_id': pack_id, 'context_hash': pack.content_hash if pack else digest(memories),
                         'status': 'checked', 'items': memories,
                         'required_refs': [r['revision_id'] for r in memories if r['kind'] in {'business_rule', 'correction'}]}
            binding = doc.get('workflow_binding') or {}
            plan = binding.get('verification_plans', {}).get(unit)
            if binding and not plan:
                raise ValueError('verification_plan_required')
            if plan:
                selected_refs = {r['revision_id'] for r in memories}
                mapped_refs = {ref for item in plan['items'] for ref in item['knowledge_refs']}
                if not set(knowledge['required_refs']) <= mapped_refs or not mapped_refs <= selected_refs:
                    raise ValueError('verification_plan_knowledge_missing')

            case['execution_contract'] = {'contract': 'case_execution.v1', 'workflow_id': binding.get('workflow_id', ''),
                'source_read_id': binding.get('source_read_id', ''), 'source_content_hash': binding.get('source_content_hash', ''),
                'source_text': deepcopy(source['text']), 'source_text_hash': source['text_hash'],
                'script_commit': doc['revision'], 'target': identity,
                'inputs_hash': digest(case.get('inputs') or {}), 'environment_hash': doc['environment_baseline_digest'], 'knowledge': knowledge}
            quality = doc.get('quality_binding') or {}
            if quality.get('baseline_id'):
                pinned = case['quality_case_revision']
                case['execution_contract']['quality'] = {
                    **{key: quality.get(key) or '' for key in ('baseline_id', 'baseline_hash', 'context_id', 'context_hash')},
                    'case_revision_id': pinned['revision_id'], 'case_content_hash': pinned['content_hash']}
            if plan:
                case['execution_contract']['verification_plan'] = deepcopy(plan)
            if doc.get('derived_from') and doc.get('client_request_id', '').startswith('wake-'):
                from mino_nexus.models.agent_workflow import AgentWorkflow
                from mino_nexus.models.run import AppRegressionRun
                workflow = db.get(AgentWorkflow, (doc['owner_user_id'], binding.get('workflow_id', '')))
                dependencies = [d for d in (workflow.state if workflow else {}).get('dependencies', [])
                    if d['original_task_id'] == doc['derived_from'] and d['unit'] == unit and d['status'] != 'resolved'
                    and d['inputs_hash'] == digest(case.get('inputs') or {})]
                original = db.get(AppRegressionRun, doc['derived_from'])
                if len(dependencies) != 1 or not original or original.owner_user_id != doc['owner_user_id']:
                    raise ValueError('execution_resume_dependency_required')
                dep = dependencies[0]
                matches = [c for c in original.payload.get('cases', []) if c['case_id'] == unit and c['sn'] == case['sn']
                           and c.get('execution_target_id') == dep['target_id']]
                if len(matches) != 1:
                    raise ValueError('execution_resume_original_target_required')
                old = matches[0]
                case['execution_contract']['resume_origin'] = {'task_id':doc['derived_from'], 'attempt_id':old.get('attempt_id', ''),
                    'node_id':old.get('record_node_id', ''), 'job_id':dep['original_job_id'], 'account_ref':dep['account_ref']}

            from mino_nexus.core.protocol import validate_case_execution_contract
            case['execution_contract'] = validate_case_execution_contract(case['execution_contract'])
            case['expected_build'] = build
            # Once coverage shards devices; per_device coverage declares each device a separate obligation.
            logical_target = {k: v for k, v in identity.items() if k != 'sn'}
            if doc.get('coverage') == 'per_device':
                logical_target['sn'] = case['sn']
            logical_target['inputs_hash'] = digest(case.get('inputs') or {})
            if case.get('matrix_variant_id'):
                logical_target['matrix_variant_id'] = case['matrix_variant_id']
            case['execution_target_id'] = digest(logical_target)


def environment_digest(doc, environment):
    return digest({'profile': doc['env_profile'], 'surface': doc.get('env_surface') or '',
        'targets': {sn: {key: t.get(key) for key in ('target_platform', 'target_surface', 'target_package')}
                    for sn, t in doc['device_targets'].items()},
        'package': doc.get('package') or '', 'environment': (environment.get('profiles') or {}).get(doc['env_profile']),
        'channels': environment.get('channels') or []})


def verify_environment(doc):
    from mino_nexus.resources import project_store as ps
    if environment_digest(doc, ps.project_env(doc['project_id'])) != doc.get('environment_baseline_digest'):
        raise ValueError('execution_environment_changed')
