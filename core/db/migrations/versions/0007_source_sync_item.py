"""source_sync_item: the items and versions one sync saw

A run shows the list of items and versions it used per source. The list is copied from the live
catalog rows when a sync finishes and is never changed after that. Deleting a sync deletes its rows.

Revision ID: 0007_source_sync_item
Revises: 0006_catalog_item_search

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# Alembic reads these four names from the module by attribute; no code here uses them, so
# __all__ lists them as the module's public names for the unused-variable scanners.
__all__ = ["branch_labels", "depends_on", "down_revision", "revision"]

revision: str = "0007_source_sync_item"  # NOSONAR
down_revision: str | None = "0006_catalog_item_search"  # NOSONAR
branch_labels: str | Sequence[str] | None = None  # NOSONAR
depends_on: str | Sequence[str] | None = None  # NOSONAR


def upgrade() -> None:
    op.create_table(
        "source_sync_item",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), autoincrement=True, nullable=False),
        sa.Column("sync_id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=False),
        sa.Column("item_key", sa.String(length=1024), nullable=False),
        sa.Column("name", sa.String(length=1024), nullable=False),
        sa.Column("version", sa.String(length=255), nullable=True),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["sync_id"], ["source_sync.id"], name=op.f("fk_source_sync_item_sync_id_source_sync"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_source_sync_item")),
    )
    op.create_index(op.f("ix_source_sync_item_project_id"), "source_sync_item", ["project_id"], unique=False)
    op.create_index(op.f("ix_source_sync_item_sync_id"), "source_sync_item", ["sync_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_source_sync_item_sync_id"), table_name="source_sync_item")
    op.drop_index(op.f("ix_source_sync_item_project_id"), table_name="source_sync_item")
    op.drop_table("source_sync_item")
