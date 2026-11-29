from sqlalchemy import Column, Integer, JSON, String
from mino_nexus.core.database import Base


class CaseSourceSnapshot(Base):
    __tablename__ = 'case_source_snapshots'
    read_id = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    source_id = Column(String, nullable=False, index=True)
    generation = Column(Integer, nullable=False)
    content_hash = Column(String, nullable=False)
    configuration = Column(JSON, nullable=False)
    rows = Column(JSON, nullable=False)
    created_at = Column(String, nullable=False)
