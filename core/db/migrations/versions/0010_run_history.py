"""run.cloned_from_id, run.started_by_name and run.file_names for the run history

``cloned_from_id`` keeps the number of the original of a clone after the original is deleted: ``parent_run_id``
is set to null by the delete, this column is not. It has no foreign key for that reason. ``started_by_name`` is the
display name of the user who started the run, stored so that the runs list reads it without a platform call.
``file_names`` holds the lower-case names of the input files, one per line, so that the search of the runs list
runs in SQL on the list query.

The upgrade fills ``cloned_from_id`` from ``parent_run_id`` and ``file_names`` from the ``files`` JSON of each run.
``started_by_name`` stays empty for old runs: a name needs a platform call for each user. The downgrade drops the
three columns with their values.

Revision ID: 0010_run_history
Revises: 0009_review_revision

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# Alembic reads these four names from the module by name; no code in this file uses them.
revision: str = "0010_run_history"  # NOSONAR
down_revision: str | None = "0009_review_revision"  # NOSONAR
branch_labels: str | Sequence[str] | None = None  # NOSONAR
depends_on: str | Sequence[str] | None = None  # NOSONAR
# Listed as exports so that code analysis does not report them as unused.
__all__ = ["branch_labels", "depends_on", "down_revision", "revision"]

# Only an object entry with a text name counts; the name is lower-cased and the names are joined by a line break.
_POSTGRESQL_FILE_NAMES = (
    "UPDATE run SET file_names = ("
    "SELECT string_agg(lower(item.element ->> 'name'), E'\\n' ORDER BY item.idx) "
    "FROM jsonb_array_elements(CASE WHEN jsonb_typeof(run.files) = 'array' THEN run.files ELSE '[]'::jsonb END) "
    "WITH ORDINALITY AS item(element, idx) "
    "WHERE jsonb_typeof(item.element) = 'object' AND jsonb_typeof(item.element -> 'name') = 'string')"
)
# SQLite is the unit-test database only; its lower() changes ASCII letters only.
_SQLITE_FILE_NAMES = (
    "UPDATE run SET file_names = ("
    "SELECT group_concat(lower(json_extract(item.value, '$.name')), char(10)) "
    "FROM json_each(run.files) AS item "
    "WHERE item.type = 'object' AND json_type(item.value, '$.name') = 'text') "
    "WHERE files IS NOT NULL"
)


def upgrade() -> None:
    op.add_column("run", sa.Column("cloned_from_id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=True))
    op.add_column("run", sa.Column("started_by_name", sa.String(length=255), nullable=True))
    op.add_column("run", sa.Column("file_names", sa.Text(), nullable=True))
    op.execute("UPDATE run SET cloned_from_id = parent_run_id WHERE parent_run_id IS NOT NULL")
    if op.get_context().dialect.name == "postgresql":
        op.execute(_POSTGRESQL_FILE_NAMES)
    else:
        op.execute(_SQLITE_FILE_NAMES)


def downgrade() -> None:
    op.drop_column("run", "file_names")
    op.drop_column("run", "started_by_name")
    op.drop_column("run", "cloned_from_id")
