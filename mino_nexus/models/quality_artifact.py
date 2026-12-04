"""Immutable standards/artifact revisions and owner-scoped default selections."""
from sqlalchemy import Column, Integer, String
from sqlalchemy.types import JSON
from mino_nexus.core.database import Base


class QualityArtifact(Base):
    __tablename__ = 'quality_artifacts'
    project_id = Column(String, primary_key=True)
    artifact_id = Column(String, primary_key=True)
    revision = Column(Integer, primary_key=True)
    owner_user_id = Column(String, nullable=False)
    request_id = Column(String, nullable=False)
    snapshot = Column(JSON, nullable=False)
    updated_at = Column(String, nullable=False)
