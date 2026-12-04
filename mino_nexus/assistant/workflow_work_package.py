"""First-case context from the locked source and existing project quality data."""

from copy import deepcopy
from json import dumps

from mino_nexus.contract.quality import digest, now
from mino_nexus.contract.testing_plan import SHA, target_key
from mino_nexus.knowledge.quality_memory import applicable, rows_at
from mino_nexus.models.knowledge_revision import KnowledgeRevision
from mino_nexus.models.project_requirement import ProjectRequirement
from mino_nexus.models.quality_context import QualityContext
from mino_nexus.platform.quality_access import project_actor


def _bytes(value):
    return len(dumps(value, ensure_ascii=False).encode('utf-8'))


def _reference(row, *, state):
    value = row.snapshot
    refs = value.get('source_refs') or value.get('sources') or []
    return {'revision_id': row.id, 'kind': row.kind, 'title': str(value.get('title') or '')[:240],
            'content': str(value.get('content') or '')[:800], 'classification': state,
            'valid_until': value.get('valid_until', ''),
            'references': [{k: (r[k][:240] if isinstance(r[k], str) else r[k])
                            for k in ('kind', 'revision_id', 'session_id', 'task_id', 'seq', 'reference',
                                               'commit', 'path', 'verification') if k in r} for r in refs[:4]]}


