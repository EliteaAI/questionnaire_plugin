"""source_sync.claimed_at: when the finaliser claimed the sync (atomic takeover window)

Revision ID: 0003_source_sync_claimed_at
Revises: 0002_run_source_ids
Create Date: 2026-11-09 14:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0003_source_sync_claimed_at"
down_revision: Union[str, None] = "0002_run_source_ids"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("source_sync", sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("source_sync", "claimed_at")
