"""add guidance fields to one click cve batches

Revision ID: 20261214_02
Revises: 20261214_01
Create Date: 2026-12-14 15:25:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "20261214_02"
down_revision = "20261214_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("one_click_cve_batches", sa.Column("user_prompt", sa.Text(), nullable=True))
    op.add_column("one_click_cve_batches", sa.Column("filters_json", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("one_click_cve_batches", "filters_json")
    op.drop_column("one_click_cve_batches", "user_prompt")
