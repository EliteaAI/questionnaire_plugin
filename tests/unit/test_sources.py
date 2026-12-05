"""Sources service and API over the fake platform (PLAN.md §5.1 minimal, #7356/#7357)."""

import datetime as dt
import io
import json

import pytest

from plugins.questionnaire_plugin.core.db.models import (
    CatalogItem,
    CatalogRelation,
    Run,
    Source,
    SourceSync,
    SourceSyncItem,
    Topic,
)
from plugins.questionnaire_plugin.core.defaults import default_for
from plugins.questionnaire_plugin.core.runs.settings_store import set_setting
from plugins.questionnaire_plugin.core.sources.map_topics import prompt_version
from plugins.questionnaire_plugin.core.platform.client import IndexMeta, ToolInvocation
from plugins.questionnaire_plugin.core.platform.errors import PlatformError
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.platform.roles import StaticRoleResolver
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.core.sources.service import (
    MAX_LISTING_LINKS, ChangeCheckFailed, SourceError, SourceInUse, SourceService, bucket_name, diff_catalog,
    index_name, toolkit_config_for, uploaded_entries, validate_file_name, validate_new_source,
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
        # a deleted file leaves chunks in the index, so the second sync rebuilds and marks the file removed
        fake.delete_artifact(P, "questionnaire-1-src-1", "b.pdf")
        fake.index_states[1] = [IndexMeta(state="completed", indexed=1, total=1, indexed_chunks=20)]
        second = service.start_sync(s, P, src, trigger="run", run_id=None)
        assert second.decision == "clean_reindex"
        assert params_clean(fake) is True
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
        assert out.status == "failed" and out.message == "index failed"
        assert src.sync_state == "error" and src.status == "error" and src.error == "index failed"
        assert s.query(SourceSync).one().status == "failed"


@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_failed_index_keeps_the_indexer_text_out_of_the_stored_error(session_factory, caplog, state):
    from plugins.questionnaire_plugin.core.sources.service import source_to_dict
    secret_text = "loader crashed at https://tenant.example/sites/hr token=abc123"
    fake = FakePlatformClient(index_states={1: [IndexMeta(state=state, report={"error": secret_text})]})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        service.start_sync(s, P, src, trigger="manual")
        with caplog.at_level("WARNING"):
            out = service.refresh_sync(s, P, src)
        s.commit()
        sync = s.query(SourceSync).one()
        stored = [out.message, src.error, repr(sync.report), repr(source_to_dict(src))]
        assert all(secret_text not in text and "abc123" not in text for text in stored), stored
        assert src.error == f"index {state}" and sync.report["error"] == f"index {state}"
    assert "abc123" in caplog.text    # the detail is kept in the log


def test_status_check_refusal_keeps_the_platform_text_out_of_the_stored_error(session_factory, caplog):
    fake = FakePlatformClient(index_states={1: ["in_progress"]})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        service.start_sync(s, P, src, trigger="manual"); s.commit()
    fake.fail_with = PlatformError("internal host db-7.cluster token=abc123", status=400, kind="bad_request")
    fake.fail_on = {"index_meta"}
    with session_factory() as s:
        with caplog.at_level("WARNING"):
            out = service.refresh_sync(s, P, s.get(Source, sid)); s.commit()
        src = s.get(Source, sid)
        sync = s.query(SourceSync).one()
        assert out.status == "failed" and sync.status == "failed"
        for text in (out.message, src.error, repr(sync.report)):
            assert "abc123" not in text and "db-7" not in text, text
        assert src.error == "the platform refused the index status check (bad_request)"
    assert "abc123" in caplog.text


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


def test_poll_sync_reports_running_until_the_index_is_terminal(session_factory):
    fake = FakePlatformClient(index_states={1: ["in_progress", "in_progress", IndexMeta(state="partly_indexed", indexed=1, total=2, indexed_chunks=5)]})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        service.start_sync(s, P, src, trigger="run"); s.commit()
    states = [service.poll_sync(session_factory, P, sid).status for _ in range(3)]
    assert states == ["running", "running", "finished"]
    assert service.poll_sync(session_factory, P, sid).message == "already synced"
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


def test_status_check_timeout_keeps_the_sync_running(session_factory):
    from plugins.questionnaire_plugin.core.platform.errors import PlatformTimeout
    fake = FakePlatformClient(index_states={1: [IndexMeta(state="completed", indexed=1, total=1, indexed_chunks=3)]})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        service.start_sync(s, P, src, trigger="manual"); s.commit()
    fake.fail_with = PlatformTimeout("ReadTimeout calling the platform")
    fake.fail_on = {"index_meta"}
    with session_factory() as s:
        out = service.refresh_sync(s, P, s.get(Source, sid)); s.commit()
        assert out.status == "running"
        assert s.query(SourceSync).one().status == "running"
        assert s.get(Source, sid).status != "error"
    fake.fail_on = set()
    with session_factory() as s:
        out = service.refresh_sync(s, P, s.get(Source, sid)); s.commit()
        assert out.status == "finished"
        assert s.get(Source, sid).status == "ok"


def test_takeover_with_status_check_timeout_hands_the_sync_back(session_factory):
    import datetime as dt

    from plugins.questionnaire_plugin.core.db.base import utcnow
    from plugins.questionnaire_plugin.core.platform.errors import PlatformTimeout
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
    fake.fail_with = PlatformTimeout("ReadTimeout calling the platform")
    fake.fail_on = {"index_meta"}
    with session_factory() as s:
        out = service.refresh_sync(s, P, s.get(Source, sid)); s.commit()
        assert out.status == "running"
        assert s.query(SourceSync).one().status == "running"


def test_time_out_sync_while_another_process_finalises_says_timed_out(session_factory):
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

    out = service.time_out_sync(session_factory, P, sid, service.poll_sync(session_factory, P, sid), timeout_seconds=0)
    assert out.status == "timed_out"
    assert "timed out" in out.message and "indexed" not in out.message


def test_time_out_sync_fails_the_sync_with_a_timeout_message(session_factory):
    fake = FakePlatformClient(index_states={1: ["in_progress"] * 5})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        service.start_sync(s, P, src, trigger="run"); s.commit()
    out = service.time_out_sync(session_factory, P, sid, service.poll_sync(session_factory, P, sid), timeout_seconds=0)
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


SP_BODY = {"name": "Team", "type": "sharepoint",
           "settings": {"site_url": "https://example.sharepoint.com/sites/team", "credential": "sp-cred"}}


def _sharepoint_client(app):
    app.platform.configurations += [
        {"type": "sharepoint", "elitea_title": "sp-cred", "label": "SP cred", "project_id": 1, "shared": False,
         "uuid": "cred-uuid"},
        {"type": "sharepoint", "elitea_title": "shared-cred", "label": "Shared", "project_id": 7, "shared": True},
        {"type": "sharepoint", "elitea_title": "personal", "label": "Mine", "project_id": 999, "shared": False}]
    app.platform.tool_results["get_files_list"] = [{"Name": "A.docx", "Path": "/a/A.docx"}]
    return app.test_client()


def _catalog(sf, source_id, items):
    with sf() as s:
        s.add_all([CatalogItem(project_id=P, source_id=source_id, item_key=f"k{i}", kind="file", name=n,
                               metadata_={"category": c} if c else {}) for i, (n, c) in enumerate(items)])
        s.commit()


def test_patch_is_refused_while_a_sync_runs_and_for_a_type_change(app):
    c = _sharepoint_client(app)
    sid = c.post("/backend/sources", json=SP_BODY, headers=hdr(EDITOR)).get_json()["id"]
    assert c.post(f"/backend/sources/{sid}/sync", json={}, headers=hdr(EDITOR)).status_code == 202
    running = c.patch(f"/backend/sources/{sid}", json={"settings": {"path": "Docs"}}, headers=hdr(EDITOR))
    assert running.status_code == 409, running.data
    assert c.patch(f"/backend/sources/{sid}", json={"type": "other_toolkit"}, headers=hdr(EDITOR)).status_code == 400
    assert c.patch(f"/backend/sources/{sid}", json={"name": "x"}, headers=hdr(VIEWER)).status_code == 403


def test_patch_stores_new_settings_and_asks_for_a_new_sync(app):
    c = _sharepoint_client(app)
    sid = c.post("/backend/sources", json=SP_BODY, headers=hdr(EDITOR)).get_json()["id"]
    response = c.patch(f"/backend/sources/{sid}", json={"name": "Renamed", "settings": {"path": "Docs"}}, headers=hdr(EDITOR))
    assert response.status_code == 200, response.data
    data = response.get_json()
    assert data["name"] == "Renamed" and data["settings"]["path"] == "Docs" and data["status_line"] == "needs_sync"
    assert "upload" not in data
    plain = c.patch(f"/backend/sources/{sid}", json={"settings": {"site_url": "http://plain.example"}}, headers=hdr(EDITOR))
    assert plain.status_code == 400
    other_host = c.patch(f"/backend/sources/{sid}", json={"settings": {"site_url": "https://evil.example/sites/a"}}, headers=hdr(EDITOR))
    assert other_host.status_code == 400 and "SharePoint" in other_host.get_json()["error"], other_host.data
    other_create = c.post("/backend/sources", json={**SP_BODY, "settings": {**SP_BODY["settings"], "site_url": "https://evil.example/s"}},
                          headers=hdr(EDITOR))
    assert other_create.status_code == 400, other_create.data


def test_catalog_search_filters_by_name_and_category_and_pages(app, session_factory):
    c = _sharepoint_client(app)
    sid = c.post("/backend/sources", json=SP_BODY, headers=hdr(EDITOR)).get_json()["id"]
    _catalog(session_factory, sid, [(f"Doc {i:04d}", "Legal" if i % 2 else "HR") for i in range(2000)])
    url = f"/backend/sources/{sid}/catalog"
    page = c.get(url + "?limit=50&offset=1950", headers=hdr(VIEWER)).get_json()
    assert page["total"] == 2000 and len(page["items"]) == 50 and page["categories"] == ["HR", "Legal"]
    assert page["items"][0]["name"] == "Doc 1950"
    found = c.get(url, query_string={"q": "DOC 0007"}, headers=hdr(VIEWER)).get_json()
    assert [i["name"] for i in found["items"]] == ["Doc 0007"]
    assert c.get(url + "?category=Legal", headers=hdr(VIEWER)).get_json()["total"] == 1000
    assert c.get(url, query_string={"q": "x" * 201}, headers=hdr(VIEWER)).status_code == 400


def test_catalog_search_names_the_field_that_is_too_long(app):
    c = _sharepoint_client(app)
    sid = c.post("/backend/sources", json=SP_BODY, headers=hdr(EDITOR)).get_json()["id"]
    url = f"/backend/sources/{sid}/catalog"
    long_q = c.get(url, query_string={"q": "x" * 201}, headers=hdr(VIEWER))
    long_category = c.get(url, query_string={"category": "x" * 256}, headers=hdr(VIEWER))
    assert long_q.status_code == 400 and "q is at most 200" in long_q.get_json()["error"], long_q.data
    assert long_category.status_code == 400 and "category is at most 255" in long_category.get_json()["error"], long_category.data


def test_catalog_search_treats_wildcards_as_text(app, session_factory):
    c = _sharepoint_client(app)
    sid = c.post("/backend/sources", json=SP_BODY, headers=hdr(EDITOR)).get_json()["id"]
    _catalog(session_factory, sid, [("100% done", None), ("under_score", None), ("plain", None), ("back\\slash", None)])

    def names(q):
        body = c.get(f"/backend/sources/{sid}/catalog", query_string={"q": q}, headers=hdr(VIEWER)).get_json()
        return [i["name"] for i in body["items"]]

    assert names("%") == ["100% done"] and names("_") == ["under_score"] and names("\\") == ["back\\slash"]


def test_credential_picker_lists_project_and_shared_rows_without_secrets(app):
    c = _sharepoint_client(app)
    items = c.get("/backend/sources/credentials", headers=hdr(EDITOR)).get_json()["items"]
    assert [i["elitea_title"] for i in items] == ["sp-cred", "shared-cred"]
    assert [set(i) for i in items] == [{"elitea_title", "label", "shared", "configuration_uuid"},
                                       {"elitea_title", "label", "shared"}]
    assert items[0]["configuration_uuid"] == "cred-uuid"
    personal = {**SP_BODY, "settings": {**SP_BODY["settings"], "credential": "personal"}}
    assert c.post("/backend/sources", json=personal, headers=hdr(EDITOR)).status_code == 400


def test_sharepoint_source_made_by_one_editor_syncs_for_another(app):
    c = _sharepoint_client(app)
    sid = c.post("/backend/sources", json=SP_BODY, headers=hdr(EDITOR)).get_json()["id"]
    response = c.post(f"/backend/sources/{sid}/sync", json={}, headers=hdr(ADMIN))
    assert response.status_code == 202, response.data
    assert response.get_json()["syncing"] is True and response.get_json()["status_line"] == "needs_sync"


def test_sync_passes_the_browser_tokens_on_and_never_returns_them(app):
    c = _sharepoint_client(app)
    sid = c.post("/backend/sources", json=SP_BODY, headers=hdr(EDITOR)).get_json()["id"]
    tokens = {"cred-uuid:https://login.microsoftonline.com/t/v2.0": {"access_token": "browser-token", "refresh_token": "r"}}
    response = c.post(f"/backend/sources/{sid}/sync", json={"mcp_tokens": tokens}, headers=hdr(EDITOR))
    assert response.status_code == 202, response.data
    sent = [call[1]["mcp_tokens"] for call in app.platform.calls if call[0] == "test_toolkit_tool"]
    assert sent == [{"cred-uuid:https://login.microsoftonline.com/t/v2.0": {"access_token": "browser-token"}}] * 2
    assert b"browser-token" not in response.data


@pytest.mark.parametrize("tokens", ["x", {"k": "plain"}, {"k": {"access_token": ""}}])
def test_sync_refuses_malformed_tokens_before_any_platform_call(app, tokens):
    c = _sharepoint_client(app)
    sid = c.post("/backend/sources", json=SP_BODY, headers=hdr(EDITOR)).get_json()["id"]
    calls_before = len(app.platform.calls)
    response = c.post(f"/backend/sources/{sid}/sync", json={"mcp_tokens": tokens}, headers=hdr(EDITOR))
    assert response.status_code == 400, response.data
    assert len(app.platform.calls) == calls_before


def test_toolkit_pickers_hide_app_toolkits_and_list_indexes(app):
    c = _sharepoint_client(app)
    c.post("/backend/sources", json={"name": "Lib"}, headers=hdr(EDITOR))      # the app makes its own toolkit
    mine = app.platform.create_toolkit(P, toolkit_type="confluence", name="Wiki", settings={})
    app.platform.index_states[mine["id"]] = [IndexMeta(state="completed", indexed=4, index_name="wiki")]
    items = c.get("/backend/sources/toolkits", headers=hdr(EDITOR)).get_json()["items"]
    assert [t["name"] for t in items] == ["Wiki"]
    indexes = c.get(f"/backend/sources/toolkits/{mine['id']}/indexes", headers=hdr(EDITOR)).get_json()["items"]
    assert indexes == [{"index_name": "wiki", "state": "completed", "indexed": 4}]
    assert c.get("/backend/sources/toolkits/999/indexes", headers=hdr(EDITOR)).status_code == 404


@pytest.mark.parametrize("path", ["/backend/sources/credentials", "/backend/sources/toolkits", "/backend/sources/toolkits/1/indexes"])
def test_source_pickers_refuse_a_viewer_and_serve_editor_and_admin(app, path):
    c = app.test_client()
    app.platform.create_toolkit(P, toolkit_type="confluence", name="Wiki", settings={})
    assert c.get(path, headers=hdr(VIEWER)).status_code == 403
    assert c.get(path, headers=hdr(EDITOR)).status_code == 200
    assert c.get(path, headers=hdr(ADMIN)).status_code == 200
    assert c.get("/backend/sources", headers=hdr(VIEWER)).status_code == 200   # the list stays readable


def test_files_register_is_not_refused_by_an_expired_lock(app, session_factory):
    c = app.test_client()
    sid = c.post("/backend/sources", json={"name": "Lib"}, headers=hdr(EDITOR)).get_json()["id"]
    app.platform.upload_artifact(P, bucket_name(P, sid), "a.pdf", b"x", "application/pdf", overwrite=True)
    past = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)
    with session_factory() as s:
        src = s.get(Source, sid)
        src.sync_state, src.sync_lock_until = "indexing", past
        s.commit()
    body = {"files": [{"name": "a.pdf"}]}
    assert c.post(f"/backend/sources/{sid}/files", json=body, headers=hdr(EDITOR)).status_code == 201
    with session_factory() as s:
        src = s.get(Source, sid)
        src.sync_state, src.sync_lock_until = "indexing", dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5)
        s.commit()
    assert c.post(f"/backend/sources/{sid}/files", json=body, headers=hdr(EDITOR)).status_code == 409
    assert c.delete(f"/backend/sources/{sid}", headers=hdr(ADMIN)).status_code == 409
    with session_factory() as s:
        s.get(Source, sid).sync_lock_until = past
        s.commit()
    assert c.delete(f"/backend/sources/{sid}", headers=hdr(ADMIN)).status_code == 200


