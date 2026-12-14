from sqlalchemy import JSON, Column, Integer, String
from mino_nexus.core.database import Base


class PromptEvidence(Base):
    __tablename__ = "prompt_evidence"
    sha = Column(String, primary_key=True)
    job_id = Column(String, nullable=False)
    version = Column(Integer, nullable=False)
    template_json = Column(JSON, nullable=False)
