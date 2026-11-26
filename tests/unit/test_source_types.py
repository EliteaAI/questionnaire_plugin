"""Source types over the fake platform: SharePoint, an existing toolkit, and the shared sync rules."""

import datetime as dt
import json

import pytest

from plugins.questionnaire_plugin.core.db.models import CatalogItem, Run, Source, SourceSync
from plugins.questionnaire_plugin.core.pipeline.runtime import FakeRunServices
from plugins.questionnaire_plugin.core.pipeline.stages import LeaseHandle, RunContext
from plugins.questionnaire_plugin.core.pipeline.sync import SyncFailed, SyncStage
from plugins.questionnaire_plugin.core.platform.client import IndexMeta, ToolInvocation
from plugins.questionnaire_plugin.core.platform.errors import PlatformError
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.runs.leasing import claim_run
from plugins.questionnaire_plugin.core.sources.service import (
    SourceError, SourceService, source_to_dict, status_line, toolkit_config_for, validate_mcp_tokens,
    validate_new_source, validate_source_patch,
)

P = 1
SITE = "https://example.sharepoint.com/sites/team"
CRED = {"id": 2, "type": "sharepoint", "section": "credentials", "elitea_title": "sp-cred", "label": "SP cred",
        "project_id": 1, "shared": False}
FILES = [{"Name": "Policy.docx", "Path": "/sites/team/Shared/Policy.docx", "Modified": "2026-01-01", "Link": "https://x/p"},
         {"Name": "Plan.pdf", "Path": "/sites/team/Shared/Plan.pdf", "Modified": "2026-01-02", "category": "Legal"}]


def _fake(**kw):
    fake = FakePlatformClient(**kw)
    fake.configurations.append(dict(CRED))
    return fake


def _sharepoint(sf, fake, **settings):
    data = validate_new_source({"name": "Team site", "type": "sharepoint",
                                "settings": {"site_url": SITE, "credential": "sp-cred", **settings}})
    with sf() as s:
        source = SourceService(fake).create_source(s, P, data)
        s.commit()
        return source.id


def _other(sf, fake, toolkit_id=1, index="idx"):
    data = validate_new_source({"name": "Mine", "type": "other_toolkit",
                                "settings": {"toolkit_id": toolkit_id, "index_name": index}})
    with sf() as s:
        source = SourceService(fake).create_source(s, P, data)
        s.commit()
        return source.id


def _own_toolkit(fake, *indexes):
    row = fake.create_toolkit(P, toolkit_type="confluence", name="Wiki", settings={})
    fake.index_states[row["id"]] = list(indexes)
    return row["id"]


@pytest.mark.parametrize("payload", [
    {"name": "a", "type": "uploaded_files"},
    {"name": "a", "type": "sharepoint", "settings": {"site_url": SITE, "credential": "c", "path": "Docs/Sub"}},
    {"name": "a", "type": "other_toolkit", "settings": {"toolkit_id": 3, "index_name": "idx"}},
])
def test_valid_source_per_type(payload):
    assert validate_new_source(payload)["type"] == payload["type"]


@pytest.mark.parametrize("payload", [
    {"name": "a", "type": "uploaded_files", "settings": {"path": "x"}},
    {"name": "a", "type": "sharepoint", "settings": {"site_url": "http://plain.example/x", "credential": "c"}},
    {"name": "a", "type": "sharepoint", "settings": {"site_url": SITE}},
    {"name": "a", "type": "sharepoint", "settings": {"site_url": SITE, "credential": "c", "path": "p" * 1025}},
    {"name": "a", "type": "sharepoint", "settings": {"site_url": SITE, "credential": "c", "toolkit_id": 1}},
    {"name": "a", "type": "other_toolkit", "settings": {"toolkit_id": True, "index_name": "i"}},
    {"name": "a", "type": "other_toolkit", "settings": {"toolkit_id": 1}},
    {"name": "a", "type": "confluence"},
])
def test_invalid_source_per_type_is_refused(payload):
    with pytest.raises(SourceError):
        validate_new_source(payload)


