from sqlalchemy import Column, JSON, String, UniqueConstraint
from mino_nexus.core.database import Base


class QualityEvaluation(Base):
    __tablename__ = 'quality_evaluations'
    __table_args__ = (UniqueConstraint('project_id', 'request_id'),)
    id = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    request_id = Column(String, nullable=False)
    content_hash = Column(String, nullable=False)
    snapshot = Column(JSON, nullable=False)
    created_by = Column(String, nullable=False)
    created_at = Column(String, nullable=False)
