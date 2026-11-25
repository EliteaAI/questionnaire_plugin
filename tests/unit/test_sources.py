"""Sources service and API over the fake platform (PLAN.md §5.1 minimal, #7356/#7357)."""

import io

import pytest

from plugins.questionnaire_plugin.core.db.models import CatalogItem, Source, SourceSync
from plugins.questionnaire_plugin.core.platform.client import IndexMeta, ToolInvocation
from plugins.questionnaire_plugin.core.platform.errors import PlatformError
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.platform.roles import StaticRoleResolver
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.core.sources.service import (
    SourceError, SourceService, bucket_name, index_name, validate_file_name, validate_new_source,
)
from plugins.questionnaire_plugin.tests.conftest import make_plugin_app
from plugins.questionnaire_plugin.tests.unit.test_api_authz import ADMIN, EDITOR, P1, P2, SECRET, VIEWER, hdr

P = 1


def _source(sf, **kw):
    with sf() as s:
        src = Source(project_id=P, name=kw.pop("name", "Documents"), type="uploaded_files", scope={}, **kw)
        s.add(src); s.commit()
        return src.id


def test_names_and_validation():
    assert bucket_name(1, 7) == "questionnaire-1-src-7"
    assert index_name(42) == "qsrc42"
    assert validate_file_name("Handbook.pdf") == "Handbook.pdf"
    for bad in ("../x.pdf", "a/b.pdf", "x.exe", "", "evil\x00.pdf"):
        with pytest.raises(SourceError):
            validate_file_name(bad)
    assert validate_new_source({"name": " Lib "}) == {"name": "Lib", "type": "uploaded_files", "role": "primary",
                                                      "settings": {}}
    for bad in ({"name": ""}, {"name": "x", "type": "sharepoint_site"}, {"name": "x", "bogus": 1}, {"name": "x", "role": "boss"}, []):
        with pytest.raises(SourceError):
            validate_new_source(bad)


def test_ensure_toolkit_creates_once_and_reuses(session_factory):
    fake = FakePlatformClient()
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        row = service.ensure_toolkit(P, src)
        assert row["type"] == "artifact" and row["settings"]["bucket"] == "questionnaire-1-src-1"
        assert row["settings"]["pgvector_configuration"] == {"elitea_title": "fake-pgvector", "private": False}
        assert row["settings"]["embedding_model"] == "text-embedding-3-small"
        assert src.toolkit_id == row["id"] and src.index_name == "qsrc1"
        s.commit()
    with session_factory() as s:
        src = s.get(Source, sid)
        again = service.ensure_toolkit(P, src)
        assert again["id"] == src.toolkit_id
    assert sum(1 for m, _ in fake.calls if m == "create_toolkit") == 1


def test_ensure_toolkit_recreates_when_platform_lost_it(session_factory):
    fake = FakePlatformClient()
    sid = _source(session_factory, toolkit_id=999)
    with session_factory() as s:
        src = s.get(Source, sid)
        row = SourceService(fake).ensure_toolkit(P, src)
        assert src.toolkit_id == row["id"] != 999


def test_sync_lifecycle_fills_catalog_and_report(session_factory):
    fake = FakePlatformClient(index_states={1: ["in_progress", IndexMeta(state="completed", indexed=2, total=2, indexed_chunks=40)]})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        with pytest.raises(SourceError, match="no files"):
            service.start_sync(s, P, src, trigger="manual")
        service.upload_file(P, src, "a.pdf", b"%PDF-1", "application/pdf")
        service.upload_file(P, src, "b.pdf", b"%PDF-2", "application/pdf")
        outcome = service.start_sync(s, P, src, trigger="manual")
        s.commit()
        assert outcome.status == "running" and outcome.decision == "clean_reindex" and outcome.item_count == 2
        assert src.sync_state == "indexing" and src.sync_lock_until is not None
        tool, toolkit_id, params = fake.started_tasks[-1]
        assert tool == "index_data" and toolkit_id == src.toolkit_id
        assert params == {"index_name": "qsrc1", "clean_index": True, "progress_step": 10}
        with pytest.raises(SourceError, match="already running"):
            service.start_sync(s, P, src, trigger="manual")
        # first poll: still in progress
        assert service.refresh_sync(s, P, src).status == "running"
        # second poll: completed -> catalog + source_sync finished
        done = service.refresh_sync(s, P, src)
        s.commit()
        assert done.status == "finished" and done.item_count == 2
        assert src.sync_state == "idle" and src.item_count == 2 and src.status == "ok" and src.last_sync_at
        items = s.query(CatalogItem).filter_by(source_id=sid).order_by(CatalogItem.item_key).all()
        assert [i.item_key for i in items] == ["a.pdf", "b.pdf"] and all(i.kind == "file" for i in items)
        sync = s.query(SourceSync).one()
        assert sync.status == "finished" and sync.added == 2 and sync.report["indexed_chunks"] == 40
        # nothing running any more
        assert service.refresh_sync(s, P, src) is None
        # second sync is add_only and marks a removed file
        fake.delete_artifact(P, "questionnaire-1-src-1", "b.pdf")
        fake.index_states[1] = [IndexMeta(state="completed", indexed=1, total=1, indexed_chunks=20)]
        second = service.start_sync(s, P, src, trigger="run", run_id=None)
        assert second.decision == "add_only"
        assert params_clean(fake) is False
        service.refresh_sync(s, P, src); s.commit()
        removed = [i for i in s.query(CatalogItem).filter_by(source_id=sid) if i.removed_at]
        assert [i.item_key for i in removed] == ["b.pdf"]
        assert s.query(SourceSync).order_by(SourceSync.id.desc()).first().removed == 1


