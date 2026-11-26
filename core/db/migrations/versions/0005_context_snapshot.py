"""run.context_snapshot and config_version.overall_context_version_ids

A run keeps the context texts it sent in one JSON object. A config version keeps a list of
overall contexts instead of the single, never written overall_context_version_id. The upgrade
copies a set id into the list before it drops the column; the downgrade restores the first id
of the list (a second id has no column to go to).

Revision ID: 0005_context_snapshot
Revises: 0004_run_queued_at

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# Alembic reads these four names from the module by name; no code in this file uses them.
revision: str = "0005_context_snapshot"  # NOSONAR
down_revision: str | None = "0004_run_queued_at"  # NOSONAR
branch_labels: str | Sequence[str] | None = None  # NOSONAR
depends_on: str | Sequence[str] | None = None  # NOSONAR

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.add_column("run", sa.Column("context_snapshot", JSON_TYPE, nullable=False, server_default=sa.text("'{}'")))
    op.add_column(
        "config_version",
        sa.Column("overall_context_version_ids", JSON_TYPE, nullable=False, server_default=sa.text("'[]'")),
    )
    op.execute(
        "UPDATE config_version SET overall_context_version_ids = jsonb_build_array(overall_context_version_id) "
        "WHERE overall_context_version_id IS NOT NULL"
    )
    op.drop_column("config_version", "overall_context_version_id")


def downgrade() -> None:
    op.add_column(
        "config_version",
        sa.Column(
            "overall_context_version_id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=True
        ),
    )
    op.create_foreign_key(
        op.f("fk_config_version_overall_context_version_id_context_version"),
        "config_version", "context_version", ["overall_context_version_id"], ["id"], ondelete="SET NULL",
    )
    op.execute(
        "UPDATE config_version SET overall_context_version_id = (overall_context_version_ids ->> 0)::bigint "
        "WHERE jsonb_array_length(overall_context_version_ids) > 0"
    )
    op.drop_column("config_version", "overall_context_version_ids")
    op.drop_column("run", "context_snapshot")
