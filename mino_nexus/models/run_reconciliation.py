"""Durable scheduling metadata; task and Scout records retain business truth."""
from sqlalchemy import Column, Float, Integer, String

from mino_nexus.core.database import Base


class RunReconciliation(Base):
    __tablename__ = "run_reconciliation"

    task_id = Column(String, primary_key=True)
    owner_user_id = Column(String, nullable=False, index=True)
    state = Column(String, nullable=False, default="pending", index=True)
    due_at = Column(Float, nullable=False, default=0, index=True)
    claim_token = Column(String, nullable=False, default="")
    claim_until = Column(Float, nullable=False, default=0)
    revision = Column(Integer, nullable=False, default=0)
    cursor = Column(Integer, nullable=False, default=0)
    backoff_sec = Column(Float, nullable=False, default=1)
    progress_hash = Column(String, nullable=False, default="")
    last_error = Column(String, nullable=False, default="")
    updated_at = Column(Float, nullable=False, default=0)
