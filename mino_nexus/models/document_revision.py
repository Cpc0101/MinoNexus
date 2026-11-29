from sqlalchemy import Column, Integer, JSON, String, Text, UniqueConstraint
from mino_nexus.core.database import Base


class DocumentRevision(Base):
    __tablename__ = 'document_revisions'
    __table_args__ = (UniqueConstraint('project_id', 'document_id', 'revision'),
                      UniqueConstraint('source_id'))
    id = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, default='', index=True)
    document_id = Column(String, nullable=False, index=True)
    revision = Column(Integer, nullable=False)
    request_id = Column(String, nullable=False, default='', index=True)
    request_hash = Column(String, nullable=False, default='')
    source_id = Column(String, nullable=False)
    title = Column(String, nullable=False)
    source_url = Column(String, nullable=False, default='')
    content_hash = Column(String, nullable=False)
    content = Column(Text, nullable=False, default='')
    table_json = Column(JSON, nullable=False, default=list)
    completeness = Column(String, nullable=False, default='unknown')
    provenance = Column(JSON, nullable=False, default=dict)
    created_by = Column(String, nullable=False)
    created_at = Column(String, nullable=False)
