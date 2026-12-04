"""Migration 0010 adds the run history columns, and the model, the run body and the filter parser read them.

The full chain cannot run on SQLite (the first revision uses PostgreSQL defaults), so upgrade() and downgrade() of
revision 0010 run alone here: in offline mode for the PostgreSQL SQL, and on one bare SQLite table for what happens
to rows that already exist. The other tests read and write the columns through the model."""

import datetime as dt
import importlib.util
import io
import json
import pathlib

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from plugins.questionnaire_plugin.core.db import migrate, models
from plugins.questionnaire_plugin.core.db.scoped import scoped_select
from plugins.questionnaire_plugin.core.runs import history, lifecycle
from plugins.questionnaire_plugin.core.runs.serialize import (
    ValidationFailure,
    run_to_dict,
    validate_new_run,
)
from plugins.questionnaire_plugin.core.sources.service import MAX_ID
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.dialects import postgresql

VERSIONS = pathlib.Path(models.__file__).parent / "migrations" / "versions"
NEW_COLUMNS = {"cloned_from_id", "started_by_name", "file_names"}


def _load():
    spec = importlib.util.spec_from_file_location("migration_0010", VERSIONS / "0010_run_history.py")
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


def _insert(connection, run_id, files, parent=None):
    connection.execute(text("INSERT INTO run (id, name, files, parent_run_id) VALUES (:id, :name, :files, :parent)"),
                       {"id": run_id, "name": f"run {run_id}", "files": json.dumps(files), "parent": parent})


def test_upgrade_adds_the_history_columns_and_backfills_link_and_file_names(sqlite_url):
    engine = create_engine(sqlite_url)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE run (id INTEGER PRIMARY KEY, name TEXT, files JSON, parent_run_id INTEGER)"))
            _insert(connection, 1, [{"name": "Security Questions.XLSX", "size": 10}, {"name": "überblick.docx"}])
            _insert(connection, 2, [{"name": "copy.pdf"}], parent=1)
            _insert(connection, 3, [])
            # entries that the upload route never stores: no name, a number as a name, a list instead of an object
            _insert(connection, 4, [{"size": 1}, {"name": 7}, ["x.xlsx"], {"name": "Kept.pdf"}])
            connection.execute(text("INSERT INTO run (id, name, files) VALUES (5, 'not a list', '{\"name\": \"a.pdf\"}')"))

        _apply(engine, "upgrade")
        assert NEW_COLUMNS <= _run_columns(engine)
        with engine.connect() as connection:
            rows = {row["id"]: dict(row) for row in connection.execute(
                text("SELECT id, cloned_from_id, started_by_name, file_names FROM run")).mappings()}
        assert rows[1] == {"id": 1, "cloned_from_id": None, "started_by_name": None,
                           "file_names": "security questions.xlsx\nüberblick.docx"}
        assert rows[2]["cloned_from_id"] == 1 and rows[2]["file_names"] == "copy.pdf"
        assert rows[3]["file_names"] is None
        assert rows[4]["file_names"] == "kept.pdf"
        assert rows[5]["file_names"] is None
        assert all(row["started_by_name"] is None for row in rows.values())

        _apply(engine, "downgrade")
        assert not NEW_COLUMNS & _run_columns(engine)
        with engine.connect() as connection:
            assert connection.execute(text("SELECT count(*) FROM run")).scalar_one() == 5

        _apply(engine, "upgrade")
        assert NEW_COLUMNS <= _run_columns(engine)
    finally:
        engine.dispose()


def test_upgrade_sql_for_postgresql_and_downgrade_drop_the_columns():
    sql = _sql_of("upgrade")
    assert sql.count("ADD COLUMN") == 3
    assert "ALTER TABLE run ADD COLUMN cloned_from_id BIGINT;" in sql
    assert "ALTER TABLE run ADD COLUMN started_by_name VARCHAR(255);" in sql
    assert "ALTER TABLE run ADD COLUMN file_names TEXT;" in sql
    assert "UPDATE run SET cloned_from_id = parent_run_id WHERE parent_run_id IS NOT NULL;" in sql
    assert "jsonb_array_elements(" in sql and "string_agg(lower(item.element ->> 'name')" in sql
    assert "json_each" not in sql and "DROP" not in sql
    down = _sql_of("downgrade")
    assert down.count("DROP COLUMN") == 3
    for column in NEW_COLUMNS:
        assert f"ALTER TABLE run DROP COLUMN {column};" in down
    assert "ADD COLUMN" not in down and "DROP TABLE" not in down


