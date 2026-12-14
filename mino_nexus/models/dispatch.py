from __future__ import annotations

from sqlalchemy import JSON, Column, String

from mino_nexus.core.database import Base


class DispatchCall(Base):

    __tablename__ = "dispatch_calls"

    id = Column(String, primary_key=True)
    owner_user_id = Column(String, default="", index=True)
    at = Column(String, default="", index=True)
    kind = Column(String, default="", index=True)
    trigger = Column(String, default="", index=True)
    role = Column(String, default="", index=True)
    app_id = Column(String, default="", index=True)
    pipeline_id = Column(String, default="", index=True)
    payload_json = Column(JSON, default=dict)