@pytest.mark.parametrize("site_url", [
    "https://evil.example/sites/team",
    "https://sharepoint.com.evil.example/sites/team",
    "https://evilsharepoint.com/sites/team",
    "https://x.sharepoint.com@evil.example/sites/team",
    "https://evil.example\\@x.sharepoint.com/sites/a",
    "https://user:pass@x.sharepoint.com/sites/a",
    "https://user@x.sharepoint.com/sites/a",
    "https://127.0.0.1/sites/team",
    "https://company.sharepoint.us/sites/team",
])
def test_sharepoint_site_on_another_host_is_refused_on_create_and_patch(site_url):
    with pytest.raises(SourceError, match="SharePoint address"):
        validate_new_source({"name": "a", "type": "sharepoint", "settings": {"site_url": site_url, "credential": "c"}})
    with pytest.raises(SourceError, match="SharePoint address"):
        validate_source_patch({"settings": {"site_url": site_url}}, "sharepoint")


@pytest.mark.parametrize("site_url", [
    "https://company.sharepoint.com/sites/team",
    "https://COMPANY.SharePoint.com:443/sites/team",
    "https://sharepoint.com/sites/team",
])
def test_sharepoint_host_names_are_accepted(site_url):
    payload = {"name": "a", "type": "sharepoint", "settings": {"site_url": site_url, "credential": "c"}}
    assert validate_new_source(payload)["settings"]["site_url"] == site_url


def test_listed_extra_hosts_extend_the_allowed_domains():
    hosts = ("sharepoint.us", "docs.corp.example")
    for site_url in ("https://gov.sharepoint.us/sites/a", "https://docs.corp.example/sites/a", "https://x.docs.corp.example/s"):
        data = validate_new_source({"name": "a", "type": "sharepoint", "settings": {"site_url": site_url, "credential": "c"}}, hosts)
        assert data["settings"]["site_url"] == site_url
        assert validate_source_patch({"settings": {"site_url": site_url}}, "sharepoint", hosts)
    with pytest.raises(SourceError, match="SharePoint address"):
        validate_new_source({"name": "a", "type": "sharepoint", "settings": {"site_url": "https://corp.example/s", "credential": "c"}}, hosts)


def test_patch_refuses_a_type_change_and_an_empty_body():
    with pytest.raises(SourceError, match="cannot change"):
        validate_source_patch({"type": "sharepoint"}, "uploaded_files")
    with pytest.raises(SourceError, match="nothing"):
        validate_source_patch({}, "sharepoint")


def test_sharepoint_toolkit_is_created_with_a_credential_reference(session_factory):
    fake = _fake()
    sid = _sharepoint(session_factory, fake, site_path="/sites/team")
    toolkit = fake.toolkits[1]
    assert toolkit["type"] == "sharepoint" and toolkit["name"] == f"questionnaire-src-{sid}"
    assert toolkit["settings"]["sharepoint_configuration"] == {"elitea_title": "sp-cred", "private": False}
    assert toolkit["settings"]["site_url"] == SITE and toolkit["settings"]["selected_tools"] == []
    assert toolkit["settings"]["pgvector_configuration"] == {"elitea_title": "fake-pgvector", "private": False}
    assert "bucket" not in toolkit["settings"] and not [c for c in fake.calls if c[0] == "ensure_bucket"]
    with session_factory() as s:
        assert s.get(Source, sid).index_name == f"qsrc{sid}"


def test_sharepoint_sync_writes_the_catalog_then_indexes_with_a_limit(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES})
    sid = _sharepoint(session_factory, fake, path="Policies", library="Shared Documents")
    with session_factory() as s:
        outcome = SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
        s.commit()
    tools = [c[1]["tool_name"] for c in fake.calls if c[0] == "test_toolkit_tool"]
    assert tools == ["get_files_list", "index_data"]
    listing, index = [c[1] for c in fake.calls if c[0] == "test_toolkit_tool"]
    assert listing["await_response"] is True and listing["tool_params"]["limit_files"] == 5000
    assert listing["tool_params"]["folder_name"] == "Policies" and listing["tool_params"]["form_name"] == "Shared Documents"
    assert index["await_response"] is False and index["tool_params"]["limit_files"] == 5000
    assert index["tool_params"]["path"] == "Policies" and index["tool_params"]["form_name"] == "Shared Documents"
    assert outcome.status == "running" and outcome.decision == "clean_reindex"
    with session_factory() as s:
        rows = {r.name: r for r in s.query(CatalogItem).filter_by(source_id=sid)}
        assert set(rows) == {"Policy.docx", "Plan.pdf"} and rows["Plan.pdf"].metadata_ == {"category": "Legal"}
        assert s.get(Source, sid).sync_state == "indexing" and s.query(SourceSync).one().added == 2


