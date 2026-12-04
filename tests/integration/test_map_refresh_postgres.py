"""Real PostgreSQL: two workers never claim one map refresh, or one source, twice. Needs
QUESTIONNAIRE_TEST_DATABASE_URL."""

import datetime as dt
import os
import threading

import pytest
from plugins.questionnaire_plugin.core.db.base import (
    make_engine,
    make_session_factory,
    utcnow,
)
from plugins.questionnaire_plugin.core.db.migrate import downgrade_base, upgrade_head
from plugins.questionnaire_plugin.core.db.models import CatalogItem, Source, SourceSync
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.platform.llm import FakeLlmClient
from plugins.questionnaire_plugin.core.sources.knowledge_map import (
    claim_map_refresh,
    refresh_source_map,
)
from sqlalchemy import event, text

DB_URL = os.environ.get("QUESTIONNAIRE_TEST_DATABASE_URL", "")
TOPICS = '{"topics": [{"label": "Backups", "summary": "Nightly.", "chunks": [1]}]}'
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


def test_the_claim_poll_reads_the_partial_index_of_a_long_sync_history(pg):
    (row,) = _due(pg, 1)
    with pg() as s:
        source_id = s.get(SourceSync, row).source_id
        s.add_all([SourceSync(project_id=1, source_id=source_id, trigger="manual", status="finished",
                              started_at=utcnow()) for _ in range(5000)])
        s.commit()
        s.execute(text("ANALYZE source_sync"))
        s.commit()
    statements = []
    with pg() as s:
        connection = s.connection()
        event.listen(connection, "before_cursor_execute",
                     lambda conn, cur, sql, parameters, *rest: statements.append((sql, parameters)))
        assert claim_map_refresh(s).sync_id == row
        sql, parameters = statements[0]
        plan = "\n".join(line for (line,) in connection.exec_driver_sql("EXPLAIN " + sql, parameters))
    assert "ix_source_sync_map_due" in plan, plan


@pytest.mark.parametrize("removed", [False, True], ids=["item-write", "removed-item-cleanup"])
def test_metadata_that_a_sync_commits_while_the_refresh_writes_the_item_is_kept(pg, removed):
    platform = FakePlatformClient(search_results=[{"page_content": "text", "metadata": {"chunk_id": "c1"}, "score": 1.0}])
    toolkit = platform.create_toolkit(1, toolkit_type="artifact", name="t", settings={})
    with pg() as s:
        source = Source(project_id=1, name="item lock", type="uploaded_files", scope={}, toolkit_id=toolkit["id"],
                        index_name="qsrc1")
        s.add(source)
        s.flush()
        item = CatalogItem(project_id=1, source_id=source.id, item_key="a.txt", kind="file", name="a.txt", version="v1",
                           metadata_={"map": {}} if removed else {}, removed_at=utcnow() if removed else None)
        s.add_all([item, SourceSync(project_id=1, source_id=source.id, trigger="manual", status="finished",
                                    started_at=utcnow(), map_state="due")])
        s.commit()
        item_id = item.id
    with pg() as s:
        claim = claim_map_refresh(s)
        s.commit()
    writer = pg()
    commit = threading.Timer(1.0, writer.commit)

    def rewrite():
        row = writer.get(CatalogItem, item_id)
        row.metadata_, row.removed_at = {"doc_id": "new"}, None
        writer.flush()   # the row stays locked until the timer commits
        commit.start()

    def answer(_messages):
        if not removed:
            rewrite()
        return TOPICS

    try:
        if removed:
            rewrite()
        report = refresh_source_map(pg, claim, platform, FakeLlmClient(answer))
    finally:
        commit.join(10)
        writer.close()
    assert (report["state"], report["items_refreshed"]) == ("done", 1)
    with pg() as s:
        metadata = s.get(CatalogItem, item_id).metadata_
    assert metadata["doc_id"] == "new" and "map" in metadata


def test_two_due_rows_of_one_source_are_never_refreshed_at_once(pg):
    older, newer = _due(pg, 2)
    with pg() as first, pg() as second:
        assert claim_map_refresh(first).sync_id == newer
        assert claim_map_refresh(second) is None
        first.commit()
        second.rollback()
    with pg() as s:
        assert [s.get(SourceSync, row).map_state for row in (older, newer)] == ["skipped", "running"]