def test_deleting_a_source_drops_the_sealed_sessions_of_its_syncs(app, session_factory):
    c = app.test_client()
    sid, other = [c.post("/backend/sources", json={"name": name}, headers=hdr(EDITOR)).get_json()["id"]
                  for name in ("Lib", "Other")]
    now = dt.datetime.now(dt.UTC)
    with session_factory() as s:
        for source_id, status, state in ((sid, "running", None), (sid, "finished", "due"), (other, "running", None)):
            s.add(SourceSync(project_id=P, source_id=source_id, trigger="manual", status=status, map_state=state,
                             started_at=now, map_credential=SEALED))
        src = s.get(Source, sid)
        src.sync_state, src.sync_lock_until = "indexing", now + dt.timedelta(minutes=5)
        s.commit()

    def stored():
        with session_factory() as s:
            return [row.map_credential for row in s.query(SourceSync).order_by(SourceSync.id)]

    assert c.delete(f"/backend/sources/{sid}", headers=hdr(ADMIN)).status_code == 409
    assert stored() == [SEALED, SEALED, SEALED]
    with session_factory() as s:
        s.get(Source, sid).sync_lock_until = now - dt.timedelta(minutes=5)
        s.commit()
    assert c.delete(f"/backend/sources/{sid}", headers=hdr(ADMIN)).status_code == 200
    assert stored() == [None, None, SEALED]


