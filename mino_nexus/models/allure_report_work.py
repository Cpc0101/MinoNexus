"""Durable Allure work coordinates. Artifact bytes stay on Scout."""
from sqlalchemy import Column, Float, Integer, JSON, String

from mino_nexus.core.database import Base


class AllureReportWork(Base):
    __tablename__ = "allure_report_work"

    task_id = Column(String, primary_key=True)
    owner_user_id = Column(String, nullable=False, index=True)
    state = Column(String, nullable=False, default="pending")
    due_at = Column(Float, nullable=False, default=0, index=True)
    lease_token = Column(String, nullable=False, default="")
    lease_until = Column(Float, nullable=False, default=0)
    generation = Column(Integer, nullable=False, default=0)
    attempts = Column(Integer, nullable=False, default=0)
    reason_code = Column(String, nullable=False, default="")
    plan = Column(JSON, nullable=False, default=dict)
