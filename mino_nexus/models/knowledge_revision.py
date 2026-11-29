from sqlalchemy import Column, Integer, JSON, String, UniqueConstraint
from mino_nexus.core.database import Base


class KnowledgeRevision(Base):
    __tablename__ = 'knowledge_revisions'
    __table_args__ = (UniqueConstraint('knowledge_id', 'revision'),)
    id = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    knowledge_id = Column(String, nullable=False, index=True)
    revision = Column(Integer, nullable=False)
    kind = Column(String, nullable=False, index=True)
    status = Column(String, nullable=False, default='pending')
    feature_id = Column(String, nullable=False, default='', index=True)
    requirement_uid = Column(String, nullable=False, default='')
    content_hash = Column(String, nullable=False)
    snapshot = Column(JSON, nullable=False)
    created_by = Column(String, nullable=False)
    created_at = Column(String, nullable=False)
