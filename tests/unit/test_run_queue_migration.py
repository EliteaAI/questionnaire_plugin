"""Migration 0004 adds run.queued_at and the partial index of waiting runs.

The full chain cannot run on SQLite (the first revision uses PostgreSQL defaults), so the
test runs upgrade() and downgrade() of revision 0004 in offline mode and checks the
PostgreSQL SQL they write."""

import importlib.util
import io
import pathlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
from plugins.questionnaire_plugin.core.db import models
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex

VERSIONS = pathlib.Path(models.__file__).parent / "migrations" / "versions"


def _load():
    spec = importlib.util.spec_from_file_location("migration_0004", VERSIONS / "0004_run_queued_at.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sql_of(step):
    """The PostgreSQL statements that upgrade() or downgrade() of revision 0004 write."""
    buffer = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer})
    with Operations.context(context):
        getattr(_load(), step)()
    return " ".join(buffer.getvalue().split())


def test_upgrade_adds_a_nullable_column_and_the_partial_index_without_rewriting_rows():
    sql = _sql_of("upgrade")
    assert "ALTER TABLE run ADD COLUMN queued_at TIMESTAMP WITH TIME ZONE" in sql
    assert "NOT NULL" not in sql and "DEFAULT" not in sql and "UPDATE" not in sql
    assert "CREATE INDEX ix_run_waiting ON run (coalesce(queued_at, created_at), id, lease_until) WHERE " in sql
    assert "cancel_requested = false AND status IN ('answering'" in sql
    assert "'cancelled'" not in sql and "'finished'" not in sql


def test_downgrade_drops_the_index_before_the_column():
    sql = _sql_of("downgrade")
    assert "DROP INDEX ix_run_waiting" in sql and "ALTER TABLE run DROP COLUMN queued_at" in sql
    assert sql.index("DROP INDEX ix_run_waiting") < sql.index("DROP COLUMN queued_at")


def test_migration_follows_0003_and_matches_the_model():
    module = _load()
    assert module.down_revision == "0003_source_sync_claimed_at" and module.revision == "0004_run_queued_at"
    assert module.WAITING_PREDICATE == models.WAITING_INDEX_PREDICATE
    index = next(i for i in models.Run.__table__.indexes if i.name == "ix_run_waiting")
    ddl = str(CreateIndex(index).compile(dialect=postgresql.dialect()))
    assert "coalesce(queued_at, created_at)" in ddl and "WHERE cancel_requested = false" in ddl
    assert "'cancelled'" not in ddl and "'finished'" not in ddl
    assert models.Run.__table__.c.queued_at.nullable is True
