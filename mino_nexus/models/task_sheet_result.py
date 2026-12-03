from sqlalchemy import Column, Index, Integer, JSON, String

from mino_nexus.core.database import Base


class TaskSheetResult(Base):
    __tablename__ = 'task_sheet_results'
    __table_args__ = (Index('ix_task_sheet_result_task', 'owner_user_id', 'task_id', 'kind'),
                      Index('ix_task_sheet_result_slot', 'sheet_key', 'slot', 'status'))

    id = Column(String, primary_key=True)
    owner_user_id = Column(String, nullable=False)
    task_id = Column(String, nullable=False)
    kind = Column(String, nullable=False)
    sheet_key = Column(String, nullable=False, default='')
    slot = Column(String, nullable=False, default='')
    sequence = Column(Integer, nullable=False, default=0)
    status = Column(String, nullable=False)
    binding = Column(JSON, nullable=False)
    reason_code = Column(String, nullable=False, default='')
    updated_at = Column(String, nullable=False)