def params_clean(fake):
    return fake.started_tasks[-1][2]["clean_index"]


def test_failed_index_is_a_typed_error_not_silence(session_factory):
    fake = FakePlatformClient(index_states={1: [IndexMeta(state="failed", report={"error": "loader crashed"})]})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        service.start_sync(s, P, src, trigger="manual")
        out = service.refresh_sync(s, P, src)
        assert out.status == "failed" and "loader crashed" in out.message
        assert src.sync_state == "error" and src.status == "error" and "loader crashed" in src.error
        assert s.query(SourceSync).one().status == "failed"


def test_index_data_refusal_raises(session_factory):
    fake = FakePlatformClient(tool_results={"index_data": ToolInvocation(success=False, error="PGVector configuration is missing")})
    # async start returns a task id regardless; emulate a sync refusal by making the fake answer synchronously
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service = SourceService(fake)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        fake.fail_with = PlatformError("PGVector configuration is missing", status=400, kind="bad_request")
        fake.fail_on = {"test_toolkit_tool"}
        with pytest.raises(PlatformError):
            service.start_sync(s, P, src, trigger="manual")
        s.rollback()
        assert s.query(SourceSync).count() == 0


def test_wait_for_sync_polls_until_terminal(session_factory):
    fake = FakePlatformClient(index_states={1: ["in_progress", "in_progress", IndexMeta(state="partly_indexed", indexed=1, total=2, indexed_chunks=5)]})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        service.start_sync(s, P, src, trigger="run"); s.commit()
    slept = []
    out = service.wait_for_sync(session_factory, P, sid, poll_seconds=1, sleep=slept.append)
    assert out.status == "finished" and len(slept) == 2
    with session_factory() as s:
        assert s.get(Source, sid).status == "partial"



def test_takeover_with_transient_platform_error_keeps_the_sync_alive(session_factory):
    import datetime as dt
    from plugins.questionnaire_plugin.core.db.base import utcnow
    from plugins.questionnaire_plugin.core.sources import service as svc
    fake = FakePlatformClient(index_states={1: [IndexMeta(state="completed", indexed=1, total=1, indexed_chunks=3)]})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        service.start_sync(s, P, src, trigger="manual"); s.commit()
        sync = s.query(SourceSync).one()
        sync.status = "finalising"; sync.claimed_at = utcnow() - dt.timedelta(seconds=svc.STALL_SECONDS + 5); s.commit()
    fake.fail_with = PlatformError("upstream 503", status=503, kind="server_error", retryable=True)
    fake.fail_on = {"index_meta"}
    with session_factory() as s:
        out = service.refresh_sync(s, P, s.get(Source, sid)); s.commit()
        assert out.status == "running"
        assert s.query(SourceSync).one().status == "running"     # handed back to the normal poll, not failed
    fake.fail_on = set()
    with session_factory() as s:
        out = service.refresh_sync(s, P, s.get(Source, sid)); s.commit()
        assert out.status == "finished"
        assert s.get(Source, sid).status == "ok"


