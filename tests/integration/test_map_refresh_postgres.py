"""Real PostgreSQL: two workers never claim one map refresh, or one source, twice. Needs
QUESTIONNAIRE_TEST_DATABASE_URL."""

import datetime as dt
import os

import pytest
from plugins.questionnaire_plugin.core.db.base import (
    make_engine,
    make_session_factory,
    utcnow,
)
from plugins.questionnaire_plugin.core.db.migrate import downgrade_base, upgrade_head
from plugins.questionnaire_plugin.core.db.models import Source, SourceSync
from plugins.questionnaire_plugin.core.sources.knowledge_map import claim_map_refresh

DB_URL = os.environ.get("QUESTIONNAIRE_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.integration

if not DB_URL:
    pytest.skip("QUESTIONNAIRE_TEST_DATABASE_URL not set", allow_module_level=True)


@pytest.fixture
def pg():
    engine = make_engine(DB_URL)
    downgrade_base(DB_URL)
    upgrade_head(DB_URL)
    yield make_session_factory(engine)
    engine.dispose()


def _due(sf, count):
    with sf() as s:
        source = Source(project_id=1, name="map claim", type="uploaded_files", scope={})
        s.add(source)
        s.flush()
        rows = [SourceSync(project_id=1, source_id=source.id, trigger="manual", status="finished",
                           started_at=utcnow(), map_state="due") for _ in range(count)]
        s.add_all(rows)
        s.commit()
        return [row.id for row in rows]


def test_a_row_claimed_in_an_open_transaction_is_not_claimed_by_another_worker(pg):
    (row,) = _due(pg, 1)
    with pg() as first, pg() as second:
        assert claim_map_refresh(first).sync_id == row
        assert claim_map_refresh(second) is None
        first.commit()
        second.rollback()
        assert claim_map_refresh(second) is None


def test_a_source_whose_running_claim_is_being_renewed_is_left_alone(pg):
    running, due = _due(pg, 2)
    with pg() as s:
        row = s.get(SourceSync, running)
        row.map_state, row.map_claimed_at = "running", utcnow() - dt.timedelta(hours=1)
        s.commit()
    with pg() as renewing, pg() as claiming:
        renewing.get(SourceSync, running).map_claimed_at = utcnow()
        renewing.flush()
        assert claim_map_refresh(claiming) is None
        renewing.commit()
        claiming.rollback()
    with pg() as s:
        assert s.get(SourceSync, due).map_state == "due"


def test_two_due_rows_of_one_source_are_never_refreshed_at_once(pg):
    older, newer = _due(pg, 2)
    with pg() as first, pg() as second:
        assert claim_map_refresh(first).sync_id == newer
        assert claim_map_refresh(second) is None
        first.commit()
        second.rollback()
    with pg() as s:
        assert [s.get(SourceSync, row).map_state for row in (older, newer)] == ["skipped", "running"]
