from __future__ import annotations

from mino_nexus.core.database import session_scope
from mino_nexus.platform.project_guard import owned


def nodes(project_id):
    with session_scope() as db:
        owned(db, project_id)
    return {"items": []}


def read(project_id, kind, config, operation="read"):
    with session_scope() as db:
        owned(db, project_id)
    raise ValueError("integration_agent_native: legacy Scout node source proxy has been retired; deliver snapshots via source_deliver or upload")