def test_migration_follows_0009_and_is_on_the_path_to_the_one_head():
    module = _load()
    assert module.revision == "0010_run_history" and module.down_revision == "0009_review_revision"
    script = ScriptDirectory.from_config(migrate.alembic_config("sqlite://"))
    assert script.get_revision(module.revision).down_revision == module.down_revision
    heads = script.get_heads()
    assert len(heads) == 1
    # A later revision may sit on top, so the check is that this one is on the path to the head.
    assert module.revision in {rev.revision for rev in script.walk_revisions(base="base", head=heads[0])}
    assert sorted(module.__all__) == ["branch_labels", "depends_on", "down_revision", "revision"]


def test_model_columns_match_the_migration():
    table = models.Base.metadata.tables["run"]
    assert str(table.c.cloned_from_id.type.compile(dialect=postgresql.dialect())) == "BIGINT"
    assert str(table.c.started_by_name.type.compile(dialect=postgresql.dialect())) == "VARCHAR(255)"
    assert str(table.c.file_names.type.compile(dialect=postgresql.dialect())) == "TEXT"
    for name in NEW_COLUMNS:
        assert table.c[name].nullable is True and not table.c[name].foreign_keys


def test_run_body_tells_a_clone_whose_original_was_deleted(session_factory):
    with session_factory() as session:
        original = models.Run(project_id=1, name="original")
        session.add(original)
        session.flush()
        clone = models.Run(project_id=1, name="clone", parent_run_id=original.id, cloned_from_id=original.id,
                           relation=lifecycle.CLONE_RELATION, started_by=5, started_by_name="Jürgen Müller")
        plain = models.Run(project_id=1, name="plain")
        session.add_all([clone, plain])
        session.commit()
        original_id, clone_id, plain_id = original.id, clone.id, plain.id
    with session_factory() as session:
        before = run_to_dict(session.get(models.Run, clone_id))
        assert (before["cloned_from_id"], before["parent_deleted"], before["started_by_name"]) == (
            original_id, False, "Jürgen Müller")
        session.delete(session.get(models.Run, original_id))
        session.commit()
    with session_factory() as session:
        after = run_to_dict(session.get(models.Run, clone_id))
        assert (after["parent_run_id"], after["cloned_from_id"], after["parent_deleted"]) == (None, original_id, True)
        body = run_to_dict(session.get(models.Run, plain_id))
        assert (body["cloned_from_id"], body["parent_deleted"], body["started_by_name"]) == (None, False, None)


@pytest.mark.parametrize("extra", [{"config_version": 2}, {"config_version": MAX_ID}], ids=["two", "max"])
def test_new_run_body_takes_a_config_version_with_a_config(extra):
    assert validate_new_run({"name": "A", "config_id": 3, **extra})["config_version"] == extra["config_version"]
    assert validate_new_run({"name": "A", "config_id": 3})["config_version"] is None


@pytest.mark.parametrize("bad", [0, -1, MAX_ID + 1, True, 1.5, "2", [2]], ids=lambda v: repr(v))
def test_new_run_body_refuses_a_bad_config_version(bad):
    with pytest.raises(ValidationFailure, match="config_version"):
        validate_new_run({"name": "A", "config_id": 3, "config_version": bad})


def test_new_run_body_refuses_a_config_version_without_a_config():
    with pytest.raises(ValidationFailure, match="config_version needs config_id"):
        validate_new_run({"name": "A", "config_version": 2})


def test_state_groups_hold_every_status_once_except_a_draft():
    grouped = [status for group in history.STATE_GROUPS.values() for status in group]
    assert sorted(grouped) == sorted(lifecycle.ALL_STATUSES - {lifecycle.DRAFT})


def test_no_filter_key_gives_an_empty_filter():
    assert history.parse_run_filters({}) == history.RunFilters()
    assert history.parse_run_filters({"state": "", "config_id": "", "from": "", "q": "   "}) == history.RunFilters()
    assert history.run_filter_criteria(history.RunFilters(), 1) == []


def test_filters_take_good_values():
    parsed = history.parse_run_filters({"state": "waiting", "status": "failed", "config_id": "7", "started_by": str(MAX_ID),
                                        "from": "2026-12-01", "to": "2026-12-01", "q": "  Käse_%  "})
    assert parsed == history.RunFilters(
        statuses=history.STATE_GROUPS["waiting"], status="failed", config_id=7, started_by=MAX_ID,
        date_from=dt.date(2026, 12, 1), date_to=dt.date(2026, 12, 1), query="Käse_%")
    assert history.parse_run_filters({"q": "x" * history.MAX_SEARCH_CHARS}).query == "x" * history.MAX_SEARCH_CHARS