def test_files_cannot_be_registered_on_a_toolkit_source(app):
    c = _sharepoint_client(app)
    sid = c.post("/backend/sources", json=SP_BODY, headers=hdr(EDITOR)).get_json()["id"]
    response = c.post(f"/backend/sources/{sid}/files", json={"files": [{"name": "a.pdf"}]}, headers=hdr(EDITOR))
    assert response.status_code == 400 and "Uploaded files" in response.get_json()["error"]


def test_create_and_patch_sharepoint_source_with_category_column_and_file_types(app):
    c = _sharepoint_client(app)
    settings = {**SP_BODY["settings"], "library": "Policies", "category_field": "_Category", "file_types": [".pdf", ".docx"]}
    created = c.post("/backend/sources", json={**SP_BODY, "settings": settings}, headers=hdr(EDITOR))
    assert created.status_code == 201, created.data
    shown = created.get_json()["settings"]
    assert shown["category_field"] == "_Category" and shown["file_types"] == [".pdf", ".docx"] and shown["library"] == "Policies"
    sid = created.get_json()["id"]
    changed = c.patch(f"/backend/sources/{sid}", json={"settings": {"path": "Other"}}, headers=hdr(EDITOR))
    assert changed.status_code == 200 and b"clean_next_sync" not in changed.data
    cleared = c.patch(f"/backend/sources/{sid}", json={"settings": {"category_field": ""}}, headers=hdr(EDITOR))
    assert cleared.get_json()["settings"]["category_field"] == ""
    for bad in ({"category_field": "a=b"}, {"file_types": [".exe"]}, {"file_types": "pdf"}):
        assert c.patch(f"/backend/sources/{sid}", json={"settings": bad}, headers=hdr(EDITOR)).status_code == 400
    no_library = c.post("/backend/sources", json={**SP_BODY, "settings": {**SP_BODY["settings"], "category_field": "_C"}},
                        headers=hdr(EDITOR))
    assert no_library.status_code == 400 and "library" in no_library.get_json()["error"]
    plain = c.post("/backend/sources", json=SP_BODY, headers=hdr(EDITOR)).get_json()["settings"]
    assert plain["category_field"] == "" and plain["file_types"] == []


