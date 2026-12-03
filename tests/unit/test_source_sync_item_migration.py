"""Migration 0007 creates source_sync_item, the list of items and versions one sync saw.

The full chain cannot run on SQLite, so the test runs upgrade() and downgrade() of revision
0007 in offline mode and compares the PostgreSQL SQL with what the model declares."""

import importlib.util
import io
import pathlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
from plugins.questionnaire_plugin.core.db import models
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

VERSIONS = pathlib.Path(models.__file__).parent / "migrations" / "versions"
TABLE = models.SourceSyncItem.__table__


def _load():
    spec = importlib.util.spec_from_file_location("migration_0007", VERSIONS / "0007_source_sync_item.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sql_of(step):
    buffer = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer})
    with Operations.context(context):
        getattr(_load(), step)()
    return " ".join(buffer.getvalue().split())


def _model_ddl(construct):
    return " ".join(str(construct.compile(dialect=postgresql.dialect())).split())


def test_upgrade_creates_the_table_and_both_indexes():
    sql = _sql_of("upgrade")
    assert "CREATE TABLE source_sync_item" in sql
    assert "FOREIGN KEY(sync_id) REFERENCES source_sync (id) ON DELETE CASCADE" in sql
    assert "CREATE INDEX ix_source_sync_item_sync_id ON source_sync_item (sync_id)" in sql
    assert "CREATE INDEX ix_source_sync_item_project_id ON source_sync_item (project_id)" in sql
    assert "ALTER TABLE" not in sql and "UPDATE" not in sql


def test_downgrade_drops_the_indexes_then_the_table():
    sql = _sql_of("downgrade")
    assert sql.index("DROP INDEX ix_source_sync_item_sync_id") < sql.index("DROP TABLE source_sync_item")
    assert sql.index("DROP INDEX ix_source_sync_item_project_id") < sql.index("DROP TABLE source_sync_item")


def test_migration_exports_the_four_alembic_names():
    module = _load()
    assert set(module.__all__) == {"revision", "down_revision", "branch_labels", "depends_on"}
    for name in module.__all__:
        assert hasattr(module, name)


def test_migration_follows_0006_and_matches_the_model():
    module = _load()
    assert module.down_revision == "0006_catalog_item_search" and module.revision == "0007_source_sync_item"
    upgrade_sql = _sql_of("upgrade")
    assert _model_ddl(CreateTable(TABLE)).rstrip(";") in upgrade_sql
    for index in TABLE.indexes:
        assert _model_ddl(CreateIndex(index)).rstrip(";") in upgrade_sql
    assert {column.name for column in TABLE.columns} == {
        "id", "sync_id", "item_key", "name", "version", "url", "project_id",
    }
    assert TABLE.c.version.nullable is True and TABLE.c.item_key.nullable is False
