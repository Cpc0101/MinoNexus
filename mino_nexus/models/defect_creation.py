from sqlalchemy import Column, String, Integer
from mino_nexus.core.database import Base


class DefectCreation(Base):
    __tablename__ = 'defect_creation_claims'
    id = Column(String(64), primary_key=True)
    owner_user_id = Column(String, nullable=False, index=True)
    destination_hash = Column(String(64), nullable=False)
    fingerprint = Column(String(64), nullable=False)
    node_id = Column(String, nullable=False)
    job_id = Column(String(64), nullable=False)
    issue = Column(String(200), nullable=False, default='')
    created_at = Column(Integer, nullable=False)
    updated_at = Column(Integer, nullable=False)
