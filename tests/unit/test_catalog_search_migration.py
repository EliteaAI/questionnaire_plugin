"""Migration 0006 adds the two partial indexes that serve the catalog search of a large source.

The full chain cannot run on SQLite, so the test runs upgrade() and downgrade() of revision
0006 in offline mode and compares the PostgreSQL SQL with what the model declares."""

import importlib.util
import io
import pathlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
from plugins.questionnaire_plugin.core.db import models
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex

VERSIONS = pathlib.Path(models.__file__).parent / "migrations" / "versions"
INDEXES = ("ix_catalog_item_source_name", "ix_catalog_item_source_category")


def _load():
    spec = importlib.util.spec_from_file_location("migration_0006", VERSIONS / "0006_catalog_item_search.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sql_of(step):
    buffer = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer})
    with Operations.context(context):
        getattr(_load(), step)()
    return " ".join(buffer.getvalue().split())


def _model_ddl(name):
    index = next(i for i in models.CatalogItem.__table__.indexes if i.name == name)
    return " ".join(str(CreateIndex(index).compile(dialect=postgresql.dialect())).split())


def test_upgrade_adds_catalog_search_indexes():
    sql = _sql_of("upgrade")
    for name in INDEXES:
        assert f"CREATE INDEX {name} ON catalog_item" in sql
    assert "(source_id, lower(name))" in sql
    assert "(source_id, (CAST(metadata ->> 'category' AS VARCHAR)))" in sql
    assert sql.count("WHERE removed_at IS NULL") == 2
    assert "ALTER TABLE" not in sql and "UPDATE" not in sql


def test_downgrade_drops_catalog_search_indexes():
    sql = _sql_of("downgrade")
    for name in INDEXES:
        assert f"DROP INDEX {name}" in sql


def test_migration_follows_0005_and_matches_the_model():
    module = _load()
    assert module.down_revision == "0005_context_snapshot" and module.revision == "0006_catalog_item_search"
    upgrade_sql = _sql_of("upgrade")
    for name in INDEXES:
        assert _model_ddl(name).rstrip(";") in upgrade_sql
