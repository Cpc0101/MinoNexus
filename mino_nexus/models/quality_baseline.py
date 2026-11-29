from sqlalchemy import Column, JSON, String, UniqueConstraint
from mino_nexus.core.database import Base


class QualityBaseline(Base):
    __tablename__ = 'quality_baselines'
    __table_args__ = (UniqueConstraint('project_id', 'request_id'),)
    id = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    feature_id = Column(String, nullable=False, default='', index=True)
    requirement_uid = Column(String, nullable=False, index=True)
    name = Column(String, nullable=False)
    parent_id = Column(String, nullable=False, default='')
    request_id = Column(String, nullable=False)
    request_hash = Column(String, nullable=False)
    content_hash = Column(String, nullable=False)
    manifest = Column(JSON, nullable=False)
    created_by = Column(String, nullable=False)
    created_at = Column(String, nullable=False)
