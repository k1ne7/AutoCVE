"""add llm usage records

Revision ID: 20261214_01
Revises: 20260711_01
Create Date: 2026-12-14 15:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "20261214_01"
down_revision = "20260711_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "llm_usage_records",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=True),
        sa.Column("task_id", sa.String(length=36), nullable=True),
        sa.Column("agent_name", sa.String(length=64), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("source", sa.String(length=32), nullable=True, server_default="llm"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_llm_usage_records_user_id", "llm_usage_records", ["user_id"])
    op.create_index("ix_llm_usage_records_task_id", "llm_usage_records", ["task_id"])
    op.create_index("ix_llm_usage_records_created_at", "llm_usage_records", ["created_at"])
    op.create_index("ix_llm_usage_records_task_created", "llm_usage_records", ["task_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_llm_usage_records_task_created", table_name="llm_usage_records")
    op.drop_index("ix_llm_usage_records_created_at", table_name="llm_usage_records")
    op.drop_index("ix_llm_usage_records_task_id", table_name="llm_usage_records")
    op.drop_index("ix_llm_usage_records_user_id", table_name="llm_usage_records")
    op.drop_table("llm_usage_records")
