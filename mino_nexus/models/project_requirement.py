from sqlalchemy import Column, Integer, JSON, String, UniqueConstraint
from mino_nexus.core.database import Base


class ProjectRequirement(Base):
    __tablename__ = 'project_requirements'
    __table_args__ = (UniqueConstraint('project_id', 'requirement_id'),)
    uid = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    requirement_id = Column(String, nullable=False)
    feature_id = Column(String, nullable=False, default='', index=True)
    title = Column(String, nullable=False)
    app_ids = Column(JSON, nullable=False, default=list)
    source_url = Column(String, nullable=False, default='')
    cases_url = Column(String, nullable=False, default='')
    revision = Column(Integer, nullable=False, default=1)
    metadata_json = Column(JSON, nullable=False, default=dict)
    created_by = Column(String, nullable=False)
    created_at = Column(String, nullable=False)
    updated_at = Column(String, nullable=False)
