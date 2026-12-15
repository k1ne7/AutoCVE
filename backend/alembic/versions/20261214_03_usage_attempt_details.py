"""Persist request state and raw usage without rewriting historical totals."""
from alembic import op
import sqlalchemy as sa

revision = "20261214_03"
down_revision = "20261214_02"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("llm_usage_records", sa.Column("request_status", sa.String(24), server_default="legacy", nullable=False))
    op.add_column("llm_usage_records", sa.Column("raw_usage", sa.JSON(), nullable=True))
    op.add_column("llm_usage_records", sa.Column("started_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("llm_usage_records", sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True))

def downgrade():
    for name in ("finished_at", "started_at", "raw_usage", "request_status"):
        op.drop_column("llm_usage_records", name)