def test_sharepoint_second_sync_is_refused_while_the_listing_runs(session_factory):
    holder = {}

    def during_listing(config, params):
        with session_factory() as s2:
            try:
                SourceService(fake).start_sync(s2, P, s2.get(Source, sid), trigger="manual")
            except SourceError as exc:
                holder["error"] = str(exc)
        return FILES

    fake = _fake(tool_results={"get_files_list": during_listing})
    sid = _sharepoint(session_factory, fake)
    with session_factory() as s:
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
        s.commit()
    assert "already running" in holder["error"]
    assert sum(1 for c in fake.calls if c[0] == "test_toolkit_tool" and c[1]["tool_name"] == "get_files_list") == 1


def test_sharepoint_listing_failure_stores_the_error_and_frees_the_claim(session_factory):
    fake = _fake(tool_results={"get_files_list": ToolInvocation(success=False, error="boom")})
    sid = _sharepoint(session_factory, fake)
    with session_factory() as s:
        with pytest.raises(PlatformError):
            SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
        s.rollback()                      # callers roll back; the error must already be stored
    with session_factory() as s:
        src = s.get(Source, sid)
        assert src.status == "error" and src.sync_state == "error" and src.sync_lock_until is None
        assert s.query(CatalogItem).count() == 0 and s.query(SourceSync).count() == 0
        assert status_line(src) == "error"
        assert "boom" not in src.error and "tool_failed" in src.error   # platform text stays in the log
    fake.tool_results["get_files_list"] = FILES
    with session_factory() as s:
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")   # the slot is free again


def test_expired_listing_claim_does_not_block_patch_or_sync(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES})
    sid = _sharepoint(session_factory, fake)
    with session_factory() as s:
        src = s.get(Source, sid)
        src.sync_state, src.sync_lock_until = "indexing", dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
        s.commit()
        assert status_line(src) == "needs_sync"
        SourceService(fake).patch_source(P, src, {"name": "Renamed"})
        outcome = SourceService(fake).start_sync(s, P, src, trigger="manual")
    assert outcome.status == "running"


def test_sharepoint_authorization_hint_when_the_credential_needs_sign_in(session_factory):
    fake = _fake(tool_results={"get_files_list": ToolInvocation(success=False, requires_authorization=True)})
    sid = _sharepoint(session_factory, fake)
    with session_factory() as s, pytest.raises(SourceError, match="sign in"):
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
    with session_factory() as s:
        assert s.get(Source, sid).status == "error" and "sign in" in s.get(Source, sid).error
    assert not fake.started_tasks


TOKENS = {"cred-uuid:https://login.microsoftonline.com/tenant/v2.0": {"access_token": "user-token"}}


def _toolkit_calls(fake):
    return [c[1] for c in fake.calls if c[0] == "test_toolkit_tool"]


def test_sharepoint_sync_passes_the_user_tokens_to_the_listing_and_the_index_call(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES})
    sid = _sharepoint(session_factory, fake)
    with session_factory() as s:
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual", mcp_tokens=TOKENS)
        s.commit()
    listing, index = _toolkit_calls(fake)
    assert listing["mcp_tokens"] == TOKENS and index["mcp_tokens"] == TOKENS
    with session_factory() as s:
        stored = json.dumps([s.get(Source, sid).error, s.get(Source, sid).scope, s.query(SourceSync).one().report])
    assert "user-token" not in stored


def test_sharepoint_sync_without_tokens_sends_none(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES})
    sid = _sharepoint(session_factory, fake)
    with session_factory() as s:
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
    assert [call["mcp_tokens"] for call in _toolkit_calls(fake)] == [None, None]


def test_other_toolkit_sync_never_forwards_the_user_tokens(session_factory):
    fake = _fake()
    tk = _own_toolkit(fake, IndexMeta(state="completed", indexed=3, index_name="idx"))
    sid = _other(session_factory, fake, toolkit_id=tk)
    with session_factory() as s:
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual", mcp_tokens=TOKENS)
    assert all(call["mcp_tokens"] is None for call in _toolkit_calls(fake))


