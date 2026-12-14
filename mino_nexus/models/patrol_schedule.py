from __future__ import annotations

from sqlalchemy import JSON, Column, Index, Integer, String, Text

from mino_nexus.core.database import Base


class PatrolSchedule(Base):
    __tablename__ = "patrol_schedules"
    __table_args__ = (
        Index("ix_patrol_schedules_due", "enabled", "next_run_at"),
        Index("ix_patrol_schedules_active_run", "active_run_id"),
    )

    id = Column(String, primary_key=True)
    owner_user_id = Column(String, nullable=False, default="", index=True)
    project_id = Column(String, nullable=False, default="", index=True)
    requirement_uid = Column(String, nullable=False, default="", index=True)
    stage_tag = Column(String, nullable=False, default="patrol")
    name = Column(String, nullable=False, default="")
    interval_sec = Column(Integer, nullable=False, default=1800)
    cron_expr = Column(String, nullable=False, default="")
    enabled = Column(Integer, nullable=False, default=1)
    run_template_json = Column(JSON, nullable=False, default=dict)
    alert_policy_json = Column(JSON, nullable=False, default=dict)
    consecutive_failures = Column(Integer, nullable=False, default=0)
    active_run_id = Column(String, nullable=False, default="")
    last_run_id = Column(String, nullable=False, default="")
    last_status = Column(String, nullable=False, default="idle")
    last_triggered_at = Column(String, nullable=False, default="")
    next_run_at = Column(String, nullable=False, default="", index=True)
    alert_state = Column(String, nullable=False, default="ok")
    created_at = Column(String, nullable=False, default="")
    updated_at = Column(String, nullable=False, default="")


class PatrolExecutionLog(Base):
    __tablename__ = "patrol_execution_logs"
    __table_args__ = (
        Index("ix_patrol_exec_logs_sched_created", "schedule_id", "created_at"),
    )

    id = Column(String, primary_key=True)
    schedule_id = Column(String, nullable=False, index=True)
    project_id = Column(String, nullable=False, default="", index=True)
    run_id = Column(String, nullable=False, default="", index=True)
    trigger_source = Column(String, nullable=False, default="schedule")
    status = Column(String, nullable=False, default="dispatched")
    summary = Column(Text, nullable=False, default="")
    alert_sent = Column(Integer, nullable=False, default=0)
    created_at = Column(String, nullable=False, default="", index=True)
    finished_at = Column(String, nullable=False, default="")
