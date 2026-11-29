"""Frozen authoring context and baseline impact; no LLM or device execution."""
from copy import deepcopy
import json
from sqlalchemy import text
from mino_nexus.contract.quality import bounded, digest, now
from mino_nexus.core.database import session_scope
from mino_nexus.core.ids import prefixed
from mino_nexus.models.document_revision import DocumentRevision
from mino_nexus.models.requirement_document import RequirementDocument
from mino_nexus.models.requirement_revision import RequirementRevision
from mino_nexus.models.case_source import CaseSource, CaseSourceRow
from mino_nexus.models.case import ProjectCase
from mino_nexus.models.case_revision import CaseRevision, capture_case_revision
from mino_nexus.models.knowledge_revision import KnowledgeRevision
from mino_nexus.models.baseline_case import BaselineCase
from mino_nexus.models.quality_context import QualityContext
from mino_nexus.platform.quality_access import project_actor, validate_apps
from mino_nexus.resources.requirement_store import get as requirement_get
from mino_nexus.knowledge.quality_memory import applicable, rows_at, public as memory_public, validate_binding
from mino_nexus.knowledge.doc_store import _overlap_score
from mino_nexus.knowledge.document_versions import pin_rule_sources
from mino_nexus.casework.quality_baselines import get as baseline_get


def _manifest(row):
    return {**deepcopy(row.manifest), 'id': row.id, 'content_hash': row.content_hash,
        'baseline_id': row.baseline_id, 'created_at': row.created_at}