def test_sharepoint_listing_failure_with_tokens_does_not_store_or_log_them(session_factory, caplog):
    fake = _fake(tool_results={"get_files_list": ToolInvocation(success=False, error="sign-in rejected")})
    sid = _sharepoint(session_factory, fake)
    with session_factory() as s, pytest.raises(PlatformError):
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual", mcp_tokens=TOKENS)
    with session_factory() as s:
        assert "user-token" not in (s.get(Source, sid).error or "")
    assert "user-token" not in caplog.text


@pytest.mark.parametrize("payload", [
    "token", [], {"k": "tok"}, {"k": {}}, {"k": {"access_token": ""}}, {"k": {"access_token": 7}},
    {"": {"access_token": "t"}}, {"k" * 513: {"access_token": "t"}}, {"k": {"access_token": "t" * 8193}},
    {f"k{i}": {"access_token": "t"} for i in range(9)},
])
def test_mcp_tokens_of_a_wrong_shape_are_refused(payload):
    with pytest.raises(SourceError, match="mcp_tokens"):
        validate_mcp_tokens(payload)


def test_mcp_tokens_refusal_never_repeats_a_value():
    with pytest.raises(SourceError) as refused:
        validate_mcp_tokens({"SECRET-KEY" * 60: {"access_token": "SECRET-VALUE"}})
    with pytest.raises(SourceError) as wrong:
        validate_mcp_tokens({"k": {"access_token": 7, "refresh_token": "SECRET-VALUE"}})
    assert "SECRET" not in str(refused.value) + str(wrong.value)


def test_mcp_tokens_keep_only_the_access_token():
    raw = {"u:a": {"access_token": "t1", "refresh_token": "r", "issued_at": 1}}
    assert validate_mcp_tokens(raw) == {"u:a": {"access_token": "t1"}}
    assert validate_mcp_tokens(None) == {} and validate_mcp_tokens({}) == {}


def test_two_sharepoint_sources_have_their_own_toolkit_and_catalog(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES})
    first, second = _sharepoint(session_factory, fake), _sharepoint(session_factory, fake)
    with session_factory() as s:
        for sid in (first, second):
            SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
        s.commit()
        assert s.get(Source, first).toolkit_id != s.get(Source, second).toolkit_id
        assert [s.query(CatalogItem).filter_by(source_id=x).count() for x in (first, second)] == [2, 2]


def test_other_toolkit_with_a_completed_index_finishes_at_once(session_factory):
    fake = _fake()
    tid = _own_toolkit(fake, IndexMeta(state="completed", indexed=7, total=7, index_name="idx"))
    sid = _other(session_factory, fake, tid)
    with session_factory() as s:
        outcome = SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
        s.commit()
        src = s.get(Source, sid)
        assert outcome.status == "finished" and src.item_count == 7 and status_line(src) == "ok"
    assert not fake.started_tasks and not [c for c in fake.calls if c[0] == "create_toolkit" and c[1]["name"].startswith("questionnaire")]


def test_other_toolkit_with_a_running_index_finishes_when_the_toolkit_does(session_factory):
    running = IndexMeta(state="in_progress", indexed=1, total=5, index_name="idx")
    fake = _fake()
    tid = _own_toolkit(fake, running)
    sid = _other(session_factory, fake, tid)
    service = SourceService(fake)
    with session_factory() as s:
        assert service.start_sync(s, P, s.get(Source, sid), trigger="manual").status == "running"
        s.commit()
        fake.index_states[tid] = [IndexMeta(state="completed", indexed=5, total=5, index_name="idx")]
        assert service.refresh_sync(s, P, s.get(Source, sid)).status == "finished"
        assert s.get(Source, sid).item_count == 5


def test_other_toolkit_with_a_missing_index_stores_an_error(session_factory):
    fake = _fake()
    tid = _own_toolkit(fake, IndexMeta(state="completed", index_name="idx"))
    sid = _other(session_factory, fake, tid)
    fake.index_states[tid] = [IndexMeta(state="completed", index_name="other")]
    with session_factory() as s, pytest.raises(SourceError, match="not found"):
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
    with session_factory() as s:
        assert s.get(Source, sid).status == "error"


