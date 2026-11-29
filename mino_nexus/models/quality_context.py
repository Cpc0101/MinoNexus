from sqlalchemy import Column, JSON, String, UniqueConstraint
from mino_nexus.core.database import Base


class QualityContext(Base):
    __tablename__ = 'quality_context_packs'
    __table_args__ = (UniqueConstraint('project_id', 'request_id'),)
    id = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    baseline_id = Column(String, nullable=False, default='', index=True)
    requirement_uid = Column(String, nullable=False)
    request_id = Column(String, nullable=False)
    request_hash = Column(String, nullable=False)
    content_hash = Column(String, nullable=False)
    manifest = Column(JSON, nullable=False)
    sections = Column(JSON, nullable=False)
    created_by = Column(String, nullable=False)
    created_at = Column(String, nullable=False)


class QualityContextRead(Base):
    __tablename__ = 'quality_context_reads'
    owner_user_id = Column(String, primary_key=True)
    context_id = Column(String, primary_key=True)
    revision_id = Column(String, primary_key=True)
    content_hash = Column(String, nullable=False)
    context_hash = Column(String, nullable=False)
    read_at = Column(String, nullable=False)
