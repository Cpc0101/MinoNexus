from sqlalchemy import Column, JSON, String, UniqueConstraint
from mino_nexus.core.database import Base


class RequirementDocument(Base):
    __tablename__ = 'requirement_documents'
    __table_args__ = (UniqueConstraint('requirement_uid', 'document_id', 'role'),)
    id = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    requirement_uid = Column(String, nullable=False, index=True)
    document_id = Column(String, nullable=False)
    revision_id = Column(String, nullable=False)
    role = Column(String, nullable=False)
    app_ids = Column(JSON, nullable=False, default=list)
    relation = Column(String, nullable=False, default='supplements')
    state = Column(String, nullable=False, default='active')
    created_by = Column(String, nullable=False)
    created_at = Column(String, nullable=False)
