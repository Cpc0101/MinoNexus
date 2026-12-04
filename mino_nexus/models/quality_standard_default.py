"""Immutable standards/artifact revisions and owner-scoped default selections."""
from sqlalchemy import Column, Integer, String
from sqlalchemy.types import JSON
from mino_nexus.core.database import Base


class QualityStandardDefault(Base):
    __tablename__ = 'quality_standard_defaults'
    owner_user_id = Column(String, primary_key=True)
    project_id = Column(String, primary_key=True)
    kind = Column(String, primary_key=True)
    profile_id = Column(String, nullable=False)
    revision = Column(Integer, nullable=False)