def test_wait_for_sync_timeout_while_another_process_finalises_says_timed_out(session_factory):
    from plugins.questionnaire_plugin.core.db.base import utcnow
    fake = FakePlatformClient(index_states={1: ["in_progress"] * 5})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        service.start_sync(s, P, src, trigger="run"); s.commit()
        sync = s.query(SourceSync).one()
        sync.status = "finalising"; sync.claimed_at = utcnow(); s.commit()   # a live claim held by another process

    out = service.wait_for_sync(session_factory, P, sid, poll_seconds=1, timeout_seconds=0, sleep=lambda _s: None)
    assert out.status == "timed_out"
    assert "timed out" in out.message and "indexed" not in out.message


def test_wait_for_sync_timeout_fails_the_sync_with_a_timeout_message(session_factory):
    fake = FakePlatformClient(index_states={1: ["in_progress"] * 5})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        service.start_sync(s, P, src, trigger="run"); s.commit()
    out = service.wait_for_sync(session_factory, P, sid, poll_seconds=1, timeout_seconds=0, sleep=lambda _s: None)
    assert out.status == "failed" and out.message.startswith("sync timed out")


# ----------------------------------------------------------------------------- API


@pytest.fixture
def app(session_factory, sqlite_url):
    settings = Settings(database_url=sqlite_url, ui_host_shared_secret=SECRET, platform_api_url="http://platform")
    roles = StaticRoleResolver({(P1, ADMIN): ["admin"], (P1, EDITOR): ["editor"], (P1, VIEWER): ["viewer"], (P2, ADMIN): ["admin"]})
    fake = FakePlatformClient(index_states={1: [IndexMeta(state="completed", indexed=1, total=1, indexed_chunks=3)]})
    flask_app, module = make_plugin_app(session_factory, settings, roles, platform=fake)
    flask_app.platform = fake
    return flask_app


