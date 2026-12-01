from sqlalchemy import Column, Index, JSON, String

from mino_nexus.core.database import Base


class WorkflowSheetWriteback(Base):
    __tablename__ = 'workflow_sheet_writebacks'
    __table_args__ = (Index('ix_workflow_sheet_writeback_slot', 'slot', 'status'),)

    id = Column(String, primary_key=True)
    slot = Column(String, nullable=False)
    owner_user_id = Column(String, nullable=False)
    workflow_id = Column(String, nullable=False)
    case_id = Column(String, nullable=False)
    status = Column(String, nullable=False)
    binding = Column(JSON, nullable=False)
    reason_code = Column(String, nullable=False, default='')
    updated_at = Column(String, nullable=False)
