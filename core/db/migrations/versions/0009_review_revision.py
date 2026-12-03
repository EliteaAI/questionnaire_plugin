"""run.review_revision, the count of accepted changes to the questions under review, and run.review_language

A write to the review sends the revision that its page read last. The server refuses a write made on an
older list, so a second tab or a lock that ran out cannot overwrite a newer change. The column has a server
default, so old rows and inserts of a replica that still runs the old code start at 0. `review_language` holds
the language label that the review shows after an editor changed it; it is empty until then, and the export and
the answering never read it. The downgrade drops both columns with the values in them.

Revision ID: 0009_review_revision
Revises: 0008_question_review

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# Alembic reads these four names from the module by name; no code in this file uses them.
revision: str = "0009_review_revision"  # NOSONAR
down_revision: str | None = "0008_question_review"  # NOSONAR
branch_labels: str | Sequence[str] | None = None  # NOSONAR
depends_on: str | Sequence[str] | None = None  # NOSONAR
# Listed as exports so that code analysis does not report them as unused.
__all__ = ["branch_labels", "depends_on", "down_revision", "revision"]


def upgrade() -> None:
    op.add_column("run", sa.Column("review_revision", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("run", sa.Column("review_language", sa.String(length=16), nullable=True))


def downgrade() -> None:
    op.drop_column("run", "review_language")
    op.drop_column("run", "review_revision")
