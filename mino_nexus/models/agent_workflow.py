"""User-owned Agent progress, independent of Scout execution verdicts."""
from sqlalchemy import Column, Integer, String
from sqlalchemy.types import JSON
from mino_nexus.core.database import Base


class AgentWorkflow(Base):
    __tablename__ = "agent_workflows"
    owner_user_id = Column(String, primary_key=True)
    workflow_id = Column(String, primary_key=True)
    state = Column(JSON, nullable=False)
    revision = Column(Integer, nullable=False, default=1)
    updated_at = Column(String, nullable=False)


class WorkflowReport(Base):
    __tablename__ = 'workflow_reports'
    owner_user_id = Column(String, primary_key=True)
    workflow_id = Column(String, primary_key=True)
    report_id = Column(String, primary_key=True)
    metadata_json = Column(JSON, nullable=False)
    snapshot = Column(JSON, nullable=False)


class WorkflowWake(Base):
    __tablename__ = 'workflow_wakes'
    owner_user_id = Column(String, primary_key=True)
    workflow_id = Column(String, primary_key=True)
    wake_id = Column(String, primary_key=True)
    dependency_id = Column(String, nullable=False)
    request_hash = Column(String, nullable=False)
    request = Column(JSON, nullable=False)
    status = Column(String, nullable=False, index=True)
    due_at = Column(String, nullable=False, index=True)
    updated_at = Column(String, nullable=False)
    task_id = Column(String, nullable=False, default='')
    error = Column(String, nullable=False, default='')