@pytest.mark.parametrize("raw, expected", [({"metadata": {"updated_on": 1_700_000_000}}, "2023-11-14T22:13:20+00:00"), ({}, None)])
def test_other_toolkit_source_returns_the_toolkit_index_time(app, raw, expected):
    c = _sharepoint_client(app)
    mine = app.platform.create_toolkit(P, toolkit_type="confluence", name="Wiki", settings={})
    app.platform.index_states[mine["id"]] = [IndexMeta(state="completed", indexed=4, index_name="wiki", raw=raw)]
    body = {"name": "Wiki", "type": "other_toolkit", "settings": {"toolkit_id": mine["id"], "index_name": "wiki"}}
    sid = c.post("/backend/sources", json=body, headers=hdr(EDITOR)).get_json()["id"]
    synced = c.post(f"/backend/sources/{sid}/sync", json={}, headers=hdr(EDITOR))
    assert synced.status_code == 202 and synced.get_json()["toolkit_indexed_at"] == expected
    assert c.get(f"/backend/sources/{sid}", headers=hdr(VIEWER)).get_json()["toolkit_indexed_at"] == expected


def test_catalog_categories_are_the_first_200_in_order(app, session_factory):
    c = _sharepoint_client(app)
    sid = c.post("/backend/sources", json=SP_BODY, headers=hdr(EDITOR)).get_json()["id"]
    _catalog(session_factory, sid, [(f"Doc {i}", f"Cat{i:03d}") for i in reversed(range(210))])
    found = c.get(f"/backend/sources/{sid}/catalog", headers=hdr(VIEWER)).get_json()
    assert found["categories"] == [f"Cat{i:03d}" for i in range(200)] and found["total"] == 210


LISTED_BODIES = {
    "confluence": {"name": "Wiki", "type": "confluence", "settings": {"space_key": "DOCS", "credential": "conf-cred"}},
    "jira": {"name": "Tickets", "type": "jira", "settings": {"project_key": "OPS", "credential": "jira-cred"}},
}


def _atlassian_client(app):
    app.platform.configurations += [
        {"type": "confluence", "elitea_title": "conf-cred", "label": "Conf", "project_id": 1, "shared": False,
         "data": {"token": "hidden-confluence-token"}},
        {"type": "jira", "elitea_title": "jira-cred", "label": "Jira", "project_id": 1, "shared": False,
         "data": {"token": "hidden-jira-token"}}]
    open_page = {"id": "1", "title": "Home", "ancestors": [], "restrictions": {"read": {"restrictions": {
        "user": {"results": []}, "group": {"results": []}}}}}
    app.platform.tool_results["execute_generic_confluence"] = (
        f'HTTP: GETrest/api/content/search -> 200OK{json.dumps({"results": [open_page]})}')
    app.platform.tool_results["search_using_jql"] = [{"key": "OPS-7", "summary": "Rotate the keys"}]
    return _sharepoint_client(app)


