"""Persistent collaboration state. Existing task and session records remain authoritative."""
from uuid import uuid4

from sqlalchemy import Column, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.sql import func

from app.db.base import Base


def identifier():
    return str(uuid4())


class CollaborationRun(Base):
    __mapper_args__ = {"eager_defaults": True}
    __tablename__ = "collaboration_runs"
    id = Column(String(36), primary_key=True, default=identifier)
    task_id = Column(String(36), ForeignKey("agent_tasks.id", ondelete="CASCADE"), unique=True, nullable=False)
    status = Column(String(24), nullable=False, default="running")
    revision = Column(Integer, nullable=False, default=0)
    settings_snapshot = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class CollaborationAgent(Base):
    __mapper_args__ = {"eager_defaults": True}
    __tablename__ = "collaboration_agents"
    id = Column(String(36), primary_key=True, default=identifier)
    run_id = Column(String(36), ForeignKey("collaboration_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    role = Column(String(64), nullable=False)
    name = Column(String(160), nullable=False)
    status = Column(String(24), nullable=False, default="queued")
    session_id = Column(String(36), nullable=True)
    generation = Column(Integer, nullable=False, default=1)
    owner_token = Column(String(64), nullable=True)
    heartbeat_at = Column(DateTime(timezone=True), nullable=True)
    work = Column(JSON, nullable=False, default=dict)
    summary = Column(Text, nullable=False, default="")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class BlackboardEntry(Base):
    __mapper_args__ = {"eager_defaults": True}
    __tablename__ = "audit_blackboard_entries"
    __table_args__ = (UniqueConstraint("run_id", "stable_key", name="uq_blackboard_stable_key"),)
    id = Column(String(36), primary_key=True, default=identifier)
    run_id = Column(String(36), ForeignKey("collaboration_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    agent_id = Column(String(36), ForeignKey("collaboration_agents.id", ondelete="SET NULL"), nullable=True, index=True)
    stable_key = Column(String(160), nullable=True)
    kind = Column(String(32), nullable=False)
    title = Column(String(500), nullable=False)
    content = Column(Text, nullable=False, default="")
    status = Column(String(32), nullable=False, default="open")
    version = Column(Integer, nullable=False, default=1)
    evidence_refs = Column(JSON, nullable=False, default=list)
    attributes = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class BlackboardRevision(Base):
    __mapper_args__ = {"eager_defaults": True}
    __tablename__ = "audit_blackboard_revisions"
    __table_args__ = (UniqueConstraint("entry_id", "version", name="uq_blackboard_revision"),)
    id = Column(String(36), primary_key=True, default=identifier)
    entry_id = Column(String(36), ForeignKey("audit_blackboard_entries.id", ondelete="CASCADE"), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    snapshot = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class AuditRelation(Base):
    __mapper_args__ = {"eager_defaults": True}
    __tablename__ = "audit_relations"
    __table_args__ = (UniqueConstraint("run_id", "source_id", "target_id", "kind", name="uq_audit_relation"),)
    id = Column(String(36), primary_key=True, default=identifier)
    run_id = Column(String(36), ForeignKey("collaboration_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    source_id = Column(String(36), nullable=False)
    target_id = Column(String(36), nullable=False)
    kind = Column(String(32), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class CollaborationCommand(Base):
    __mapper_args__ = {"eager_defaults": True}
    sequence = Column(Integer, nullable=False)
    __tablename__ = "audit_collaboration_commands"
    __table_args__ = (UniqueConstraint("run_id", "request_id", name="uq_collaboration_command_request"),)
    id = Column(String(36), primary_key=True, default=identifier)
    run_id = Column(String(36), ForeignKey("collaboration_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    request_id = Column(String(80), nullable=False)
    kind = Column(String(24), nullable=False)
    target_id = Column(String(36), nullable=True)
    target_entry_id = Column(String(36), nullable=True)
    content = Column(Text, nullable=False, default="")
    status = Column(String(24), nullable=False, default="queued")
    created_by = Column(String(36), nullable=False)
    acknowledgements = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class CollaborationEvent(Base):
    __mapper_args__ = {"eager_defaults": True}
    __tablename__ = "audit_collaboration_events"
    __table_args__ = (UniqueConstraint("run_id", "sequence", name="uq_collaboration_event_sequence"),)
    id = Column(String(36), primary_key=True, default=identifier)
    run_id = Column(String(36), ForeignKey("collaboration_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    sequence = Column(Integer, nullable=False)
    kind = Column(String(64), nullable=False)
    entity_id = Column(String(36), nullable=True)
    payload = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class KnowledgeCase(Base):
    __mapper_args__ = {"eager_defaults": True}
    __tablename__ = "audit_knowledge_cases"
    __table_args__ = (UniqueConstraint("owner_id", "content_hash", name="uq_knowledge_content"),)
    id = Column(String(36), primary_key=True, default=identifier)
    owner_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    title = Column(String(500), nullable=False)
    status = Column(String(24), nullable=False, default="draft")
    version = Column(Integer, nullable=False, default=1)
    content_hash = Column(String(64), nullable=False)
    content = Column(Text, nullable=False)
    attributes = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class KnowledgeCaseRevision(Base):
    __mapper_args__ = {"eager_defaults": True}
    __tablename__ = "audit_knowledge_case_revisions"
    __table_args__ = (UniqueConstraint("case_id", "version", name="uq_knowledge_case_revision"),)
    id = Column(String(36), primary_key=True, default=identifier)
    case_id = Column(String(36), ForeignKey("audit_knowledge_cases.id", ondelete="CASCADE"), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    snapshot = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
