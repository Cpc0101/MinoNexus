from sqlalchemy import Column, Integer, String, Text, UniqueConstraint
from mino_nexus.core.database import Base


class ProductFeature(Base):
    __tablename__ = 'product_features'
    __table_args__ = (UniqueConstraint('project_id', 'name'),)
    id = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    name = Column(String, nullable=False)
    description = Column(Text, nullable=False, default='')
    revision = Column(Integer, nullable=False, default=1)
    created_by = Column(String, nullable=False)
    created_at = Column(String, nullable=False)
    updated_at = Column(String, nullable=False)