def build(state, view, *, source, db, args, workflow_summary=None):
    step = view['next_action']
    unit = step.get('case_id')
    output = {'standards': deepcopy(state.get('standards', {})), 'execution_policy': deepcopy(state.get('execution_policy', {})), 'workflow_id': view['workflow_id'], 'case_order': view['case_order'],
              'revision': view['revision'], 'source_read_id': view['source_read_id'],
              **{k: deepcopy(view[k]) for k in ('recovery', 'required_action', 'execution_state',
                                               'rerun_case_ids', 'rerun_request_id', 'selected', 'pending') if k in view},
              'next_action': step, 'writeback_candidates': view.get('writeback_candidates', [])}
    if not unit:
        return {**output, 'gaps': [step['reason_code']] if step.get('reason_code') else []}
    project_id = state['project_id']
    actor = project_actor(db, project_id)
    from mino_nexus.models.project_script_repo import ProjectScriptRepo
    repository = db.get(ProjectScriptRepo, project_id)
    target = step['target']
    original = source['case_sources'][unit]
    plan = state.get('verification_plans', {}).get(unit)
    reuse = ((state.get('reuse_plan') or {}).get('envs') or {}).get(target['environment'], {})
    req = db.query(ProjectRequirement).filter_by(project_id=project_id,
          requirement_id=state.get('requirement_id', '')).first()
    requested = args.get('quality_context_id') or ''
    parts = [p for p in (state.get('testing_plan') or {}).get('parts', []) if target_key(p['target']) == target_key(target)
             and any(row['case_id'] == unit for row in p['rows'])]
    part_id = step.get('part_id')
    if not requested:
        context_ids = {p['quality_context_id'] for p in parts
                       if p.get('quality_context_id') and (not part_id or p['part_id'] == part_id)}
        if len(context_ids) == 1:
            requested = context_ids.pop()
    context = db.get(QualityContext, requested) if requested else None
    if requested and (not context or context.project_id != project_id or not req or context.requirement_uid != req.uid
                      or context.manifest.get('target') != target
                      or context.manifest.get('mode') not in {'design', 'convert_existing'}):
        raise ValueError('work_package_context_scope_mismatch')
    options = dict(feature_id=req.feature_id if req else '', requirement_uid=req.uid if req else '',
                   app_id=target['app_id'], platform=target['platform'], env=target['environment'],
                   build=target['build'], baseline_id=context.baseline_id if context else '')
    timestamp = now()
    effective = {r.knowledge_id: r for r in rows_at(db, project_id, timestamp, effective=True)}
    if context:
        ids = [i['revision_id'] for key in ('rules', 'memories') for i in context.sections.get(key, [])
               if i.get('revision_id')]
        pinned = db.query(KnowledgeRevision).filter(KnowledgeRevision.project_id == project_id,
                                                    KnowledgeRevision.id.in_(ids)).all() if ids else []
    else:
        pinned = list(effective.values())
    facts = []
    facts_bytes = 0
    facts_truncated = False
    for row in sorted(pinned, key=lambda r: (not bool(r.requirement_uid), r.kind, r.id)):
        if row.kind not in {'observation', 'fixture', 'implementation', 'business_rule', 'correction', 'strategy'}:
            continue
        current = effective.get(row.knowledge_id)
        case_ids = (row.snapshot.get('binding') or {}).get('case_ids') or []
        if current and current.id == row.id and (not case_ids or unit in case_ids) and applicable(row, **options, at=timestamp):
            fact = _reference(row, state='approved_scoped_memory')
        elif context:
            fact = _reference(row, state='stale_or_out_of_scope')
        else:
            continue
        size = _bytes(fact)
        if len(facts) == 12 or facts_bytes + size > 12000:
            facts_truncated = True
            break
        facts.append(fact)
        facts_bytes += size
    gaps = [step['reason_code']] if step.get('reason_code') else []
    if facts_truncated:
        gaps.append('project_facts_preview_truncated')
    if not plan and 'verification_plan_required' not in gaps:
        gaps.append('verification_plan_required')
    if not target['build']:
        gaps.append('target_build_unverified')
    web_gaps = ('current_login_unverified', 'current_role_unverified', 'current_entry_unverified',
                'current_test_data_unverified')
    if target['platform'] == 'web':
        gaps.extend(web_gaps)
    from mino_nexus.models.nav_case_page_ref import NavCasePageRef
    from mino_nexus.models.nav_page_entry import NavPageEntry, NavPageEntryEvidence
    case_pages = db.query(NavCasePageRef.page_state_id).filter_by(
        project_id=project_id, app_id=target['app_id'], case_id=unit).filter(NavCasePageRef.page_state_id != '')
    entries = db.query(NavPageEntry).filter_by(project_id=project_id, app_id=target['app_id'],
        platform=target['platform']).filter(NavPageEntry.target_state_id.in_(case_pages)).order_by(
            NavPageEntry.last_success_at.desc(), NavPageEntry.entry_id).limit(8).all()
    navigation = [{'entry_id': e.entry_id, 'target': e.target_label[:128], 'build': e.build_scope,
                   'last_success_at': e.last_success_at, 'last_fail_at': e.last_fail_at,
                   'classification': ('historically_observed_not_current_environment'
                       if e.status == 'active' and e.success_count and not e.conflict and e.last_success_at >= e.last_fail_at
                       and target['build'] and e.build_scope == target['build']
                       else 'unverified_or_stale')} for e in entries]
    entry_ids = [row['entry_id'] for row in navigation]
    if entry_ids:
        refs = db.query(NavPageEntryEvidence).filter_by(app_id=target['app_id']).filter(
            NavPageEntryEvidence.entry_id.in_(entry_ids)).order_by(
                NavPageEntryEvidence.created_at.desc(), NavPageEntryEvidence.id.desc()).limit(24).all()
        by_entry = {item['entry_id']: item for item in navigation}
        for ref in refs:
            sources = by_entry[ref.entry_id].setdefault('references', [])
            if len(sources) < 3:
                sources.append({'kind': ref.source_kind, 'ref': ref.source_ref[:240]})
    # Preserve the exact source and plan identities even when a tool budget omits their content.
    source_bytes = _bytes(original['text'])
    authored = {'text_hash': original['text_hash'], 'source_read_id': source['read_id'],
                'content_hash': source['content_hash'], 'source_ref': source['source']['reference'],
                'position': step.get('source_position', {}), 'complete': source_bytes <= 12000}
    if authored['complete']:
        authored['text'] = original['text']
    else:
        gaps.append('source_case_too_large_for_work_package')
    from mino_nexus.contract.workflow_results import target_matches
    if workflow_summary is None:
        from mino_nexus.contract.agent_workflow import summary
        workflow_summary = summary(state)
    evidence = [{k: r.get(k) for k in ('task_id', 'session_id', 'attempt_id', 'receipt_id', 'script_commit',
                                        'status', 'judged', 'evidence_bound', 'reason_code', 'script_repair_stale')}
                for r in workflow_summary.get('execution_receipts', {}).get(unit, []) if r.get('task_id')
                and target_matches(target, r.get('target') or {}, r.get('inputs_hash') or '')][:8]
    incremental = ((state.get('incremental_bindings') or {}).get(target['environment']) or {}).get(unit)
    if incremental:
        reuse = {**reuse, 'cases': {**reuse.get('cases', {}), unit: incremental['script_path']}, 'script_revision': incremental['script_revision']}
    script = (reuse.get('cases') or {}).get(unit)
    part_commits = {p['script_commit'] for p in parts}
    revision = step.get('revision') or reuse.get('script_revision') or (part_commits.pop() if len(part_commits) == 1 else '')
    reusable = [f['revision_id'] for f in facts if f['kind'] in {'implementation', 'fixture'}
                and f['classification'] == 'approved_scoped_memory']
    script_binding = ('missing' if not script else 'fixed' if SHA.fullmatch(revision)
                      and step.get('reason_code') not in {'workflow_reuse_plan_source_mismatch',
                          'workflow_reuse_plan_script_revision_mismatch'} else 'unresolved')
    verification = {'plan_hash': digest(plan), 'plan': deepcopy(plan)} if plan else None
    if verification and _bytes(plan) > 10000:
        verification.pop('plan')
        gaps.append('verification_plan_too_large_for_work_package')
    calibrations = [c for c in workflow_summary.get('calibrations', []) if unit in c.get('affected_units', [])
                    and all(c.get('scope', {}).get(k) == target.get(k) for k in ('app_id', 'platform', 'environment', 'surface', 'build'))]
    from mino_nexus.assistant.workflow_calibration_reuse import candidates
    historical = candidates(db, state, actor, unit=unit, target=target)
    return {**output, 'historical_calibrations': historical, 'calibrations': calibrations[:8], 'calibrations_complete': len(calibrations) <= 8,
            'calibration_reuse': 'diagnostic_only_verify_current_conditions_no_auto_skip',
            'project_id': project_id, 'case_id': unit, 'target': target, 'source_case': authored,
            'verification': verification, 'quality_context_id': requested,
            'facts': facts, 'evidence': evidence, 'navigation_entries': navigation, 'gaps': gaps,
            'resources': {'script_path': script, 'script_revision': revision,
                          'script_binding': script_binding,
                          'script_existence': 'unknown_not_inspected',
                          'repository': {'url': repository.url, 'branch': repository.branch,
                                         'classification': 'configured_not_inspected'} if repository else None,
                          'reusable_memory_refs': reusable,
                          'partial_reuse_available': bool(reusable),
                          'declared_datasets': [{'part_id': p['part_id'], 'dataset_ref': p['dataset_ref'] if _bytes(p['dataset_ref']) <= 400 else '',
                                                 'dataset_ref_hash': digest(p['dataset_ref']),
                                                 'classification': 'sealed_manifest_reference_not_runtime_verified'}
                                                for p in parts[:8] if p.get('dataset_ref')],
                          'configured_fixtures': [{k: v for k, v in f.items() if k in {'app', 'fixture', 'resolved', 'layers'}}
                                                  for f in reuse.get('fixtures', [])[:12]],
                          'verification': 'configuration_only_not_current_session'}}