def build(project_id, requirement_id, body):
    request_hash = digest({'requirement_id': requirement_id, 'body': body.model_dump()})
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        previous = db.query(QualityContext).filter_by(project_id=project_id, request_id=body.request_id).first()
        if previous:
            if previous.request_hash != request_hash:
                raise ValueError('context_request_conflict')
            return _manifest(previous)
        req = requirement_get(db, project_id, requirement_id)
        validate_apps(db, project_id, [body.app_id] if body.app_id else [])
        baseline = baseline_get(db, project_id, body.baseline_id) if body.baseline_id else None
        if baseline and baseline.requirement_uid != req.uid:
            raise ValueError('context_baseline_scope_invalid')
        requirement_revision = db.get(RequirementRevision, baseline.manifest['requirement_revision_id']) if baseline else db.query(
            RequirementRevision).filter_by(requirement_uid=req.uid, revision=req.revision).one()
        requirement = requirement_revision.snapshot
        feature_id = baseline.feature_id if baseline else req.feature_id
        at = now()
        if requirement['app_ids'] and body.app_id and body.app_id not in requirement['app_ids']:
            raise ValueError('context_app_scope_invalid')
        target = {'app_id': body.app_id, 'platform': body.platform,
            'environment': body.environment, 'surface': body.surface, 'build': body.build}
        if baseline and not any(all(t.get(k, '') == v for k, v in target.items()) for t in baseline.manifest['targets']):
            raise ValueError('context_target_scope_invalid')
        revisions = rows_at(db, project_id, at, effective=True)
        memory = [r for r in revisions if applicable(r, feature_id=feature_id, requirement_uid=req.uid,
            app_id=body.app_id, platform=body.platform, env=body.environment, build=body.build,
            baseline_id=body.baseline_id, at=at, include_rules=False)]
        if body.query:
            memory.sort(key=lambda r: _overlap_score(body.query, r.snapshot['title']+' '+r.snapshot['content']), reverse=True)
        corrections = [r for r in memory if r.kind == 'correction']
        memory = corrections + [r for r in memory if r.kind != 'correction'][:body.memory_limit]
        retired_cases = []
        if baseline:
            rules = [db.get(KnowledgeRevision, r['revision_id']) for r in baseline.manifest['rules']
                if any(all(t.get(k, '') == v for k, v in target.items()) for t in r['targets'])]
            documents = [deepcopy(d) for d in baseline.manifest['documents']
                if not d['app_ids'] or body.app_id in d['app_ids']]
            cases = [r for _, r in db.query(BaselineCase, CaseRevision).join(CaseRevision,
                CaseRevision.id == BaselineCase.revision_id).filter(BaselineCase.baseline_id == baseline.id)]
        else:
            rules = [r for r in revisions if r.kind == 'business_rule' and applicable(r,
                feature_id=feature_id, requirement_uid=req.uid, app_id=body.app_id,
                platform=body.platform, env=body.environment, build=body.build, at=at)]
            documents = []
            for link in db.query(RequirementDocument).filter_by(requirement_uid=req.uid, state='active'):
                if link.app_ids and body.app_id not in link.app_ids:
                    continue
                revision = db.get(DocumentRevision, link.revision_id)
                documents.append({'revision_id': revision.id, 'document_id': revision.document_id,
                    'title': revision.title, 'role': link.role, 'app_ids': link.app_ids,
                    'content_hash': revision.content_hash, 'completeness': revision.completeness,
                    'relation': link.relation})
            cases = []
            retired = {cid for (cid,) in db.query(CaseSourceRow.case_id).join(CaseSource,
                CaseSource.source_id == CaseSourceRow.source_id).filter(CaseSource.project_id == project_id,
                    CaseSourceRow.retired_candidate == 1, CaseSourceRow.detached == 0)}
            for case in db.query(ProjectCase).filter_by(project_id=project_id, requirement_id=requirement_id):
                if case.platform and body.platform and case.platform != body.platform:
                    continue
                if (case.extra or {}).get('app_id') and (case.extra or {})['app_id'] != body.app_id:
                    continue
                if case.case_id in retired:
                    retired_cases.append(case.case_id)
                    continue
                if (case.extra or {}).get('lifecycle', 'active') != 'active':
                    continue
                cases.append(capture_case_revision(db, case))
            db.flush()
        cases = [r for r in cases if (not r.snapshot.get('platform') or not body.platform or
            r.snapshot['platform'] == body.platform) and (not r.snapshot.get('app_id') or
            r.snapshot['app_id'] == body.app_id)]
        if not baseline:
            pin_rule_sources(db, project_id, documents, [{'revision_id': r.id, 'targets': [target]} for r in rules])
        issues = [{'kind': 'source_retirement_unresolved', 'case_id': cid} for cid in retired_cases]
        missing_target = [key for key in ('app_id', 'platform', 'environment', 'build') if not target[key]]
        if missing_target:
            issues.append({'kind': 'target_incomplete', 'fields': missing_target})
        if not documents:
            issues.append({'kind': 'documents_missing'})
        for doc in documents:
            if doc['completeness'] != 'complete':
                issues.append({'kind': 'document_incomplete', 'revision_id': doc['revision_id']})
            if doc.get('relation') == 'conflicts':
                issues.append({'kind': 'document_conflict', 'revision_id': doc['revision_id']})
        unresolved_legacy = requirement.get('legacy_documents') or []
        urls = {db.get(DocumentRevision, d['revision_id']).source_url for d in documents}
        for reference in unresolved_legacy:
            if reference['url'] not in urls and (not body.app_id or reference['app_id'] == body.app_id):
                issues.append({'kind': 'legacy_reference_not_read', **reference})
        sections = bounded({'rules': [memory_public(r) for r in rules], 'documents': documents,
            'cases': [{'case_id': r.case_id, 'revision_id': r.id, 'revision': r.revision,
                       'content_hash': r.content_hash, 'snapshot': r.snapshot} for r in cases],
            'memories': [memory_public(r) for r in memory], 'issues': issues})
        manifest = {'requirement_id': requirement['id'], 'requirement_revision': requirement_revision.revision,
            'requirement_revision_id': requirement_revision.id, 'requirement_snapshot': deepcopy(requirement),
            'knowledge_as_of': at, 'feature_id': feature_id, 'target': target, 'mode': body.mode,
            'query': body.query, 'section_counts': {k: len(v) for k, v in sections.items()},
            'ready_for_generation': not issues, 'test_result': 'not_executed',
            'rules_policy': 'all_applicable_rules_no_semantic_top_k',
            'memory_total_applicable': sum(1 for r in revisions if applicable(r, feature_id=feature_id,
                requirement_uid=req.uid, app_id=body.app_id, platform=body.platform, env=body.environment,
                build=body.build, baseline_id=body.baseline_id, at=at, include_rules=False)),
            'memory_selection_limit': body.memory_limit}
        row = QualityContext(id=prefixed('context'), project_id=project_id,
            baseline_id=body.baseline_id, requirement_uid=req.uid, request_id=body.request_id,
            request_hash=request_hash, content_hash=digest({'manifest': manifest, 'sections': sections}),
            manifest=manifest, sections=sections, created_by=actor, created_at=now())
        db.add(row)
        return _manifest(row)


def detail(project_id, context_id, *, section='', offset=0, limit=20):
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('context_page_invalid')
        row = db.get(QualityContext, context_id)
        if row is None or row.project_id != project_id:
            raise ValueError('context_missing')
        result = _manifest(row)
        if section:
            if section not in row.sections:
                raise ValueError('context_section_invalid')
            values = row.sections[section]
            if 'requirement_snapshot' in result:
                result.pop('requirement_snapshot')
                result['manifest_omitted'] = ['requirement_snapshot']
            selected = values[offset:offset+limit]
            while selected and len(json.dumps({**result, 'items':selected}, ensure_ascii=False).encode()) > 220000:
                selected = selected[:-1]
            if not selected and offset < len(values):
                raise ValueError('quality_context_item_too_large')
            actual_limit = len(selected)
            from mino_nexus.models.quality_context import QualityContextRead
            for item in selected if section in {'rules', 'memories'} else []:
                key = (actor, context_id, item['revision_id'])
                read = db.get(QualityContextRead, key)
                if read is None:
                    read = QualityContextRead(owner_user_id=actor, context_id=context_id, revision_id=item['revision_id'])
                    db.add(read)
                read.content_hash, read.context_hash, read.read_at = item['content_hash'], row.content_hash, now()
            result.update(section=section, items=selected, total=len(values), offset=offset, limit=actual_limit,
                next_offset=offset+actual_limit, complete=offset+actual_limit >= len(values))
        return result


