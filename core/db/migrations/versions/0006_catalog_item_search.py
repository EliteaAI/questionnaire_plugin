"""catalog_item search indexes: source and lower-case name, source and category

The catalog search of a source with thousands of items filters by a name fragment or an
exact category and pages the result. Both indexes cover only live rows (removed_at IS NULL),
so rows that a sync removed do not grow them. No column changes and no backfill.

Revision ID: 0006_catalog_item_search
Revises: 0005_context_snapshot

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# Alembic reads these four names from the module by attribute; no code here uses them.
revision: str = "0006_catalog_item_search"  # NOSONAR
down_revision: str | None = "0005_context_snapshot"  # NOSONAR
branch_labels: str | Sequence[str] | None = None  # NOSONAR
depends_on: str | Sequence[str] | None = None  # NOSONAR

LIVE_ROWS = "removed_at IS NULL"


def upgrade() -> None:
    op.create_index(
        "ix_catalog_item_source_name", "catalog_item",
        ["source_id", sa.text("lower(name)")],
        unique=False, postgresql_where=sa.text(LIVE_ROWS),
    )
    op.create_index(
        "ix_catalog_item_source_category", "catalog_item",
        # The cast is what the query of the search writes (as_string()); the planner uses the index
        # only when both expressions are the same.
        ["source_id", sa.text("(CAST(metadata ->> 'category' AS VARCHAR))")],
        unique=False, postgresql_where=sa.text(LIVE_ROWS),
    )


def downgrade() -> None:
    op.drop_index("ix_catalog_item_source_category", table_name="catalog_item", postgresql_where=sa.text(LIVE_ROWS))
    op.drop_index("ix_catalog_item_source_name", table_name="catalog_item", postgresql_where=sa.text(LIVE_ROWS))
