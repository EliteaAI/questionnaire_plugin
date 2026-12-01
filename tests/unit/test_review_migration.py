"""Migration 0007 adds the columns of the question review: a note per question, and the editor
lock and the group contexts of a run.

The full chain cannot run on SQLite (the first revision uses PostgreSQL defaults), so
upgrade() and downgrade() of revision 0007 run alone here: in offline mode for the
PostgreSQL SQL, and on two bare SQLite tables for what happens to rows that already exist.
The last tests read and write the new fields through the models."""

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

VERSIONS = pathlib.Path(models.__file__).parent / "migrations" / "versions"
COLUMNS = [
    ("run_question", "note", "TEXT", True),
    ("run", "review_editor_id", "INTEGER", True),
    ("run", "review_editor_name", "VARCHAR(255)", True),
    ("run", "review_lock_until", "TIMESTAMP WITH TIME ZONE", True),
    ("run", "review_group_contexts", "JSONB", False),
]
NAMES = {name for _table, name, _type, _nullable in COLUMNS}


def _load():
    spec = importlib.util.spec_from_file_location("migration_0007", VERSIONS / "0007_question_review.py")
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


def _column_names(engine):
    return {column["name"] for table in ("run", "run_question") for column in inspect(engine).get_columns(table)}


def test_upgrade_adds_the_review_columns_without_rewriting_rows():
    sql = _sql_of("upgrade")
    assert "ALTER TABLE run_question ADD COLUMN note TEXT;" in sql
    assert "ALTER TABLE run ADD COLUMN review_editor_id INTEGER;" in sql
    assert "ALTER TABLE run ADD COLUMN review_editor_name VARCHAR(255);" in sql
    assert "ALTER TABLE run ADD COLUMN review_lock_until TIMESTAMP WITH TIME ZONE;" in sql
    assert "ALTER TABLE run ADD COLUMN review_group_contexts JSONB DEFAULT '{}' NOT NULL;" in sql
    assert sql.count("ADD COLUMN") == len(COLUMNS)
    assert "UPDATE" not in sql and "DROP" not in sql


def test_downgrade_drops_the_review_columns_and_nothing_else():
    sql = _sql_of("downgrade")
    for table, name, _type, _nullable in COLUMNS:
        assert f"ALTER TABLE {table} DROP COLUMN {name};" in sql
    assert sql.count("DROP COLUMN") == len(COLUMNS)
    assert "ADD COLUMN" not in sql and "DROP TABLE" not in sql


def test_migration_follows_0006_and_leaves_one_head():
    module = _load()
    assert module.revision == "0007_question_review" and module.down_revision == "0006_catalog_item_search"
    script = ScriptDirectory.from_config(migrate.alembic_config("sqlite://"))
    assert script.get_revision(module.revision).down_revision == module.down_revision
    assert len(script.get_heads()) == 1


def test_migration_exports_exactly_the_names_alembic_reads():
    module = _load()
    # A list, because code analysis reads no other form of __all__ as a set of exports.
    assert isinstance(module.__all__, list)
    assert sorted(module.__all__) == ["branch_labels", "depends_on", "down_revision", "revision"]
    assert all(hasattr(module, name) for name in module.__all__)


@pytest.mark.parametrize(("table", "name", "type_sql", "nullable"), COLUMNS, ids=[column[1] for column in COLUMNS])
def test_model_column_matches_the_migration(table, name, type_sql, nullable):
    column = models.Base.metadata.tables[table].c[name]
    assert str(column.type.compile(dialect=postgresql.dialect())) == type_sql
    assert column.nullable is nullable


def test_existing_rows_survive_upgrade_downgrade_and_a_second_upgrade(sqlite_url):
    engine = create_engine(sqlite_url)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE run (id INTEGER PRIMARY KEY, name TEXT)"))
            connection.execute(text("CREATE TABLE run_question (id INTEGER PRIMARY KEY, text_original TEXT)"))
            connection.execute(text("INSERT INTO run (id, name) VALUES (1, 'old run')"))
            connection.execute(text("INSERT INTO run_question (id, text_original) VALUES (1, 'old question')"))

        _apply(engine, "upgrade")
        with engine.connect() as connection:
            run = connection.execute(text("SELECT * FROM run")).mappings().one()
            question = connection.execute(text("SELECT * FROM run_question")).mappings().one()
        assert dict(run) == {"id": 1, "name": "old run", "review_editor_id": None, "review_editor_name": None,
                             "review_lock_until": None, "review_group_contexts": "{}"}
        assert dict(question) == {"id": 1, "text_original": "old question", "note": None}

        _apply(engine, "downgrade")
        assert not NAMES & _column_names(engine)
        with engine.connect() as connection:
            assert connection.execute(text("SELECT name FROM run")).scalar_one() == "old run"
            assert connection.execute(text("SELECT text_original FROM run_question")).scalar_one() == "old question"

        _apply(engine, "upgrade")
        assert NAMES <= _column_names(engine)
    finally:
        engine.dispose()


def test_new_rows_start_unlocked_with_no_group_contexts_and_no_note(session_factory):
    with session_factory() as session:
        run = models.Run(project_id=1, name="new run")
        question = models.RunQuestion(project_id=1, run=run, ordinal=1, text_original="Is data encrypted?")
        session.add_all([run, question])
        session.commit()
        run_id, question_id = run.id, question.id
    with session_factory() as session:
        run = session.get(models.Run, run_id)
        assert run.review_group_contexts == {}
        assert (run.review_editor_id, run.review_editor_name, run.review_lock_until) == (None, None, None)
        assert session.get(models.RunQuestion, question_id).note is None


def test_review_values_with_non_ascii_text_read_back_unchanged(session_factory):
    note = "old note\nMerged numbers: 4.2, Ж-7"
    groups = {"Sécurité 🔒": [3, 1], "": []}
    with session_factory() as session:
        run = models.Run(project_id=1, name="reviewed run", review_editor_id=7, review_editor_name="Zoë Ångström",
                         review_group_contexts=groups)
        question = models.RunQuestion(project_id=1, run=run, ordinal=1, text_original="q", note=note)
        session.add_all([run, question])
        session.commit()
        run_id, question_id = run.id, question.id
    with session_factory() as session:
        run = session.get(models.Run, run_id)
        assert (run.review_editor_id, run.review_editor_name) == (7, "Zoë Ångström")
        assert run.review_group_contexts == groups
        assert session.get(models.RunQuestion, question_id).note == note
