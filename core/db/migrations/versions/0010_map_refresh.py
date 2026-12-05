"""source_sync.map_state, map_claimed_at and map_credential; one relation per pair and kind

A finished sync only marks that the knowledge map of its source needs a refresh; the worker claims the mark.
`map_credential` holds the sealed session the worker uses and is emptied when the refresh ends. The columns are
nullable with no backfill, so old rows and inserts of a replica that still runs the old code carry no mark.
The partial index covers only the rows whose refresh is due or running, which are the rows the claim of a worker
reads. Nothing wrote `catalog_relation` before this revision, so the unique constraint meets no duplicate. The
downgrade drops the columns with the values in them.

Revision ID: 0010_map_refresh
Revises: 0009_review_revision

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# Alembic reads these four names from the module by name; no code in this file uses them.
revision: str = "0010_map_refresh"  # NOSONAR
down_revision: str | None = "0009_review_revision"  # NOSONAR
branch_labels: str | Sequence[str] | None = None  # NOSONAR
depends_on: str | Sequence[str] | None = None  # NOSONAR
# Listed as exports so that code analysis does not report them as unused.
__all__ = ["branch_labels", "depends_on", "down_revision", "revision"]

DUE_ROWS = "map_state IN ('due', 'running')"
UNIQUE_RELATION = "uq_catalog_relation_from_to_kind"


def upgrade() -> None:
    op.add_column("source_sync", sa.Column("map_state", sa.String(length=16), nullable=True))
    op.add_column("source_sync", sa.Column("map_claimed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("source_sync", sa.Column("map_credential", sa.LargeBinary(), nullable=True))
    op.create_index("ix_source_sync_map_due", "source_sync", ["map_state"], unique=False,
                    postgresql_where=sa.text(DUE_ROWS))
    # A batch, because SQLite adds a constraint only by rebuilding the table.
    with op.batch_alter_table("catalog_relation") as batch:
        batch.create_unique_constraint(UNIQUE_RELATION, ["from_item_id", "to_item_id", "kind"])


def downgrade() -> None:
    with op.batch_alter_table("catalog_relation") as batch:
        batch.drop_constraint(UNIQUE_RELATION, type_="unique")
    op.drop_index("ix_source_sync_map_due", table_name="source_sync")
    op.drop_column("source_sync", "map_credential")
    op.drop_column("source_sync", "map_claimed_at")
    op.drop_column("source_sync", "map_state")
