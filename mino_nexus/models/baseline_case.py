from sqlalchemy import Column, JSON, String
from mino_nexus.core.database import Base


class BaselineCase(Base):
    __tablename__ = 'quality_baseline_cases'
    baseline_id = Column(String, primary_key=True)
    case_id = Column(String, primary_key=True)
    revision_id = Column(String, nullable=False)
    rule_ids = Column(JSON, nullable=False, default=list)
