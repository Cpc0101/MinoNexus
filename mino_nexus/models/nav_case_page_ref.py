from __future__ import annotations

from sqlalchemy import JSON, Column, Index, Integer, String, Text, UniqueConstraint

from mino_nexus.core.database import Base


class NavCasePageRef(Base):
    __tablename__ = "nav_case_page_refs"
    __table_args__ = (
        UniqueConstraint("app_id", "ref_id", name="uq_nav_case_page_ref"),
        Index("ix_nav_case_page_refs_page", "app_id", "page_state_id", "relation"),
        Index("ix_nav_case_page_refs_case", "app_id", "case_id", "step_index"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    ref_id = Column(String, nullable=False, default="")
    app_id = Column(String, index=True, nullable=False, default="")
    project_id = Column(String, index=True, nullable=False, default="")
    case_id = Column(String, nullable=False, default="")
    case_name = Column(String, nullable=False, default="")
    step_index = Column(Integer, nullable=False, default=0)
    step_id = Column(String, nullable=False, default="")
    page_state_id = Column(String, nullable=False, default="")
    page_label = Column(String, nullable=False, default="")
    control_id = Column(String, nullable=False, default="")
    relation = Column(String, nullable=False, default="enters")
    quote = Column(Text, nullable=False, default="")
    variant = Column(String, nullable=False, default="")
    data = Column(JSON, nullable=False, default=dict)
    created_at = Column(Integer, nullable=False, default=0)
    updated_at = Column(Integer, nullable=False, default=0)