def _diff(before, after):
    changes = []
    for key in sorted(set(before) | set(after)):
        left, right = before.get(key), after.get(key)
        if left is None or right is None or digest(left) != digest(right):
            changes.append({'id': key, 'change': 'added' if left is None else 'removed' if right is None else 'modified',
                            'before': left, 'after': right})
    return changes


def impact(project_id, body):
    with session_scope() as db:
        project_actor(db, project_id)
        before, after = baseline_get(db, project_id, body.before_id), baseline_get(db, project_id, body.after_id)
        if before.requirement_uid != after.requirement_uid and (not before.feature_id or before.feature_id != after.feature_id):
            raise ValueError('impact_scope_mismatch')
        document_changes = _diff({f"{r['document_id']}:{r['role']}:{r['revision_id'] if r.get('normative_source') else ''}": r for r in before.manifest['documents']},
            {f"{r['document_id']}:{r['role']}:{r['revision_id'] if r.get('normative_source') else ''}": r for r in after.manifest['documents']})
        rule_changes = _diff({r['id']: r for r in before.manifest['rules']}, {r['id']: r for r in after.manifest['rules']})
        left_cases = {r.case_id: {'revision_id': r.revision_id, 'rule_ids': r.rule_ids}
            for r in db.query(BaselineCase).filter_by(baseline_id=before.id)}
        right_cases = {r.case_id: {'revision_id': r.revision_id, 'rule_ids': r.rule_ids}
            for r in db.query(BaselineCase).filter_by(baseline_id=after.id)}
        case_changes = _diff(left_cases, right_cases)
        affected_rules = {r['id'] for r in rule_changes}
        affected_cases = {r['id'] for r in case_changes if r['change'] != 'removed'}
        mappings, unmapped = [], []
        for change in body.code_changes:
            for path in change.paths:
                validate_binding({'repository': change.repository, 'commit': change.head_commit, 'path': path})
                found = []
                mapping_rows = {r.id: r for baseline in (before, after) for r in rows_at(db, project_id, baseline.created_at, effective=True)}
                for row in mapping_rows.values():
                    binding = row.snapshot.get('binding') or {}
                    if row.kind != 'implementation' or not any(applicable(row,
                            feature_id=baseline.feature_id, requirement_uid=baseline.requirement_uid,
                            app_id=t['app_id'], platform=t['platform'], env=t['environment'], build=t['build'],
                            baseline_id=baseline.id, at=baseline.created_at) for baseline in (before, after)
                            if row.created_at <= baseline.created_at for t in baseline.manifest['targets']):
                        continue
                    if binding.get('repository') == change.repository and binding.get('commit', '').lower() in {
                            change.base_commit.lower(), change.head_commit.lower()} and binding.get('path') == path:
                        found.append(row)
                if not found:
                    unmapped.append({'repository': change.repository, 'path': path,
                        'reason': 'no_reviewed_mapping_at_requested_commits'})
                for row in found:
                    binding = row.snapshot['binding']
                    affected_rules.update(binding.get('rule_ids') or [])
                    affected_cases.update(cid for cid in binding.get('case_ids') or [] if cid in right_cases)
                    mappings.append({'revision_id': row.id, 'path': path,
                        'rule_ids': binding.get('rule_ids') or [], 'case_ids': binding.get('case_ids') or [],
                        'basis': 'reviewed_mapping_not_runtime_proof'})
        reasons = {}
        for cid, value in right_cases.items():
            matched = set(value['rule_ids']) & affected_rules
            if matched:
                affected_cases.add(cid)
                reasons[cid] = sorted(matched)
        return {'before_id': before.id, 'after_id': after.id, 'documents': document_changes,
            'rules': rule_changes, 'cases': case_changes, 'code_mappings': mappings,
            'regression_cases': [{'case_id': cid, 'rule_ids': reasons.get(cid, []),
                'revision_id': right_cases[cid]['revision_id']} for cid in sorted(affected_cases) if cid in right_cases],
            'unmapped_code_changes': unmapped, 'analysis_complete': not unmapped,
            'test_result': 'not_executed', 'before_hash': before.content_hash, 'after_hash': after.content_hash}
