"""Migration 0004 adds run.queued_at and the partial index of waiting runs.

The full chain cannot run on SQLite (the first revision uses PostgreSQL defaults), so the
test runs revision 0004 alone on a minimal ``run`` table and checks the PostgreSQL SQL
offline."""

import importlib.util
import pathlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex

from plugins.questionnaire_plugin.core.db import models

VERSIONS = pathlib.Path(models.__file__).parent / "migrations" / "versions"


def _load():
    spec = importlib.util.spec_from_file_location("migration_0004", VERSIONS / "0004_run_queued_at.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_table_engine():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE run (id INTEGER PRIMARY KEY, status VARCHAR(32), "
                             "cancel_requested BOOLEAN, created_at DATETIME, lease_until DATETIME)"))
        conn.execute(sa.text("INSERT INTO run VALUES (1, 'queued', 0, '2026-01-01 00:00:00', NULL)"))
    return engine


def test_upgrade_keeps_existing_rows_and_downgrade_removes_the_column():
    module = _load()
    engine = _run_table_engine()
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.op.add_column("run", sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True))
        assert conn.execute(sa.text("SELECT id, queued_at FROM run")).all() == [(1, None)]
        with Operations.context(MigrationContext.configure(conn)):
            module.op.drop_column("run", "queued_at")
        assert [c["name"] for c in sa.inspect(conn).get_columns("run")] == [
            "id", "status", "cancel_requested", "created_at", "lease_until"]


def test_migration_follows_0003_and_matches_the_model():
    module = _load()
    assert module.down_revision == "0003_source_sync_claimed_at" and module.revision == "0004_run_queued_at"
    assert module.WAITING_PREDICATE == models.WAITING_INDEX_PREDICATE
    index = next(i for i in models.Run.__table__.indexes if i.name == "ix_run_waiting")
    ddl = str(CreateIndex(index).compile(dialect=postgresql.dialect()))
    assert "coalesce(queued_at, created_at)" in ddl and "WHERE cancel_requested = false" in ddl
    assert "'cancelled'" not in ddl and "'finished'" not in ddl
    assert models.Run.__table__.c.queued_at.nullable is True