@pytest.mark.parametrize("source_type, change", [("confluence", {"space_key": "NEW"}), ("jira", {"jql": "status = Done"})])
def test_editor_creates_confluence_and_jira_sources_through_the_api(app, source_type, change):
    c = _atlassian_client(app)
    created = c.post("/backend/sources", json=LISTED_BODIES[source_type], headers=hdr(EDITOR))
    assert created.status_code == 201, created.data
    sid = created.get_json()["id"]
    assert "upload" not in created.get_json() and created.get_json()["status_line"] == "needs_sync"
    changed = c.patch(f"/backend/sources/{sid}", json={"settings": change}, headers=hdr(EDITOR))
    assert changed.status_code == 200, changed.data
    assert change.items() <= changed.get_json()["settings"].items()
    synced = c.post(f"/backend/sources/{sid}/sync", json={}, headers=hdr(EDITOR))
    assert synced.status_code == 202 and synced.get_json()["syncing"] is True, synced.data
    listed = c.get("/backend/sources", headers=hdr(VIEWER))
    title = LISTED_BODIES[source_type]["settings"]["credential"]
    assert listed.get_json()["items"][0]["credential"] == {"elitea_title": title, "label": title}
    for reply in (created, changed, synced, listed, c.get(f"/backend/sources/{sid}", headers=hdr(VIEWER))):
        assert b"hidden-" not in reply.data


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_viewer_cannot_add_edit_or_sync_confluence_or_jira_sources(app, source_type):
    c = _atlassian_client(app)
    assert c.post("/backend/sources", json=LISTED_BODIES[source_type], headers=hdr(VIEWER)).status_code == 403
    sid = c.post("/backend/sources", json=LISTED_BODIES[source_type], headers=hdr(EDITOR)).get_json()["id"]
    calls = len(app.platform.calls)
    assert c.patch(f"/backend/sources/{sid}", json={"name": "x"}, headers=hdr(VIEWER)).status_code == 403
    assert c.post(f"/backend/sources/{sid}/sync", json={}, headers=hdr(VIEWER)).status_code == 403
    assert c.delete(f"/backend/sources/{sid}", headers=hdr(EDITOR)).status_code == 403
    assert len(app.platform.calls) == calls
    assert c.get(f"/backend/sources/{sid}", headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.delete(f"/backend/sources/{sid}", headers=hdr(ADMIN)).status_code == 200


def test_credentials_route_filters_by_type_and_defaults_to_sharepoint(app):
    c = _atlassian_client(app)

    def titles(query):
        reply = c.get("/backend/sources/credentials" + query, headers=hdr(EDITOR))
        assert reply.status_code == 200 and b"hidden-" not in reply.data, reply.data
        return [i["elitea_title"] for i in reply.get_json()["items"]]

    assert titles("") == titles("?type=sharepoint") == ["sp-cred", "shared-cred"]
    assert titles("?type=confluence") == ["conf-cred"] and titles("?type=jira") == ["jira-cred"]
    assert c.get("/backend/sources/credentials?type=jira", headers=hdr(VIEWER)).status_code == 403


@pytest.mark.parametrize("value", ["", "pgvector", "Jira", "jira ", "jira\x00", "x" * 5000])
def test_credentials_route_refuses_an_unknown_type(app, value):
    c = _atlassian_client(app)
    calls = len(app.platform.calls)
    reply = c.get("/backend/sources/credentials", query_string={"type": value}, headers=hdr(EDITOR))
    assert reply.status_code == 400 and reply.get_json()["error"] == "unknown credential type", reply.data
    assert len(app.platform.calls) == calls


def test_catalog_search_finds_a_jira_issue_by_name(app):
    c = _atlassian_client(app)
    sid = c.post("/backend/sources", json=LISTED_BODIES["jira"], headers=hdr(EDITOR)).get_json()["id"]
    assert c.post(f"/backend/sources/{sid}/sync", json={}, headers=hdr(EDITOR)).status_code == 202
    found = c.get(f"/backend/sources/{sid}/catalog", query_string={"q": "rotate"}, headers=hdr(VIEWER)).get_json()
    assert [(i["key"], i["name"]) for i in found["items"]] == [("OPS-7", "OPS-7: Rotate the keys")]


def test_sync_of_a_source_that_a_run_uses_answers_409_and_names_the_run(app, session_factory):
    c = _atlassian_client(app)
    sid = c.post("/backend/sources", json=LISTED_BODIES["jira"], headers=hdr(EDITOR)).get_json()["id"]
    with session_factory() as s:
        run = Run(project_id=1, name="Run", status="paused", source_ids=[sid], files=[],
                  sources_snapshot={str(sid): {"index_name": f"qsrc{sid}"}})
        s.add(run)
        s.commit()
        run_id = run.id
    calls = len(app.platform.calls)
    reply = c.post(f"/backend/sources/{sid}/sync", json={}, headers=hdr(EDITOR))
    assert reply.status_code == 409, reply.data
    assert reply.get_json()["error"] == (
        f"run #{run_id} is using this source; sync it again when that run has finished or is cancelled")
    assert len(app.platform.calls) == calls


def test_sync_conflict_answers_409_by_error_type(app):
    c = _sharepoint_client(app)
    sid = c.post("/backend/sources", json=SP_BODY, headers=hdr(EDITOR)).get_json()["id"]
    assert c.post(f"/backend/sources/{sid}/sync", json={}, headers=hdr(EDITOR)).status_code == 202
    again = c.post(f"/backend/sources/{sid}/sync", json={}, headers=hdr(EDITOR))
    patch = c.patch(f"/backend/sources/{sid}", json={"name": "x"}, headers=hdr(EDITOR))
    assert again.status_code == 409 and patch.status_code == 409, (again.data, patch.data)
    empty = c.post("/backend/sources", json={"name": "Files"}, headers=hdr(EDITOR)).get_json()["id"]
    no_files = c.post(f"/backend/sources/{empty}/sync", json={}, headers=hdr(EDITOR))
    assert no_files.status_code == 400, no_files.data     # another source error stays a 400
    assert c.patch(f"/backend/sources/{sid}", json={"role": "boss"}, headers=hdr(EDITOR)).status_code == 400


# ------------------------------------------------- the change check of an uploaded files source

def _synced_uploads(sf, files=(("a.pdf", b"aaaa"), ("b.pdf", b"bbbbbb"))):
    """An uploaded files source whose first sync finished; the toolkit holds its index."""
    fake = FakePlatformClient(index_states={1: [IndexMeta(state="completed", indexed=2, total=2, indexed_chunks=4)]})
    service = SourceService(fake)
    sid = _source(sf)
    with sf() as s:
        src = s.get(Source, sid)
        for name, data in files:
            service.upload_file(P, src, name, data, "application/pdf")
        service.start_sync(s, P, src, trigger="manual")
        assert service.refresh_sync(s, P, src).status == "finished"
        s.commit()
    fake.started_tasks.clear()
    return fake, service, sid


def _again(sf, service, sid, **kw):
    with sf() as s:
        outcome = service.start_sync(s, P, s.get(Source, sid), trigger=kw.pop("trigger", "run"), **kw)
        s.commit()
        return outcome


def test_unchanged_files_index_nothing_and_finish_up_to_date(session_factory):
    fake, service, sid = _synced_uploads(session_factory)
    outcome = _again(session_factory, service, sid)
    assert (outcome.status, outcome.decision, outcome.item_count) == ("finished", "up_to_date", 2)
    assert fake.started_tasks == []
    with session_factory() as s:
        source, sync = s.get(Source, sid), s.query(SourceSync).order_by(SourceSync.id.desc()).first()
        assert (source.status, source.sync_state, source.sync_lock_owner) == ("ok", "idle", None)
        assert sync.decision == "up_to_date" and sync.status == "finished" and sync.unchanged == 2
        assert sync.report["check"] == {"status": "up_to_date", "listing_complete": True,
                                        "counts": {"added": 0, "changed": 0, "removed": 0, "unchanged": 2}}
        assert sync.report["items_recorded"] is True
        items = s.query(SourceSyncItem).filter_by(sync_id=sync.id).order_by(SourceSyncItem.item_key).all()
        assert [(i.item_key, i.version) for i in items] == [("a.pdf", "4"), ("b.pdf", "6")]


def test_an_added_file_indexes_without_a_clean(session_factory):
    fake, service, sid = _synced_uploads(session_factory)
    with session_factory() as s:
        service.upload_file(P, s.get(Source, sid), "c.pdf", b"c", "application/pdf")
    outcome = _again(session_factory, service, sid)
    assert (outcome.status, outcome.decision) == ("running", "add_only")
    assert fake.started_tasks[-1][2]["clean_index"] is False


@pytest.mark.parametrize("change", ["edited", "deleted", "edited and added"])
def test_an_edited_or_deleted_file_rebuilds_the_index(session_factory, change):
    fake, service, sid = _synced_uploads(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        if change == "deleted":
            fake.delete_artifact(P, "questionnaire-1-src-1", "b.pdf")
        else:
            service.upload_file(P, src, "a.pdf", b"a longer text", "application/pdf")
        if change == "edited and added":
            service.upload_file(P, src, "c.pdf", b"c", "application/pdf")
    outcome = _again(session_factory, service, sid)
    assert (outcome.status, outcome.decision) == ("running", "clean_reindex")
    assert fake.started_tasks[-1][2]["clean_index"] is True


def test_a_deleted_file_is_not_in_the_next_item_list(session_factory):
    fake, service, sid = _synced_uploads(session_factory)
    fake.delete_artifact(P, "questionnaire-1-src-1", "b.pdf")
    outcome = _again(session_factory, service, sid)
    with session_factory() as s:
        assert service.refresh_sync(s, P, s.get(Source, sid)).status == "finished"
        s.commit()
        listed = [i.item_key for i in s.query(SourceSyncItem).filter_by(sync_id=outcome.sync_id)]
        assert listed == ["a.pdf"]
        assert [r.item_key for r in s.query(CatalogItem).filter(CatalogItem.removed_at.isnot(None))] == ["b.pdf"]


@pytest.mark.parametrize("why", ["no index", "status new", "status error", "no last sync", "clean request"])
def test_files_with_no_usable_index_rebuild_without_a_compare(session_factory, why):
    fake, service, sid = _synced_uploads(session_factory)
    if why == "no index":
        fake.index_states[1] = []
    elif why != "clean request":
        with session_factory() as s:
            source = s.get(Source, sid)
            if why == "no last sync":
                source.last_sync_at = None
            else:
                source.status = why.split()[1]
            s.commit()
    outcome = _again(session_factory, service, sid, clean=True if why == "clean request" else None)
    assert (outcome.status, outcome.decision) == ("running", "clean_reindex")
    assert fake.started_tasks[-1][2]["clean_index"] is True


@pytest.mark.parametrize("trigger, refused", [("run", True), ("manual", False)])
def test_a_run_start_never_cleans_files_that_another_run_searches(session_factory, trigger, refused):
    fake, service, sid = _synced_uploads(session_factory)
    fake.delete_artifact(P, "questionnaire-1-src-1", "b.pdf")
    with session_factory() as s:
        s.add(Run(project_id=P, name="Run", status="extracting", source_ids=[sid], files=[],
                  sources_snapshot={str(sid): {"index_name": f"qsrc{sid}"}}))
        s.commit()
    if refused:
        with pytest.raises(SourceInUse):
            _again(session_factory, service, sid, trigger=trigger)
        assert fake.started_tasks == []
        with session_factory() as s:
            assert s.get(Source, sid).sync_state == "idle"
    else:
        assert _again(session_factory, service, sid, trigger=trigger).decision == "clean_reindex"


def test_another_run_does_not_stop_an_unchanged_files_check(session_factory):
    _, service, sid = _synced_uploads(session_factory)
    with session_factory() as s:
        s.add(Run(project_id=P, name="Run", status="extracting", source_ids=[sid], files=[],
                  sources_snapshot={str(sid): {"index_name": f"qsrc{sid}"}}))
        s.commit()
    assert _again(session_factory, service, sid).decision == "up_to_date"


@pytest.mark.parametrize("trigger, error", [("run", ChangeCheckFailed), ("manual", PlatformError)])
@pytest.mark.parametrize("failing", ["get_toolkit", "list_artifacts", "index_meta"])
def test_a_platform_error_before_the_decision_is_a_failed_check_for_a_run(session_factory, monkeypatch, failing,
                                                                          trigger, error):
    fake, service, sid = _synced_uploads(session_factory)

    def refuse(*args, **kwargs):
        raise PlatformError("down", kind="platform_unavailable")

    monkeypatch.setattr(fake, failing, refuse)
    with pytest.raises(error):
        _again(session_factory, service, sid, trigger=trigger)
    assert fake.started_tasks == []
    with session_factory() as s:
        assert (s.get(Source, sid).status, s.get(Source, sid).sync_state) == ("ok", "idle")
        assert s.query(SourceSync).count() == 1


@pytest.mark.parametrize("late", ["added", "replaced"])
def test_a_file_that_comes_in_during_a_sync_is_indexed_by_the_next_run(session_factory, late):
    fake = FakePlatformClient()
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        service.upload_file(P, s.get(Source, sid), "a.pdf", b"aa", "application/pdf")
        started = service.start_sync(s, P, s.get(Source, sid), trigger="manual")
        s.commit()
    assert started.decision == "clean_reindex"
    with session_factory() as s:   # the index_data of this sync was started before this upload
        service.upload_file(P, s.get(Source, sid), "b.pdf" if late == "added" else "a.pdf", b"bbbbbbbb",
                            "application/pdf")
    fake.index_states[1] = ["completed"]
    with session_factory() as s:
        assert service.refresh_sync(s, P, s.get(Source, sid)).status == "finished"
        s.commit()
        live = {r.item_key: r.version for r in s.query(CatalogItem).filter(CatalogItem.removed_at.is_(None))}
        copied = {i.item_key: i.version for i in s.query(SourceSyncItem).filter_by(sync_id=started.sync_id)}
    assert live == copied == {"a.pdf": "2"}   # only what this sync was started for
    outcome = _again(session_factory, service, sid)
    assert outcome.status == "running" and outcome.decision == ("add_only" if late == "added" else "clean_reindex")


def test_poll_sync_reads_the_decision_of_a_sync_that_another_poll_finished(session_factory):
    fake = FakePlatformClient()
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        service.upload_file(P, s.get(Source, sid), "a.pdf", b"x", "application/pdf")
        started = service.start_sync(s, P, s.get(Source, sid), trigger="run")
        s.commit()
    fake.index_states[1] = ["completed"]
    with session_factory() as s:   # the Sources list poll ends the sync first
        assert service.refresh_sync(s, P, s.get(Source, sid)).status == "finished"
        s.commit()
    polled = service.poll_sync(session_factory, P, sid)
    assert (polled.status, polled.decision, polled.sync_id) == ("finished", "clean_reindex", started.sync_id)


def test_poll_sync_reads_a_failed_sync_that_another_poll_ended(session_factory):
    fake = FakePlatformClient()
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        service.upload_file(P, s.get(Source, sid), "a.pdf", b"x", "application/pdf")
        started = service.start_sync(s, P, s.get(Source, sid), trigger="run")
        s.commit()
    fake.index_states[1] = ["failed"]
    with session_factory() as s:
        assert service.refresh_sync(s, P, s.get(Source, sid)).status == "failed"
        s.commit()
    polled = service.poll_sync(session_factory, P, sid)
    assert (polled.status, polled.sync_id, polled.message) == ("failed", started.sync_id, "index failed")


def test_diff_catalog_of_nothing():
    diff = diff_catalog({}, [])
    assert (diff.entries, diff.added, diff.changed, diff.removed, diff.seen) == ([], [], [], [], 0)


def test_diff_catalog_sorts_each_key_once():
    existing = {"same": ("1", True), "edit": ("1", True), "gone": ("1", True), "old": ("1", False),
                "back": ("1", False), "back-edit": ("1", False)}
    listed = [{"key": "same", "version": "1"}, {"key": "edit", "version": "2"}, {"key": "new", "version": "1"},
              {"key": "new", "version": "9"}, {"key": "back", "version": "1"}, {"key": "back-edit", "version": "2"}]
    diff = diff_catalog(existing, listed)
    assert diff.added == ["new"] and diff.changed == ["edit", "back-edit"]
    assert diff.removed == ["gone"]                      # a row that was already removed is not removed twice
    assert diff.seen == 5 and [e["version"] for e in diff.entries if e["key"] == "new"] == ["1"]


def test_diff_catalog_treats_a_missing_version_as_a_change_only_when_the_listing_differs():
    assert diff_catalog({"k": (None, True)}, [{"key": "k", "version": ""}]).changed == ["k"]
    assert diff_catalog({"k": ("", True)}, [{"key": "k", "version": ""}]).changed == []


def test_uploaded_entries_drop_unnamed_files_and_keep_non_ascii_names():
    entries = uploaded_entries([{"name": "Zażółć.pdf", "size": 5}, {"name": "", "size": 1}, {"key": "k.txt"}, {}])
    assert [(e["key"], e["version"]) for e in entries] == [("Zażółć.pdf", "5"), ("k.txt", "")]
    assert uploaded_entries([{"name": "a", "modified": "2026-01-02", "size": 3}])[0]["version"] == "2026-01-02"


# ------------------------------------------------------------------------------------------ knowledge map mark

SEALED = b"sealed-session"


def map_report(**fields):
    """The map report that a refresh leaves on a source."""
    return {"state": "done", "items": 2, "relations": 1, "topics": 3, "items_refreshed": 2, "items_failed": 0,
            "prompt_version": prompt_version(default_for("prompt.topics")),
            "topic_cost": {"model": "m", "model_calls": 2, "tokens_in": 20, "tokens_out": 10}, **fields}


def _resync(sf, service, sid, mapped, files=None):
    """A second uploaded files sync of a source whose map report is ``mapped``; returns the sync row and source."""
    with sf() as s:
        src = s.get(Source, sid)
        src.last_sync_report = {**src.last_sync_report, **({"map": mapped} if mapped is not None else {})}
        s.query(SourceSync).update({"map_state": None, "map_credential": None})
        s.commit()
    if files:
        with sf() as s:
            for name, data in files:
                service.upload_file(P, s.get(Source, sid), name, data, "application/pdf")
    outcome = _again(sf, service, sid, trigger="manual", map_credential=SEALED)
    with sf() as s:
        if outcome.status == "running":
            assert service.refresh_sync(s, P, s.get(Source, sid)).status == "finished"
            s.commit()
    with sf() as s:
        return s.get(SourceSync, outcome.sync_id), s.get(Source, sid)


def test_a_first_sync_marks_the_map_refresh_as_due_and_keeps_the_sealed_credential(session_factory):
    fake = FakePlatformClient(index_states={1: [IndexMeta(state="completed", indexed=1, total=1, indexed_chunks=2)]})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        service.start_sync(s, P, src, trigger="manual", map_credential=SEALED)
        s.commit()
        assert s.query(SourceSync).one().map_state is None      # a running sync asks for nothing yet
        service.refresh_sync(s, P, src)
        s.commit()
        sync = s.query(SourceSync).one()
        assert (sync.map_state, sync.map_credential) == ("due", SEALED)
        assert "map" not in sync.report and "map" not in src.last_sync_report
    assert not {"search_index", "default_llm_model"} & {name for name, _ in fake.calls}


@pytest.mark.parametrize("state", ["done", "unchanged"])
def test_a_sync_with_no_change_marks_nothing_and_reports_the_carried_counts(session_factory, state):
    fake, service, sid = _synced_uploads(session_factory)
    fake.calls.clear()
    sync, source = _resync(session_factory, service, sid, map_report(state=state))
    assert (sync.map_state, sync.map_credential) == (None, None)
    expected = map_report(state="unchanged", items_refreshed=0,
                       topic_cost={"model": None, "model_calls": 0, "tokens_in": 0, "tokens_out": 0})
    assert sync.report["map"] == expected and source.last_sync_report["map"] == expected
    assert not {"search_index", "default_llm_model"} & {name for name, _ in fake.calls}


@pytest.mark.parametrize("mapped", [
    None, map_report(state="waiting"), map_report(state="failed"), map_report(items_failed=1), map_report(prompt_version=1),
], ids=["no-map", "waiting", "failed", "items-failed", "other-prompt"])
def test_a_sync_with_no_change_marks_the_map_again_when_the_last_refresh_did_not_settle(session_factory, mapped):
    _, service, sid = _synced_uploads(session_factory)
    sync, source = _resync(session_factory, service, sid, mapped)
    assert (sync.map_state, sync.map_credential) == ("due", SEALED)
    assert "map" not in sync.report and source.last_sync_report.get("map") == mapped


@pytest.mark.parametrize("written, marked", [
    (map_report(topics=9), None), (map_report(state="failed", topics=9), "due"),
], ids=["done", "failed"])
def test_a_map_report_written_while_a_sync_runs_is_the_one_it_decides_on(session_factory, monkeypatch, written, marked):
    _, service, sid = _synced_uploads(session_factory)
    list_files = service.list_files

    def a_refresh_ends_during_the_listing(project_id, source):
        with session_factory() as s:
            src = s.get(Source, sid)
            src.last_sync_report = {**src.last_sync_report, "map": written}
            s.commit()
        return list_files(project_id, source)

    monkeypatch.setattr(service, "list_files", a_refresh_ends_during_the_listing)
    sync, source = _resync(session_factory, service, sid, map_report())
    assert sync.map_state == marked
    assert (source.last_sync_report["map"]["state"], source.last_sync_report["map"]["topics"]) == (
        "failed" if marked else "unchanged", 9)


def test_a_sync_with_no_change_marks_the_map_after_a_sync_that_failed(session_factory):
    fake, service, sid = _synced_uploads(session_factory)
    completed = list(fake.index_states[1])
    with session_factory() as s:
        service.upload_file(P, s.get(Source, sid), "a.pdf", b"aaaaaaaa", "application/pdf")
    assert _again(session_factory, service, sid, trigger="manual").status == "running"
    fake.index_states[1] = [IndexMeta(state="failed")]
    with session_factory() as s:
        assert service.refresh_sync(s, P, s.get(Source, sid)).status == "failed"
        s.commit()
    fake.index_states[1] = completed
    sync, _ = _resync(session_factory, service, sid, map_report())
    assert (sync.added, sync.changed, sync.removed) == (0, 0, 0)    # the failed sync had written the new version
    assert (sync.map_state, sync.map_credential) == ("due", SEALED)
    other = _source(session_factory, name="Other")
    with session_factory() as s:
        s.add(SourceSync(project_id=P, source_id=other, trigger="manual", status="failed",
                         started_at=dt.datetime.now(dt.UTC)))
        s.commit()
    # Only the sync of this source right before counts: that one finished.
    settled, _ = _resync(session_factory, service, sid, map_report())
    assert settled.map_state is None


@pytest.mark.parametrize("left, marked", [
    ("topic", "due"), ("link from it", "due"), ("link to it", "due"), ("nothing", None),
    ("topic in another source", None),
], ids=["topic", "link-from", "link-to", "no-map-data", "another-source"])
def test_map_data_of_a_removed_item_marks_the_map_as_due(session_factory, left, marked):
    _, service, sid = _synced_uploads(session_factory)
    owner = _source(session_factory, name="Other") if left == "topic in another source" else sid
    with session_factory() as s:
        first, second = s.query(CatalogItem).filter_by(source_id=sid).order_by(CatalogItem.item_key).all()
        gone = CatalogItem(project_id=P, source_id=owner, item_key="gone.pdf", kind="file", name="gone.pdf",
                           removed_at=dt.datetime.now(dt.UTC))
        s.add(gone)
        s.flush()
        # The map data of live items asks for nothing.
        s.add(Topic(project_id=P, item_id=first.id, label="live"))
        s.add(CatalogRelation(project_id=P, from_item_id=first.id, to_item_id=second.id, kind="parent"))
        if left.startswith("topic"):
            s.add(Topic(project_id=P, item_id=gone.id, label="old"))
        elif left == "link from it":
            s.add(CatalogRelation(project_id=P, from_item_id=gone.id, to_item_id=first.id, kind="parent"))
        elif left == "link to it":
            s.add(CatalogRelation(project_id=P, from_item_id=first.id, to_item_id=gone.id, kind="issue_link"))
        s.commit()
    sync, _ = _resync(session_factory, service, sid, map_report())
    assert (sync.added, sync.changed, sync.removed) == (0, 0, 0)
    assert (sync.map_state, sync.map_credential) == (marked, SEALED if marked else None)


def test_a_new_topic_prompt_of_the_project_marks_the_map_as_due(session_factory):
    _, service, sid = _synced_uploads(session_factory)
    with session_factory() as s:
        set_setting(s, P, "prompt.topics", "Name the subjects as JSON.", 1)
        s.commit()
    sync, _ = _resync(session_factory, service, sid, map_report())
    assert sync.map_state == "due"


@pytest.mark.parametrize("change", ["added", "edited", "deleted"])
def test_a_sync_that_changes_items_marks_the_map_as_due(session_factory, change):
    fake, service, sid = _synced_uploads(session_factory)
    if change == "deleted":
        fake.delete_artifact(P, f"questionnaire-1-src-{sid}", "a.pdf")
    files = {"added": [("c.pdf", b"c")], "edited": [("a.pdf", b"aaaaaaaa")], "deleted": None}[change]
    sync, source = _resync(session_factory, service, sid, map_report(), files)
    assert (sync.map_state, sync.map_credential) == ("due", SEALED)
    assert source.last_sync_report["map"] == map_report()      # the old counts show until the worker is done


def test_a_catalog_rewrite_keeps_the_map_key_of_an_item(session_factory):
    _, service, sid = _synced_uploads(session_factory)
    with session_factory() as s:
        item = s.query(CatalogItem).filter_by(item_key="a.pdf").one()
        item.metadata_ = {**item.metadata_, "map": {"version": "4"}}
        s.commit()
    _resync(session_factory, service, sid, map_report(), [("a.pdf", b"aaaaaaaa")])
    with session_factory() as s:
        metadata = s.query(CatalogItem).filter_by(item_key="a.pdf").one().metadata_
        assert metadata == {"size": 8, "map": {"version": "4"}}


def test_a_failed_sync_drops_the_sealed_credential(session_factory):
    fake = FakePlatformClient(index_states={1: [IndexMeta(state="failed")]})
    service = SourceService(fake)
    sid = _source(session_factory)
    with session_factory() as s:
        src = s.get(Source, sid)
        service.upload_file(P, src, "a.pdf", b"x", "application/pdf")
        service.start_sync(s, P, src, trigger="manual", map_credential=SEALED)
        assert service.refresh_sync(s, P, src).status == "failed"
        sync = s.query(SourceSync).one()
        assert (sync.map_state, sync.map_credential) == (None, None)


def test_a_sync_that_stopped_loses_its_sealed_credential_when_the_next_one_claims(session_factory):
    _, service, sid = _synced_uploads(session_factory)
    with session_factory() as s:
        stopped = SourceSync(project_id=P, source_id=sid, trigger="manual", status="running",
                             started_at=dt.datetime.now(dt.UTC), map_credential=SEALED)
        s.add(stopped)
        s.commit()
        stopped_id = stopped.id
    _again(session_factory, service, sid, trigger="manual")
    with session_factory() as s:
        row = s.get(SourceSync, stopped_id)
        assert (row.status, row.map_credential) == ("failed", None)


def test_a_toolkit_index_has_no_map(session_factory):
    fake = FakePlatformClient()
    row = fake.create_toolkit(P, toolkit_type="confluence", name="Wiki", settings={})
    fake.index_states[row["id"]] = [IndexMeta(state="completed", indexed=1)]
    with session_factory() as s:
        src = Source(project_id=P, name="Mine", type="other_toolkit", scope={}, toolkit_id=row["id"], index_name="idx")
        s.add(src)
        s.commit()
        SourceService(fake).start_sync(s, P, src, trigger="manual", map_credential=SEALED)
        s.commit()
        sync = s.query(SourceSync).one()
        assert (sync.status, sync.map_state, sync.map_credential) == ("finished", None, None)
        assert "map" not in sync.report and "map" not in src.last_sync_report


def _listed(session_factory, source_type, scope, fake):
    with session_factory() as s:
        src = Source(project_id=P, name=source_type, type=source_type, scope=scope, credential_ref="cred")
        s.add(src)
        s.commit()
        SourceService(fake).start_sync(s, P, src, trigger="manual", map_credential=SEALED)
        s.commit()
        assert s.query(SourceSync).one().map_credential == SEALED
        return src.id, {i.item_key: i.metadata_ for i in s.query(CatalogItem).all()}


def test_a_sharepoint_listing_keeps_the_document_id(session_factory):
    rows = [{"Name": "a.pdf", "Path": "/s/a.pdf", "id": " D-1 "}, {"Name": "b.pdf", "Path": "/s/b.pdf", "id": ""},
            {"Name": "c.pdf", "Path": "/s/c.pdf", "id": 7, "category": "Legal"}]
    _, metadata = _listed(session_factory, "sharepoint", {"site_url": "https://example.sharepoint.com/sites/s"},
                          FakePlatformClient(tool_results={"get_files_list": rows}))
    assert metadata == {"/s/a.pdf": {"doc_id": "D-1"}, "/s/b.pdf": {}, "/s/c.pdf": {"category": "Legal", "doc_id": "7"}}


def test_a_confluence_listing_keeps_the_parent_page(session_factory):
    unrestricted = {"read": {"restrictions": {"user": {"results": []}, "group": {"results": []}}}}
    pages = [{"id": "1", "title": "Root", "ancestors": [], "restrictions": unrestricted},
             {"id": "3", "title": "Leaf", "restrictions": unrestricted,
              "ancestors": [{"id": "1", "restrictions": unrestricted}, {"id": "2", "restrictions": unrestricted}]}]
    reply = f'HTTP: GETrest/api/content/search -> 200OK{json.dumps({"results": pages})}'
    _, metadata = _listed(session_factory, "confluence", {"space_key": "OPS"},
                          FakePlatformClient(tool_results={"execute_generic_confluence": reply}))
    assert metadata == {"1": {}, "3": {"parent_id": "2"}}


def test_a_jira_listing_asks_for_and_keeps_parent_components_and_links(session_factory):
    many = [{"key": f"OPS-{n}"} for n in range(100, 100 + MAX_LISTING_LINKS + 1)]
    rows = [{"key": "OPS-1", "summary": "Epic", "parent": None, "components": [], "related_issues": {}},
            {"key": "OPS-2", "summary": "Story", "parent": {"key": "OPS-1"},
             "components": [{"name": "Zugänge"}, {"name": "Zugänge"}, {"name": ""}, "x"],
             "related_issues": {"type": "blocks", "key": "OPS-1"}},
            {"key": "OPS-3", "parent": {"key": "not a key"}, "components": "none",
             "related_issues": [{"key": "../OPS-1"}, {"key": None}, {"key": "ops-1"}, *many]}]
    fake = FakePlatformClient(tool_results={"search_using_jql": rows})
    sid, metadata = _listed(session_factory, "jira", {"project_key": "OPS"}, fake)
    assert metadata["OPS-1"] == {}
    assert metadata["OPS-2"] == {"parent": "OPS-1", "components": ["Zugänge"], "links": ["OPS-1"]}
    assert metadata["OPS-3"] == {"links": [row["key"] for row in many[:MAX_LISTING_LINKS]]}
    with session_factory() as s:
        # An existing toolkit gets the setting too: it is sent with every call.
        settings = toolkit_config_for(s.get(Source, sid), {"settings": {"selected_tools": []}})["settings"]
        assert settings["additional_fields"] == "parent,components"
