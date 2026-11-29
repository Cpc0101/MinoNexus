"""Case snapshots are captured inside the transaction that changes the case."""
from datetime import datetime, timezone
from sqlalchemy import Column, Integer, JSON, String, UniqueConstraint, event, select, inspect
from sqlalchemy.orm import Session
from mino_nexus.core.database import Base
from mino_nexus.contract.quality import digest


class CaseRevision(Base):
    __tablename__ = 'case_revisions'
    __table_args__ = (UniqueConstraint('project_id', 'case_id', 'revision'),)
    id = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    case_id = Column(String, nullable=False, index=True)
    revision = Column(Integer, nullable=False)
    content_hash = Column(String, nullable=False)
    snapshot = Column(JSON, nullable=False)
    state = Column(String, nullable=False, default='active')
    created_by = Column(String, nullable=False, default='')
    created_at = Column(String, nullable=False)


def case_snapshot(case):
    from copy import deepcopy
    extra = deepcopy(case.extra or {})
    extra.pop('case_revision_id', None)
    binding = extra.get('source_binding')
    if isinstance(binding, dict):
        binding.pop('read_id', None)
        binding.pop('position', None)
    return {**extra, **{key: deepcopy(getattr(case, key) if getattr(case, key) is not None else
        ([] if key in {'steps', 'expected', 'point_ids'} else '')) for key in (
        'case_id', 'project_id', 'requirement_id', 'name', 'module', 'platform',
        'aspect', 'precondition', 'steps', 'expected', 'steps_raw', 'expected_raw',
        'point_ids', 'source')}}


def capture_case_revision(session, case, *, state=None):
    state = state or str((case.extra or {}).get('lifecycle') or 'active')
    from mino_nexus.core.ids import prefixed
    from mino_nexus.contract.ownership import current_user_id
    snapshot = case_snapshot(case)
    content_hash = digest(snapshot)
    pending = [row for row in session.new if isinstance(row, CaseRevision)
               and row.project_id == case.project_id and row.case_id == case.case_id]
    latest = max(pending, key=lambda row: row.revision) if pending else session.scalars(
        select(CaseRevision).where(CaseRevision.project_id == case.project_id,
            CaseRevision.case_id == case.case_id).order_by(CaseRevision.revision.desc()).limit(1)).first()
    if latest and latest.content_hash == content_hash and latest.state == state:
        return latest
    row = CaseRevision(id=prefixed('cr'), project_id=case.project_id, case_id=case.case_id,
        revision=(latest.revision if latest else 0) + 1, content_hash=content_hash,
        snapshot=snapshot, state=state, created_by=current_user_id() or '',
        created_at=datetime.now(timezone.utc).isoformat())
    session.add(row)
    return row


@event.listens_for(Session, 'before_flush')
def _capture_cases(session, _context, _instances):
    from mino_nexus.models.case import ProjectCase
    for case in list(session.new) + list(session.dirty) + list(session.deleted):
        if isinstance(case, ProjectCase):
            if inspect(case).persistent:
                from types import SimpleNamespace
                persisted = session.execute(select(ProjectCase.__table__).where(
                    ProjectCase.__table__.c.pk == case.pk)).mappings().first()
                if persisted:
                    capture_case_revision(session, SimpleNamespace(**persisted))
            capture_case_revision(session, case,
                state='deleted' if case in session.deleted else str((case.extra or {}).get('lifecycle') or 'active'))
