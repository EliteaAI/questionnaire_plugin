"""Migration 0005 adds run.context_snapshot and config_version.overall_context_version_ids.

The full chain cannot run on SQLite (the first revision uses PostgreSQL defaults), so the
test runs upgrade() and downgrade() of revision 0005 in offline mode and checks the
PostgreSQL SQL they write."""

import importlib.util
import io
import pathlib

from alembic.migration import MigrationContext
from alembic.operations import Operations
from plugins.questionnaire_plugin.core.db import models

VERSIONS = pathlib.Path(models.__file__).parent / "migrations" / "versions"


def _load():
    spec = importlib.util.spec_from_file_location("migration_0005", VERSIONS / "0005_context_snapshot.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sql_of(step):
    buffer = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer})
    with Operations.context(context):
        getattr(_load(), step)()
    return " ".join(buffer.getvalue().split())


def test_upgrade_copies_the_overall_id_before_dropping_the_column():
    sql = _sql_of("upgrade")
    assert "ALTER TABLE run ADD COLUMN context_snapshot JSONB DEFAULT '{}' NOT NULL" in sql
    assert "ALTER TABLE config_version ADD COLUMN overall_context_version_ids JSONB DEFAULT '[]' NOT NULL" in sql
    copy = sql.index("UPDATE config_version SET overall_context_version_ids = jsonb_build_array(overall_context_version_id)")
    assert "WHERE overall_context_version_id IS NOT NULL" in sql
    assert copy < sql.index("ALTER TABLE config_version DROP COLUMN overall_context_version_id")


def test_downgrade_restores_the_first_id_before_dropping_the_list():
    sql = _sql_of("downgrade")
    assert "ALTER TABLE config_version ADD COLUMN overall_context_version_id BIGINT" in sql
    assert "FOREIGN KEY(overall_context_version_id) REFERENCES context_version (id) ON DELETE SET NULL" in sql
    restore = sql.index("SET overall_context_version_id = (overall_context_version_ids ->> 0)::bigint")
    assert restore < sql.index("DROP COLUMN overall_context_version_ids")
    assert "ALTER TABLE run DROP COLUMN context_snapshot" in sql


def test_migration_follows_0004_and_matches_the_models():
    module = _load()
    assert module.down_revision == "0004_run_queued_at" and module.revision == "0005_context_snapshot"
    assert models.Run.__table__.c.context_snapshot.nullable is False
    version = models.ConfigVersion.__table__.c
    assert version.overall_context_version_ids.nullable is False
    assert "overall_context_version_id" not in version
