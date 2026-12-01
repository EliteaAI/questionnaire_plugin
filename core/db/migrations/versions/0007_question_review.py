"""run_question.note and the review lock and group contexts of a run

The review of the extracted questions keeps a note on a question, the one editor who may change
the list until a deadline, and the contexts chosen for a question group. The four nullable
columns need no value for old rows. The group contexts have a server default, so old rows and
inserts of a replica that still runs the old code get an empty object. The downgrade drops the
five columns with the notes and group contexts in them.

Revision ID: 0007_question_review
Revises: 0006_catalog_item_search

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# Alembic reads these four names from the module by name; no code in this file uses them.
revision: str = "0007_question_review"  # NOSONAR
down_revision: str | None = "0006_catalog_item_search"  # NOSONAR
branch_labels: str | Sequence[str] | None = None  # NOSONAR
depends_on: str | Sequence[str] | None = None  # NOSONAR
# Listed as exports so that code analysis does not report them as unused.
__all__ = ["branch_labels", "depends_on", "down_revision", "revision"]

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.add_column("run_question", sa.Column("note", sa.Text(), nullable=True))
    op.add_column("run", sa.Column("review_editor_id", sa.Integer(), nullable=True))
    op.add_column("run", sa.Column("review_editor_name", sa.String(length=255), nullable=True))
    op.add_column("run", sa.Column("review_lock_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "run", sa.Column("review_group_contexts", JSON_TYPE, nullable=False, server_default=sa.text("'{}'"))
    )


def downgrade() -> None:
    op.drop_column("run", "review_group_contexts")
    op.drop_column("run", "review_lock_until")
    op.drop_column("run", "review_editor_name")
    op.drop_column("run", "review_editor_id")
    op.drop_column("run_question", "note")
