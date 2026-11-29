"""Human-labelled evaluation metrics, separated from execution verdicts."""
from copy import deepcopy
from sqlalchemy import text
from mino_nexus.contract.quality import bounded, digest, now
from mino_nexus.core.database import session_scope
from mino_nexus.core.ids import prefixed
from mino_nexus.models.quality_evaluation import QualityEvaluation
from mino_nexus.models.quality_context import QualityContext
from mino_nexus.models.document_revision import DocumentRevision
from mino_nexus.models.requirement_revision import RequirementRevision
from mino_nexus.models.case_revision import CaseRevision
from mino_nexus.platform.quality_access import project_actor


def _metrics(samples, rules, expected_impact):
    covered = {rule for sample in samples for rule in sample.covered_rule_ids}
    proposed = {sample.case_id for sample in samples if sample.regression_selected}
    def fraction(numerator, denominator):
        return numerator/denominator if denominator else None
    return {'case_count': len(samples), 'direct_usable_rate': fraction(sum(s.accepted_without_edit for s in samples), len(samples)),
        'critical_rule_coverage': fraction(len(set(rules)&covered), len(set(rules))),
        'change_impact_recall': fraction(len(set(expected_impact)&proposed), len(set(expected_impact))),
        'traceable_rate': fraction(sum(s.source_traceable for s in samples), len(samples)),
        'wrong_historical_logic_count': sum(s.wrong_historical_logic for s in samples),
        'edited_count': sum(not s.accepted_without_edit for s in samples)}


def record(project_id, body):
    value = bounded(body.model_dump())
    hashed = digest(value)
    with session_scope() as db:
        db.execute(text('BEGIN IMMEDIATE'))
        actor = project_actor(db, project_id)
        previous = db.query(QualityEvaluation).filter_by(project_id=project_id, request_id=body.request_id).first()
        if previous:
            if previous.content_hash != hashed:
                raise ValueError('evaluation_request_conflict')
            return {'id': previous.id, **previous.snapshot}
        pack = db.get(QualityContext, body.context_id)
        if pack is None or pack.project_id != project_id:
            raise ValueError('context_missing')
        cutoff = body.knowledge_cutoff
        # Keep temporal evaluation explicit; post-cutoff facts cannot enter the pack.
        from mino_nexus.knowledge.quality_memory import _normalize_time
        cutoff = _normalize_time(cutoff)
        facts = pack.sections['memories'] + pack.sections['rules']
        source_times = [r.get('created_at', '') for r in facts]
        source_times.extend(db.get(DocumentRevision, r['revision_id']).created_at for r in pack.sections['documents'])
        source_times.extend(db.get(CaseRevision, r['revision_id']).created_at for r in pack.sections['cases'])
        source_times.append(db.get(RequirementRevision, pack.manifest['requirement_revision_id']).created_at)
        for fact in facts:
            for ref in fact.get('source_refs', []):
                if ref['kind'] == 'document':
                    source_times.append(db.get(DocumentRevision, ref['revision_id']).created_at)
                elif ref['kind'] == 'case':
                    source_times.append(db.get(CaseRevision, ref['revision_id']).created_at)
                elif ref['kind'] == 'decision':
                    source_times.append(ref['decided_at'])
                elif ref['kind'] == 'execution':
                    source_times.append(ref.get('index_updated_at', ''))
        if cutoff and any(timestamp > cutoff for timestamp in source_times):
            raise ValueError('evaluation_temporal_leakage')
        for samples in (body.with_memory, body.without_memory):
            ids = [s.case_id for s in samples]
            if len(ids) != len(set(ids)):
                raise ValueError('evaluation_duplicate_case_id')
        before = _metrics(body.without_memory, body.critical_rule_ids, body.expected_impact_case_ids)
        after = _metrics(body.with_memory, body.critical_rule_ids, body.expected_impact_case_ids)
        comparable = body.model_before == body.model_after and body.configuration_before == body.configuration_after
        result = {**value, 'metrics': {'without_memory': before, 'with_memory': after,
            'delta': {key: after[key]-before[key] if comparable and isinstance(after[key], (int,float))
                and isinstance(before[key], (int,float)) else None for key in before}},
            'comparable': comparable, 'label_basis': 'human_assessment', 'test_result': 'not_executed'}
        row = QualityEvaluation(id=prefixed('evaluation'), project_id=project_id,
            request_id=body.request_id, content_hash=hashed, snapshot=result, created_by=actor, created_at=now())
        db.add(row)
        return {'id': row.id, **result}


def listing(project_id, limit=20, offset=0):
    with session_scope() as db:
        project_actor(db, project_id)
        query = db.query(QualityEvaluation).filter_by(project_id=project_id)
        return {'items': [{'id': row.id, 'created_at': row.created_at, **deepcopy(row.snapshot)}
            for row in query.order_by(QualityEvaluation.created_at.desc()).offset(offset).limit(limit)],
            'total': query.count(), 'limit': limit, 'offset': offset}
