"""LLM 调用 token 用量记录

每次真正走到模型的请求都会写一条记录，用于：
- 按任务统计 token 消耗
- 按天统计整体消耗
"""

import uuid

from sqlalchemy import Column, DateTime, Index, Integer, JSON, String
from sqlalchemy.sql import func

from app.db.base import Base


class LLMUsageRecord(Base):
    """单次 LLM 调用的 token 用量"""

    __tablename__ = "llm_usage_records"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))

    # 归属信息（任务外调用可能为空）
    user_id = Column(String(36), nullable=True, index=True)
    task_id = Column(String(36), nullable=True, index=True)
    agent_name = Column(String(64), nullable=True)

    # 模型信息
    provider = Column(String(32), nullable=True)
    model = Column(String(128), nullable=True)

    # 用量
    prompt_tokens = Column(Integer, default=0, nullable=False)
    completion_tokens = Column(Integer, default=0, nullable=False)
    total_tokens = Column(Integer, default=0, nullable=False)

    # 来源：reported / estimated / missing / 历史来源
    source = Column(String(32), default="llm", nullable=True)

    request_status = Column(String(24), server_default="legacy", nullable=False)
    raw_usage = Column(JSON, nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("ix_llm_usage_records_task_created", "task_id", "created_at"),
        Index("ix_llm_usage_records_created_at", "created_at"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<LLMUsageRecord {self.task_id} {self.total_tokens} tokens>"
