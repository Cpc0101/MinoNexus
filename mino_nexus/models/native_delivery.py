"""Immutable standards/artifact revisions and owner-scoped default selections."""
from sqlalchemy import Column, Integer, String
from sqlalchemy.types import JSON
from mino_nexus.core.database import Base


class NativeDelivery(Base):
    __tablename__ = 'native_deliveries'
    owner_user_id = Column(String, primary_key=True)
    project_id = Column(String, primary_key=True)
    request_id = Column(String, primary_key=True)
    request_hash = Column(String, nullable=False)
    status = Column(String, nullable=False)
    receipt = Column(JSON, nullable=False)
    updated_at = Column(String, nullable=False)
