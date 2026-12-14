from __future__ import annotations

from sqlalchemy import Column, Integer, JSON, String, Text, UniqueConstraint

from mino_nexus.core.database import Base


class RequirementStageState(Base):
    __tablename__ = "requirement_stage_states"
    __table_args__ = (
        UniqueConstraint("requirement_uid", "stage_key", name="uq_req_stage_state_req_stage"),
    )

    id = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    requirement_uid = Column(String, nullable=False, index=True)
    stage_key = Column(String, nullable=False)
    status = Column(String, nullable=False, default="pending")
    verification_mode = Column(String, nullable=False, default="manual")
    owner = Column(String, nullable=False, default="")
    note = Column(Text, nullable=False, default="")
    sub_state_json = Column(JSON, nullable=False, default=dict)
    evidence_run_ids_json = Column(JSON, nullable=False, default=list)
    entered_at = Column(String, nullable=False, default="")
    updated_by = Column(String, nullable=False, default="")
    updated_at = Column(String, nullable=False, default="")


class RequirementDeliveryEvent(Base):
    __tablename__ = "requirement_delivery_events"

    id = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    requirement_uid = Column(String, nullable=False, index=True)
    stage_key = Column(String, nullable=False, default="")
    event_type = Column(String, nullable=False)
    actor_name = Column(String, nullable=False, default="")
    actor_role = Column(String, nullable=False, default="")
    summary = Column(Text, nullable=False, default="")
    source_ref_json = Column(JSON, nullable=False, default=dict)
    created_at = Column(String, nullable=False, index=True)


class RequirementBug(Base):
    __tablename__ = "requirement_bugs"

    id = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    requirement_uid = Column(String, nullable=False, index=True)
    title = Column(String, nullable=False)
    severity = Column(String, nullable=False, default="P2")
    status = Column(String, nullable=False, default="open")
    external_url = Column(String, nullable=False, default="")
    source_message_id = Column(String, nullable=False, default="")
    verify_run_id = Column(String, nullable=False, default="")
    assignee = Column(String, nullable=False, default="")
    note = Column(Text, nullable=False, default="")
    created_by = Column(String, nullable=False, default="")
    created_at = Column(String, nullable=False)
    updated_at = Column(String, nullable=False)


class RequirementReport(Base):
    __tablename__ = "requirement_reports"

    id = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    requirement_uid = Column(String, nullable=False, index=True)
    version = Column(Integer, nullable=False, default=1)
    verdict = Column(String, nullable=False, default="go")
    snapshot_json = Column(JSON, nullable=False, default=dict)
    lark_pushed = Column(Integer, nullable=False, default=0)
    created_by = Column(String, nullable=False, default="")
    created_at = Column(String, nullable=False)