def test_sources_api_flow_and_authorization(app):
    c = app.test_client()
    assert c.get("/backend/sources", headers=hdr(VIEWER)).get_json() == {"items": [], "total": 0, "limit": 50, "offset": 0}
    assert c.post("/backend/sources", json={"name": "Lib"}, headers=hdr(VIEWER)).status_code == 403
    assert c.post("/backend/sources", json={"name": "Lib", "x": 1}, headers=hdr(EDITOR)).status_code == 400
    created = c.post("/backend/sources", json={"name": "Lib"}, headers=hdr(EDITOR))
    assert created.status_code == 201
    sid = created.get_json()["id"]
    body = created.get_json()
    assert body["toolkit_id"] == 1 and body["upload"] == {
        "bucket": "questionnaire-1-src-1", "path": "/api/v2/artifacts/artifacts/default/1/questionnaire-1-src-1", "field": "file"}
    # the browser uploads to the platform bucket, then registers the names here
    fake = app.platform
    assert c.post(f"/backend/sources/{sid}/files", json={"files": []}, headers=hdr(EDITOR)).status_code == 400
    assert c.post(f"/backend/sources/{sid}/files", json={"files": [{"name": "evil.exe"}]}, headers=hdr(EDITOR)).status_code == 400
    assert c.post(f"/backend/sources/{sid}/files", json={"files": [{"name": "a.pdf"}]}, headers=hdr(EDITOR)).status_code == 400  # not in bucket
    fake.upload_artifact(P1, "questionnaire-1-src-1", "a.pdf", b"%PDF")
    ok = c.post(f"/backend/sources/{sid}/files", json={"files": [{"name": "a.pdf", "size": 4}]}, headers=hdr(EDITOR))
    assert ok.status_code == 201 and ok.get_json()["uploaded"] == [{"name": "a.pdf", "size": 4}]
    assert c.post(f"/backend/sources/{sid}/files", json={"files": [{"name": "a.pdf"}]}, headers=hdr(VIEWER)).status_code == 403
    detail = c.get(f"/backend/sources/{sid}", headers=hdr(VIEWER)).get_json()
    assert [f["name"] for f in detail["files"]] == ["a.pdf"]
    # sync
    assert c.post(f"/backend/sources/{sid}/sync", headers=hdr(VIEWER)).status_code == 403
    started = c.post(f"/backend/sources/{sid}/sync", headers=hdr(EDITOR))
    assert started.status_code == 202 and started.get_json()["sync"]["status"] == "running"
    assert c.post(f"/backend/sources/{sid}/sync", headers=hdr(EDITOR)).status_code == 409
    listed = c.get("/backend/sources", headers=hdr(EDITOR)).get_json()["items"][0]   # list refreshes the sync
    assert listed["sync_state"] == "idle" and listed["item_count"] == 1 and listed["status"] == "ok"
    syncs = c.get(f"/backend/sources/{sid}/syncs", headers=hdr(VIEWER)).get_json()["items"]
    assert syncs[0]["status"] == "finished" and syncs[0]["added"] == 1
    # foreign project and unauthenticated
    assert c.get(f"/backend/sources/{sid}", headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.post(f"/backend/sources/{sid}/sync", headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.post(f"/backend/sources/{sid}/files", json={"files": [{"name": "a.pdf"}]}, headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.get("/backend/sources", headers=hdr(ADMIN, project=P2)).get_json()["total"] == 0
    assert c.get("/backend/sources").status_code == 403
    assert c.get("/backend/sources", headers=hdr(13)).status_code == 403
    # delete: admin only, soft
    assert c.delete(f"/backend/sources/{sid}", headers=hdr(EDITOR)).status_code == 403
    assert c.delete(f"/backend/sources/{sid}", headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.delete(f"/backend/sources/{sid}", headers=hdr(ADMIN)).status_code == 200
    assert c.get(f"/backend/sources/{sid}", headers=hdr(ADMIN)).status_code == 404


def test_concurrent_finalisers_never_overwrite_each_other(session_factory):
    """Two pollers (API list refresh and worker) see the finished index; only the claim owner writes."""
    import datetime as dt
    from plugins.questionnaire_plugin.core.db.base import utcnow
    from plugins.questionnaire_plugin.core.sources import service as svc
    fake = FakePlatformClient(index_states={1: [IndexMeta(state="completed", indexed=1, total=1, indexed_chunks=3)]})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        service.start_sync(s, P, src, trigger="manual"); s.commit()
    first, second = session_factory(), session_factory()
    try:
        src1, src2 = first.get(Source, sid), second.get(Source, sid)
        sync2 = second.query(SourceSync).one()                 # loaded while still running
        assert sync2.status == "running"
        sync1 = first.query(SourceSync).one()
        assert svc._claim_running(first, sync1) is True         # first wins the claim, has not finished yet
        first.commit()
        # second polls: the row is finalising and the claim is fresh -> it must not touch the row
        out = service.refresh_sync(second, P, src2)
        assert out.status == "running" and "another process" in out.message
        second.commit()
        with session_factory() as s:
            row = s.query(SourceSync).one()
            assert row.status == "finalising" and row.claimed_at is not None
        # second also cannot claim a row it still believes is running
        assert svc._claim_running(second, sync2) is False
        second.commit()                                         # the caller ends its transaction (as the routes do)
        # first finishes; a late poll by the second session changes nothing
        meta = IndexMeta(state="completed", indexed=1, total=1, indexed_chunks=3)
        first.refresh(sync1)
        service.finish_sync(first, P, src1, sync1, meta); first.commit()
        assert service.refresh_sync(second, P, src2) is None
        second.commit()
        with session_factory() as s:
            assert s.query(SourceSync).one().status == "finished"
            assert s.get(Source, sid).sync_state == "idle"
    finally:
        first.close(); second.close()


def test_stale_claim_is_taken_over_by_exactly_one_poller(session_factory):
    import datetime as dt
    from plugins.questionnaire_plugin.core.db.base import utcnow
    from plugins.questionnaire_plugin.core.sources import service as svc
    fake = FakePlatformClient(index_states={1: [IndexMeta(state="completed", indexed=1, total=1, indexed_chunks=3)]})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        service.start_sync(s, P, src, trigger="manual"); s.commit()
        sync = s.query(SourceSync).one()
        sync.status = "finalising"; sync.claimed_at = utcnow() - dt.timedelta(seconds=svc.STALL_SECONDS + 5); s.commit()
    first, second = session_factory(), session_factory()
    try:
        a, b = first.query(SourceSync).one(), second.query(SourceSync).one()
        assert svc._take_over_stale_claim(first, a) is True
        first.commit()
        assert svc._take_over_stale_claim(second, b) is False     # the fresh claim now belongs to the first
        second.commit()
        out = service.refresh_sync(first, P, first.get(Source, sid)); first.commit()
        assert out is None or out.status in ("finished", "running")
    finally:
        first.close(); second.close()
