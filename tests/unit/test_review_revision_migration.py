"""Migration 0009 adds run.review_revision, the count of accepted changes to the questions under review.

The full chain cannot run on SQLite (the first revision uses PostgreSQL defaults), so upgrade() and downgrade() of
revision 0009 run alone here: in offline mode for the PostgreSQL SQL, and on one bare SQLite table for what happens
to rows that already exist. The last test reads and writes the column through the model."""

import importlib.util
import io
import pathlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from plugins.questionnaire_plugin.core.db import migrate, models
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.dialects import postgresql

VERSIONS = pathlib.Path(models.__file__).parent / "migrations" / "versions"


def _load():
    spec = importlib.util.spec_from_file_location("migration_0009", VERSIONS / "0009_review_revision.py")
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


def _run_columns(engine):
    return {column["name"] for column in inspect(engine).get_columns("run")}


def test_upgrade_adds_a_revision_column_with_a_default_of_zero_and_a_nullable_language():
    sql = _sql_of("upgrade")
    assert sql.count("ADD COLUMN") == 2
    assert "ALTER TABLE run ADD COLUMN review_revision INTEGER DEFAULT '0' NOT NULL;" in sql
    assert "ALTER TABLE run ADD COLUMN review_language VARCHAR(16);" in sql
    assert "UPDATE" not in sql and "DROP" not in sql


def test_downgrade_drops_those_two_columns_and_nothing_else():
    sql = _sql_of("downgrade")
    assert sql.count("DROP COLUMN") == 2
    assert "ALTER TABLE run DROP COLUMN review_revision;" in sql
    assert "ALTER TABLE run DROP COLUMN review_language;" in sql
    assert "ADD COLUMN" not in sql and "DROP TABLE" not in sql


def test_migration_follows_0008_and_leaves_one_head():
    module = _load()
    assert module.revision == "0009_review_revision" and module.down_revision == "0008_question_review"
    script = ScriptDirectory.from_config(migrate.alembic_config("sqlite://"))
    assert script.get_revision(module.revision).down_revision == module.down_revision
    heads = script.get_heads()
    assert len(heads) == 1
    # A later revision may sit on top, so the check is that this one is on the path to the head.
    assert module.revision in {rev.revision for rev in script.walk_revisions(base="base", head=heads[0])}


def test_migration_exports_exactly_the_names_alembic_reads():
    module = _load()
    # A list, because code analysis reads no other form of __all__ as a set of exports.
    assert isinstance(module.__all__, list)
    assert sorted(module.__all__) == ["branch_labels", "depends_on", "down_revision", "revision"]
    assert all(hasattr(module, name) for name in module.__all__)


def test_model_column_matches_the_migration():
    column = models.Base.metadata.tables["run"].c.review_revision
    assert str(column.type.compile(dialect=postgresql.dialect())) == "INTEGER"
    assert column.nullable is False
    assert column.default.arg == 0 and str(column.server_default.arg) == "0"
    language = models.Base.metadata.tables["run"].c.review_language
    assert str(language.type.compile(dialect=postgresql.dialect())) == "VARCHAR(16)"
    assert language.nullable is True and language.default is None and language.server_default is None


def test_existing_rows_get_zero_and_survive_downgrade_and_a_second_upgrade(sqlite_url):
    engine = create_engine(sqlite_url)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE run (id INTEGER PRIMARY KEY, name TEXT)"))
            connection.execute(text("INSERT INTO run (id, name) VALUES (1, 'old run')"))

        _apply(engine, "upgrade")
        with engine.connect() as connection:
            assert dict(connection.execute(text("SELECT * FROM run")).mappings().one()) == {
                "id": 1, "name": "old run", "review_revision": 0, "review_language": None}
        # A replica that still runs the old code inserts no revision and must still succeed.
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO run (id, name) VALUES (2, 'old code')"))
        with engine.connect() as connection:
            assert connection.execute(text("SELECT review_revision FROM run WHERE id = 2")).scalar_one() == 0

        _apply(engine, "downgrade")
        assert not {"review_revision", "review_language"} & _run_columns(engine)
        with engine.connect() as connection:
            assert connection.execute(text("SELECT count(*) FROM run")).scalar_one() == 2

        _apply(engine, "upgrade")
        assert {"review_revision", "review_language"} <= _run_columns(engine)
    finally:
        engine.dispose()


def test_a_new_run_starts_at_zero_and_keeps_a_stored_revision(session_factory):
    with session_factory() as session:
        fresh = models.Run(project_id=1, name="fresh run")
        counted = models.Run(project_id=1, name="counted run", review_revision=2_000_000_000)
        session.add_all([fresh, counted])
        session.commit()
        fresh_id, counted_id = fresh.id, counted.id
    with session_factory() as session:
        assert session.get(models.Run, fresh_id).review_revision == 0
        assert session.get(models.Run, counted_id).review_revision == 2_000_000_000
