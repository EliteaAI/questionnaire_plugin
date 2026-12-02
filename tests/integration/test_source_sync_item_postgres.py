"""Real PostgreSQL: migration 0007 upgrades and downgrades, and a deleted sync takes its item rows.
Needs QUESTIONNAIRE_TEST_DATABASE_URL."""

import os

import pytest
from plugins.questionnaire_plugin.core.db.base import (
    make_engine,
    make_session_factory,
    utcnow,
)
from plugins.questionnaire_plugin.core.db.migrate import downgrade_base, upgrade_head
from plugins.questionnaire_plugin.core.db.models import (
    Source,
    SourceSync,
    SourceSyncItem,
)
from sqlalchemy import inspect, select, text

DB_URL = os.environ.get("QUESTIONNAIRE_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.integration

if not DB_URL:
    pytest.skip("QUESTIONNAIRE_TEST_DATABASE_URL not set", allow_module_level=True)


@pytest.fixture
def pg():
    engine = make_engine(DB_URL)
    downgrade_base(DB_URL)
    upgrade_head(DB_URL)
    yield engine, make_session_factory(engine)
    downgrade_base(DB_URL)
    engine.dispose()


def test_upgrade_creates_the_table_with_its_indexes(pg):
    engine, _ = pg
    inspector = inspect(engine)
    assert "source_sync_item" in inspector.get_table_names()
    indexed = {tuple(index["column_names"]) for index in inspector.get_indexes("source_sync_item")}
    assert ("sync_id",) in indexed and ("project_id",) in indexed


def test_deleting_a_sync_deletes_its_items(pg):
    _, factory = pg
    with factory() as session:
        source = Source(project_id=1, name="Lib", type="uploaded_files", scope={})
        session.add(source)
        session.flush()
        sync = SourceSync(project_id=1, source_id=source.id, trigger="run", started_at=utcnow())
        session.add(sync)
        session.flush()
        session.add(SourceSyncItem(project_id=1, sync_id=sync.id, item_key="a.docx", name="a.docx", version="3"))
        session.flush()
        session.execute(text("DELETE FROM source_sync WHERE id = :id"), {"id": sync.id})
        assert session.scalars(select(SourceSyncItem)).all() == []
        session.rollback()


def test_downgrade_drops_the_table(pg):
    engine, _ = pg
    downgrade_base(DB_URL)
    assert "source_sync_item" not in inspect(engine).get_table_names()
