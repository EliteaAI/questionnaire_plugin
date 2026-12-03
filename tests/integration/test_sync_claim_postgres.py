"""Real PostgreSQL: two callers that start one source at the same moment share one sync. Needs
QUESTIONNAIRE_TEST_DATABASE_URL."""

import os
import threading

import pytest
from plugins.questionnaire_plugin.core.db.base import make_engine, make_session_factory
from plugins.questionnaire_plugin.core.db.migrate import downgrade_base, upgrade_head
from plugins.questionnaire_plugin.core.db.models import Source, SourceSync
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.sources.service import (
    SourceService,
    SyncRunning,
    validate_new_source,
)

DB_URL = os.environ.get("QUESTIONNAIRE_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.integration
P = 1

if not DB_URL:
    pytest.skip("QUESTIONNAIRE_TEST_DATABASE_URL not set", allow_module_level=True)


@pytest.fixture
def pg():
    engine = make_engine(DB_URL)
    downgrade_base(DB_URL)
    upgrade_head(DB_URL)
    yield make_session_factory(engine)
    engine.dispose()


def _uploaded_source(pg, fake):
    service = SourceService(fake)
    with pg() as session:
        source = service.create_source(session, P, validate_new_source({"name": "Docs"}))
        session.commit()
        source_id = source.id
    with pg() as session:
        service.upload_file(P, session.get(Source, source_id), "a.pdf", b"x", "application/pdf")
    return source_id


@pytest.mark.parametrize("callers", [2, 4])
def test_callers_that_start_one_source_together_share_one_sync(pg, callers):
    fake = FakePlatformClient()
    source_id = _uploaded_source(pg, fake)
    barrier = threading.Barrier(callers)
    results: list[object] = []
    lock = threading.Lock()

    def caller():
        with pg() as session:
            service = SourceService(fake)
            source = session.get(Source, source_id)
            barrier.wait(timeout=10)
            try:
                outcome = service.start_sync(session, P, source, trigger="manual")
                session.commit()
            except SyncRunning as exc:
                session.rollback()
                outcome = exc
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=caller) for _ in range(callers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(results) == callers
    refused = [r for r in results if isinstance(r, SyncRunning)]
    started = [r for r in results if not isinstance(r, SyncRunning)]
    assert len(started) == 1 and len(refused) == callers - 1, results
    assert len([task for task in fake.started_tasks if task[0] == "index_data"]) == 1
    with pg() as session:
        assert session.query(SourceSync).filter_by(source_id=source_id).count() == 1
        assert session.get(Source, source_id).sync_state == "indexing"
