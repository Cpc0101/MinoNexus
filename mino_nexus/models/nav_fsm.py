from __future__ import annotations

from sqlalchemy import JSON, Column, Integer, String, UniqueConstraint

from mino_nexus.core.database import Base


class NavFsm(Base):
    __tablename__ = "nav_fsm"
    __table_args__ = (UniqueConstraint("app_id", "version", name="uq_nav_fsm_app_version"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    app_id = Column(String, index=True, nullable=False, default="")
    project_id = Column(String, index=True, nullable=False, default="")
    version = Column(String, nullable=False, default="v1")
    meta = Column(JSON, nullable=False, default=dict)
    test_data = Column(JSON, nullable=False, default=dict)
    updated_by = Column(String, default="")
    updated_at = Column(Integer, default=0)


class NavFsmState(Base):
    __tablename__ = "nav_fsm_states"
    __table_args__ = (UniqueConstraint("fsm_id", "state_id", name="uq_nav_fsm_state"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    fsm_id = Column(Integer, index=True, nullable=False)
    state_id = Column(String, nullable=False, default="")
    kind = Column(String, nullable=False, default="page")
    identify = Column(JSON, nullable=False, default=dict)
    guards = Column(JSON, nullable=False, default=dict)
    meta = Column(JSON, nullable=False, default=dict)
    wiki_ref = Column(String, default="")
    entry = Column(Integer, nullable=False, default=0)
    role = Column(String, default="")


class NavFsmEdge(Base):
    __tablename__ = "nav_fsm_edges"
    __table_args__ = (UniqueConstraint("fsm_id", "edge_id", name="uq_nav_fsm_edge"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    fsm_id = Column(Integer, index=True, nullable=False)
    edge_id = Column(String, nullable=False, default="")
    kind = Column(String, nullable=False, default="nav")
    from_state = Column(String, nullable=False, default="")
    to_state = Column(String, nullable=False, default="")
    guard = Column(JSON, default=dict)
    execute = Column(JSON, default=dict)
    effect_assert = Column(JSON, default=dict)
    on_fail = Column(JSON, default=dict)
    scroll_into_view = Column(JSON, default=dict)


class PageRecognitionReview(Base):
    __tablename__ = 'page_recognition_reviews'
    sample_id = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    app_id = Column(String, nullable=False, index=True)
    owner_user_id = Column(String, nullable=False, index=True)
    session_id = Column(String, nullable=False)
    event_seq = Column(Integer, nullable=False)
    evidence_digest = Column(String, nullable=False)
    expected_state_id = Column(String, nullable=False)
    revision = Column(Integer, nullable=False)
    history = Column(JSON, nullable=False, default=list)