def test_other_toolkit_lost_on_the_platform_is_an_error_not_a_new_toolkit(session_factory):
    fake = _fake()
    tid = _own_toolkit(fake, IndexMeta(state="completed", index_name="idx"))
    sid = _other(session_factory, fake, tid)
    del fake.toolkits[tid]
    with session_factory() as s, pytest.raises(SourceError, match="removed"):
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
    with session_factory() as s:
        assert s.get(Source, sid).status == "error"
    assert sum(1 for c in fake.calls if c[0] == "create_toolkit") == 1     # only the test's own toolkit


def test_other_toolkit_stores_no_credential_and_picks_no_app_toolkit(session_factory):
    fake = _fake()
    tid = _own_toolkit(fake, IndexMeta(state="completed", index_name="idx"))
    sid = _other(session_factory, fake, tid)
    with session_factory() as s:
        src = s.get(Source, sid)
        assert src.credential_ref is None and source_to_dict(src)["credential"] is None
    app = fake.create_toolkit(P, toolkit_type="artifact", name="questionnaire-src-9", settings={})
    fake.index_states[app["id"]] = [IndexMeta(state="completed", index_name="idx")]
    with pytest.raises(SourceError, match="another source"), session_factory() as s:
        SourceService(fake).create_source(s, P, validate_new_source(
            {"name": "x", "type": "other_toolkit", "settings": {"toolkit_id": app["id"], "index_name": "idx"}}))


@pytest.mark.parametrize("fields,line", [
    ({"status": "new"}, "needs_sync"), ({"status": "settings_changed"}, "needs_sync"),
    ({"status": "files_pending_sync"}, "needs_sync"), ({"status": "ok"}, "ok"), ({"status": "partial"}, "ok"),
    ({"status": "error", "sync_state": "error"}, "error"),
    ({"status": "ok", "sync_state": "indexing", "sync_lock_until": dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)}, "syncing"),
])
def test_status_line_maps_each_state(fields, line):
    assert status_line(Source(type="uploaded_files", **fields)) == line


def test_source_dict_holds_no_secret_and_no_platform_settings(session_factory):
    fake = _fake()
    sid = _sharepoint(session_factory, fake)
    with session_factory() as s:
        body = source_to_dict(s.get(Source, sid))
    assert body["credential"] == {"elitea_title": "sp-cred", "label": "sp-cred"}
    assert body["settings"]["site_url"] == SITE and body["status_line"] == "needs_sync"
    text = json.dumps(body)
    assert "pgvector" not in text and "connection_string" not in text and "private" not in text


def test_uploaded_files_keep_the_artifact_toolkit_type():
    assert toolkit_config_for(Source(id=1, type="uploaded_files"), {})["type"] == "artifact"
    assert toolkit_config_for(Source(id=1, type="sharepoint", credential_ref="c", scope={"site_url": SITE}), {})["type"] == "sharepoint"


def test_credential_picker_offers_project_and_shared_rows_only():
    fake = _fake()
    fake.configurations += [
        {"type": "sharepoint", "elitea_title": "shared-cred", "label": "Shared", "project_id": 5, "shared": True},
        {"type": "sharepoint", "elitea_title": "personal", "label": "Mine", "project_id": 999, "shared": False}]
    titles = [c["elitea_title"] for c in SourceService(fake).offered_credentials(P)]
    assert titles == ["sp-cred", "shared-cred"]


def test_a_credential_the_picker_would_not_offer_is_refused(session_factory):
    fake = _fake()
    fake.configurations.append({"type": "sharepoint", "elitea_title": "personal", "label": "Mine", "project_id": 999, "shared": False})
    with pytest.raises(SourceError, match="not available"), session_factory() as s:
        SourceService(fake).create_source(s, P, validate_new_source(
            {"name": "x", "type": "sharepoint", "settings": {"site_url": SITE, "credential": "personal"}}))


def test_patch_marks_changed_settings_and_updates_the_toolkit(session_factory):
    fake = _fake()
    sid = _sharepoint(session_factory, fake)
    with session_factory() as s:
        src = s.get(Source, sid)
        src.status = "ok"
        data = validate_source_patch({"settings": {"site_url": SITE + "/other"}}, "sharepoint")
        SourceService(fake).patch_source(P, src, data)
        assert src.status == "settings_changed" and status_line(src) == "needs_sync"
    assert fake.toolkits[1]["settings"]["site_url"] == SITE + "/other"
    with session_factory() as s:
        src = s.get(Source, sid)
        src.status = "ok"
        SourceService(fake).patch_source(P, src, {"name": "Renamed"})
        assert src.status == "ok"       # a rename needs no new sync