@pytest.mark.parametrize("args", [
    {"state": "draft"}, {"state": "Finished"}, {"status": "nope"},
    {"config_id": "0"}, {"config_id": str(MAX_ID + 1)}, {"config_id": "-1"}, {"config_id": "+1"}, {"config_id": "1_0"},
    {"config_id": "true"}, {"config_id": " 1"}, {"config_id": "١٢"}, {"started_by": "9" * 400}, {"started_by": "1.5"},
    {"from": "2026-13-01"}, {"from": "20261201"}, {"from": "2026-1-1"}, {"to": "0000-01-01"}, {"to": "٢٠٢٦-١٢-٠١"},
    {"from": "2026-12-02", "to": "2026-12-01"},
    {"q": "x" * (history.MAX_SEARCH_CHARS + 1)}, {"q": "a\x00b"}, {"q": "a\tb"}, {"q": "\ud800"}, {"q": "a￿b"},
], ids=lambda a: repr(a)[:40])
def test_filters_refuse_bad_values_with_a_fixed_text(args):
    with pytest.raises(ValidationFailure) as refused:
        history.parse_run_filters(args)
    assert refused.value.message == str(refused.value) and "Traceback" not in refused.value.message


def test_criteria_run_in_sql_and_never_read_questions(session_factory):
    day = dt.datetime(2026, 12, 1, 23, 59, tzinfo=dt.UTC)
    with session_factory() as session:
        config = models.Config(project_id=1, name="Vendor Review", current_version=0)
        other_project_config = models.Config(project_id=2, name="Vendor Review", current_version=0)
        session.add_all([config, other_project_config])
        session.flush()
        runs = {
            "name": models.Run(project_id=1, name="Zürich 100%", status="finished", started_at=day, created_at=day),
            "file": models.Run(project_id=1, name="b", file_names=history.file_names_of([{"name": "A_B.xlsx"}]),
                               status="failed", created_at=day),
            "starter": models.Run(project_id=1, name="c", started_by=4, started_by_name="Jürgen", status="paused",
                                  created_at=day),
            "config": models.Run(project_id=1, name="d", config_id=config.id, status="queued", created_at=day),
            "foreign": models.Run(project_id=2, name="Zürich 100%", config_id=other_project_config.id, status="finished",
                                  created_at=day),
            "draft": models.Run(project_id=1, name="e", status="draft", created_at=day),
            # started a month before its creation date: the range reads the start first
            "old": models.Run(project_id=1, name="f", status="finished", created_at=day,
                              started_at=dt.datetime(2026, 11, 15, 8, 0, tzinfo=dt.UTC)),
        }
        session.add_all(runs.values())
        session.flush()
        session.add(models.RunQuestion(project_id=1, run_id=runs["draft"].id, ordinal=1, text_original="Is Zürich secret?"))
        session.commit()
        ids = {key: run.id for key, run in runs.items()}

        def found(**args):
            filters = history.parse_run_filters(args)
            hit = {row.id for row in session.execute(
                scoped_select(models.Run, 1, *history.run_filter_criteria(filters, 1))).scalars()}
            return {key for key, run_id in ids.items() if run_id in hit}

        everyone = {"name", "file", "starter", "config", "draft", "old"}
        assert found() == everyone
        # SQLite lower() changes ASCII letters only, so the case test uses a name that starts with an ASCII capital
        assert found(q="zürich") == {"name"} and found(q="ZÜRICH") == {"name"}
        assert found(q="100%") == {"name"} and found(q="%") == {"name"} and found(q="_") == {"file"}
        assert found(q="a_b") == {"file"} and found(q="axb") == set()
        assert found(q="jürgen") == {"starter"}
        assert found(q="vendor") == {"config"}
        assert found(q="secret") == set()
        assert found(state="running") == {"config"} and found(state="finished") == {"name", "old"}
        assert found(state="paused", started_by="4") == {"starter"} and found(started_by="5") == set()
        assert found(config_id=str(config.id)) == {"config"}
        assert found(**{"from": "2026-12-01", "to": "2026-12-01"}) == everyone - {"old"}
        assert found(to="2026-11-15") == {"old"} and found(to="2026-11-14") == set()
        assert found(**{"from": "2026-12-02"}) == set() and found(**{"from": "2026-11-15"}) == everyone


@pytest.mark.parametrize("files, expected", [
    ([{"name": "A.XLSX"}, {"name": "Äb.docx"}], "a.xlsx\näb.docx"),
    ([], ""), (None, ""), ({"name": "a"}, ""), ("a.xlsx", ""),
    ([{"size": 1}, {"name": 5}, "x", None, {"name": "ok.pdf"}], "ok.pdf"),
    ([{"name": "ǅ.pdf"}, {"name": "ok.pdf"}], "ǆ.pdf\nok.pdf"),
], ids=["names", "empty", "none", "object", "string", "skips-bad-entries", "title-case-letter"])
def test_file_names_are_lower_case_one_per_line(files, expected):
    assert history.file_names_of(files) == expected