def add_current_resources(packet):
    if not packet.get('project_id') or not packet.get('target'):
        return packet
    from mino_nexus.resources import project_env, project_store, resource_view
    target = packet['target']
    if target['platform'] == 'web':
        try:
            settings = project_store.project_env(packet['project_id'])
            policy = project_env.matching_login_policy(settings, target['app_id']) or {}
            login = ((policy.get('secrets') or {}).get(target['environment']) or {}).get('login') or {}
            packet['resources']['login_configuration'] = {
                'classification': 'configuration_only_not_current_session',
                **{key: login[key] for key in ('kind', 'mode') if key in login}}
        except (KeyError, ValueError):
            packet['gaps'].append('login_configuration_unavailable')
    try:
        rows = resource_view.accounts(packet['project_id'], app_id=target['app_id'],
                                      env=target['environment'], state='free', limit=8)
    except (KeyError, ValueError):
        packet['gaps'].append('target_resource_inventory_unavailable')
        return packet
    available = sum(not row.get('locked') for row in rows['items'])
    packet['resources']['account_pool'] = {'available_in_preview': available, 'matching_total': rows['total'],
        'as_of': rows['as_of'], 'classification': 'availability_only_role_and_login_not_verified'}
    if not available:
        packet['gaps'].append('no_available_target_account_in_preview')
    return packet