def test_toolkit_picker_pages_past_one_hundred_and_hides_app_toolkits():
    fake = _fake()
    for n in range(150):
        fake.create_toolkit(P, toolkit_type="confluence", name=f"kit{n}", settings={})
    fake.create_toolkit(P, toolkit_type="artifact", name="questionnaire-src-1", settings={})
    names = [t["name"] for t in SourceService(fake).list_toolkit_choices(P)]
    assert len(names) == 150 and "questionnaire-src-1" not in names


def _sync_stage_for(sf, fake, source_id, started_by=77):
    """Run the sync stage for a run that another user started than the one who made the source."""
    with sf() as s:
        run = Run(project_id=P, name="Run", status=lifecycle.QUEUED, source_ids=[source_id], files=[],
                  started_by=started_by, worker_credential=b"fake")
        s.add(run)
        s.commit()
        run_id = run.id
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    ctx = RunContext(run_id=run_id, project_id=P, session_factory=sf, lease=LeaseHandle("w1"),
                     services=FakeRunServices(platform=fake, llm=None))
    return run_id, lambda: SyncStage(poll_seconds=0, sleep=lambda _seconds: None).execute(ctx)


def test_run_sync_stage_reuses_completed_other_toolkit_index(session_factory):
    fake = _fake()
    tid = _own_toolkit(fake, IndexMeta(state="completed", indexed=7, total=7, index_name="idx"))
    sid = _other(session_factory, fake, tid)
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    execute()
    with session_factory() as s:
        entry = s.get(Run, run_id).sources_snapshot[str(sid)]
        assert entry["index_name"] == "idx" and entry["toolkit_id"] == tid and entry["item_count"] == 7
        assert entry["decision"] == "up_to_date"
        assert s.get(Source, sid).status == "ok"
    assert not fake.started_tasks and not [c for c in fake.calls if c[0] == "test_toolkit_tool"]


def test_run_sync_stage_sends_the_stored_credential_reference_for_the_run_user(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES})
    sid = _sharepoint(session_factory, fake)
    fake.index_states[1] = [IndexMeta(state="completed", indexed=2, total=2, index_name=f"qsrc{sid}")]
    with session_factory() as s:
        stored = s.get(Source, sid).credential_ref
    run_id, execute = _sync_stage_for(session_factory, fake, sid, started_by=77)
    execute()
    sent = [c[1] for c in fake.calls if c[0] == "test_toolkit_tool"]
    assert [c["tool_name"] for c in sent] == ["get_files_list", "index_data"]
    for call in sent:
        assert call["toolkit_config"]["settings"]["sharepoint_configuration"] == {"elitea_title": stored, "private": False}
    assert stored == "sp-cred"
    with session_factory() as s:
        assert s.get(Run, run_id).started_by == 77 and s.get(Run, run_id).sources_snapshot[str(sid)]["item_count"] == 2


@pytest.mark.parametrize("status, has_index", [("ok", True), ("new", False)], ids=["good-index-is-reused", "no-index-fails-readably"])
def test_run_sync_stage_during_listing_claim_reuses_good_index_or_fails_readably(session_factory, status, has_index):
    fake = _fake(tool_results={"get_files_list": FILES})
    sid = _sharepoint(session_factory, fake)
    now = dt.datetime.now(dt.UTC)
    with session_factory() as s:
        src = s.get(Source, sid)
        src.sync_state, src.status = "indexing", status
        src.sync_lock_until = now + dt.timedelta(minutes=10)
        src.last_sync_at = now if has_index else None
        s.commit()
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    if has_index:
        execute()
        with session_factory() as s:
            assert s.get(Run, run_id).sources_snapshot[str(sid)]["decision"] == "up_to_date"
    else:
        with pytest.raises(SyncFailed, match="a sync is already running for this source"):
            execute()
        with session_factory() as s:
            assert s.get(Run, run_id).sources_snapshot == {}
    assert not [c for c in fake.calls if c[0] in ("test_toolkit_tool", "index_meta")]
