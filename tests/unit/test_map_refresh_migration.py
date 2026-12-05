"""Migration 0010 adds the map refresh mark to source_sync and keeps one catalog relation per pair and kind.

The full chain cannot run on SQLite (the first revision uses PostgreSQL defaults), so upgrade() and downgrade() of
revision 0010 run alone here: in offline mode for the PostgreSQL SQL, and on two bare SQLite tables for what happens
to rows that already exist."""

import importlib.util
import io
import pathlib

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from plugins.questionnaire_plugin.core.db import migrate, models
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

VERSIONS = pathlib.Path(models.__file__).parent / "migrations" / "versions"
COLUMNS = {"map_state", "map_claimed_at", "map_credential"}
RELATION = "INSERT INTO catalog_relation (id, from_item_id, to_item_id, kind) VALUES ({}, 1, 2, '{}')"


def _load():
    spec = importlib.util.spec_from_file_location("migration_0010", VERSIONS / "0010_map_refresh.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sql_of(step):
    buffer = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer})
    with Operations.context(context):
        getattr(_load(), step)()
    return " ".join(buffer.getvalue().split())


def _apply(engine, step):
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), step)()


def _columns(engine):
    return {column["name"] for column in inspect(engine).get_columns("source_sync")}


def test_upgrade_adds_three_nullable_columns_a_partial_index_and_a_unique_relation():
    sql = _sql_of("upgrade")
    assert "ALTER TABLE source_sync ADD COLUMN map_state VARCHAR(16);" in sql
    assert "ALTER TABLE source_sync ADD COLUMN map_claimed_at TIMESTAMP WITH TIME ZONE;" in sql
    assert "ALTER TABLE source_sync ADD COLUMN map_credential BYTEA;" in sql
    assert "CREATE INDEX ix_source_sync_map_due ON source_sync (map_state) WHERE map_state IN ('due', 'running');" in sql
    assert ("ALTER TABLE catalog_relation ADD CONSTRAINT uq_catalog_relation_from_to_kind "
            "UNIQUE (from_item_id, to_item_id, kind);") in sql
    assert "DROP" not in sql and "UPDATE" not in sql


def test_downgrade_drops_what_the_upgrade_added():
    sql = _sql_of("downgrade")
    assert sql.count("DROP COLUMN") == 3
    assert "ALTER TABLE catalog_relation DROP CONSTRAINT uq_catalog_relation_from_to_kind;" in sql
    assert "DROP INDEX ix_source_sync_map_due;" in sql and "DROP TABLE" not in sql


def test_migration_follows_0009_and_leaves_one_head():
    module = _load()
    assert module.revision == "0010_map_refresh" and module.down_revision == "0009_review_revision"
    script = ScriptDirectory.from_config(migrate.alembic_config("sqlite://"))
    heads = script.get_heads()
    assert len(heads) == 1
    # A later revision may sit on top, so the check is that this one is on the path to the head.
    assert module.revision in {rev.revision for rev in script.walk_revisions(base="base", head=heads[0])}
    assert sorted(module.__all__) == ["branch_labels", "depends_on", "down_revision", "revision"]


def test_model_matches_the_migration():
    table = models.Base.metadata.tables["source_sync"]
    assert str(table.c.map_state.type.compile(dialect=postgresql.dialect())) == "VARCHAR(16)"
    assert all(table.c[name].nullable and table.c[name].default is None for name in COLUMNS)
    (index,) = [i for i in table.indexes if i.name == "ix_source_sync_map_due"]
    assert str(index.dialect_options["postgresql"]["where"]) == _load().DUE_ROWS == models.MAP_DUE_PREDICATE
    relation = models.Base.metadata.tables["catalog_relation"]
    unique = {c.name: [col.name for col in c.columns] for c in relation.constraints if c.name}
    assert unique[_load().UNIQUE_RELATION] == ["from_item_id", "to_item_id", "kind"]


def test_the_map_states_are_exports_of_the_models_module():
    # A list, because code analysis reads no other form of __all__ as a set of exports.
    assert isinstance(models.__all__, list)
    assert sorted(getattr(models, name) for name in models.__all__) == [
        "done", "due", "failed", "running", "skipped", "unchanged", "waiting"]


def test_old_rows_carry_no_mark_and_the_unique_relation_holds_until_the_downgrade(sqlite_url):
    engine = create_engine(sqlite_url)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE source_sync (id INTEGER PRIMARY KEY, status TEXT)"))
            connection.execute(text("INSERT INTO source_sync (id, status) VALUES (1, 'finished')"))
            connection.execute(text("CREATE TABLE catalog_relation (id INTEGER PRIMARY KEY, from_item_id INTEGER, "
                                    "to_item_id INTEGER, kind TEXT)"))

        _apply(engine, "upgrade")
        with engine.begin() as connection:
            assert dict(connection.execute(text("SELECT * FROM source_sync")).mappings().one()) == {
                "id": 1, "status": "finished", "map_state": None, "map_claimed_at": None, "map_credential": None}
            connection.execute(text(RELATION.format(1, "parent")))
            connection.execute(text(RELATION.format(2, "text_link")))
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(text(RELATION.format(3, "parent")))

        _apply(engine, "downgrade")
        assert not COLUMNS & _columns(engine)
        with engine.begin() as connection:
            connection.execute(text(RELATION.format(3, "parent")))
            connection.execute(text("DELETE FROM catalog_relation WHERE id = 3"))

        _apply(engine, "upgrade")
        assert COLUMNS <= _columns(engine)
    finally:
        engine.dispose()
