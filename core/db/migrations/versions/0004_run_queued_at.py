"""run.queued_at: when the run joined the line, and a partial index for the claim order

The claim and the queue position order waiting runs by coalesce(queued_at, created_at), id.
Rows from before this revision keep queued_at NULL and sort by created_at, so no backfill
is needed and the upgrade does not rewrite the table. The index covers only the runs a
worker may claim (claimable status, no cancel request), so it stays small.

Revision ID: 0004_run_queued_at
Revises: 0003_source_sync_claimed_at
Create Date: 2026-11-24 10:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0004_run_queued_at"
down_revision: Union[str, None] = "0003_source_sync_claimed_at"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Spelled out on purpose: a migration must not change when the code's status list changes.
WAITING_PREDICATE = (
    "cancel_requested = false AND status IN ("
    "'answering', 'checking', 'checking_config', 'created', 'exporting', 'extracting', "
    "'queued', 'syncing', 'translating')"
)


def upgrade() -> None:
    op.add_column("run", sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index(
        "ix_run_waiting", "run",
        [sa.text("coalesce(queued_at, created_at)"), "id", "lease_until"],
        unique=False, postgresql_where=sa.text(WAITING_PREDICATE),
    )


def downgrade() -> None:
    op.drop_index("ix_run_waiting", table_name="run", postgresql_where=sa.text(WAITING_PREDICATE))
    op.drop_column("run", "queued_at")
