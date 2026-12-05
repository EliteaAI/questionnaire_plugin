"""Source types over the fake platform: SharePoint, Confluence, Jira, an existing toolkit and the shared sync rules."""

import datetime as dt
import json

import pytest
from plugins.questionnaire_plugin.core.db.models import (
    CatalogItem,
    Run,
    RunEvent,
    Source,
    SourceSync,
    SourceSyncItem,
    Topic,
)
from plugins.questionnaire_plugin.core.pipeline.runtime import FakeRunServices
from plugins.questionnaire_plugin.core.pipeline.stages import (
    LeaseHandle,
    RunCancelled,
    RunContext,
    RunWaitsForUser,
)
from plugins.questionnaire_plugin.core.pipeline.sync import FAILURE_TEXTS, SyncStage
from plugins.questionnaire_plugin.core.platform.client import IndexMeta, ToolInvocation
from plugins.questionnaire_plugin.core.platform.errors import (
    BudgetExceeded,
    CredentialExpired,
    PlatformError,
)
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.runs.leasing import claim_run
from plugins.questionnaire_plugin.core.sources.service import (
    INDEX_OK_STATUSES,
    ChangeCheckFailed,
    SourceError,
    SourceInUse,
    SourceService,
    SyncRunning,
    parse_change_report,
    source_to_dict,
    status_line,
    toolkit_config_for,
    validate_mcp_tokens,
    validate_new_source,
    validate_source_patch,
)
from plugins.questionnaire_plugin.tests.unit.test_sources import map_report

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
    {"name": "a", "type": "wiki"},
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


def test_sign_in_failure_keeps_the_status_and_error_of_a_source_with_a_good_index(session_factory):
    fake = _fake(tool_results={"get_files_list": ToolInvocation(success=False, requires_authorization=True)})
    sid = _sharepoint(session_factory, fake)
    _settle(session_factory, sid, status="partial", error="the listing stopped at 5000 files; narrow the folder or library")
    with session_factory() as s, pytest.raises(SourceError, match="sign in"):
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
    with session_factory() as s:
        src = s.get(Source, sid)
        assert (src.status, src.sync_state, src.sync_lock_until) == ("partial", "idle", None)
        assert src.error and "5000 files" in src.error and status_line(src) == "ok"
    fake.tool_results["get_files_list"] = FILES
    with session_factory() as s:
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")   # the slot is free again


def test_a_failed_start_of_a_source_never_synced_still_stores_the_error(session_factory):
    fake = _fake(tool_results={"get_files_list": ToolInvocation(success=False, requires_authorization=True)})
    sid = _sharepoint(session_factory, fake)
    with session_factory() as s, pytest.raises(SourceError):
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
    with session_factory() as s:
        assert (s.get(Source, sid).status, s.get(Source, sid).sync_state) == ("error", "error")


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


def _report(status, **fields):
    """A ``check_for_changes`` reply of the SDK."""
    return {"schema_version": 1, "index_name": "idx", "status": status, "listing_complete": True,
            "counts": {"added": 0, "changed": 0, "removed": 0, "unchanged": 1, "not_indexed": 0}, **fields}


def _toolkit_calls(fake, *, checks=False):
    """The toolkit tool calls in order; the change check is left out unless ``checks`` is set."""
    return [c[1] for c in fake.calls if c[0] == "test_toolkit_tool" and (checks or c[1]["tool_name"] != "check_for_changes")]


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
    fake.index_states[tid] = []   # the fake answers index_meta with "not_found" when the toolkit has no rows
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
    ({"status": "ok", "sync_state": "indexing", "sync_lock_until": dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)}, "ok"),   # a running sync is the flag `syncing`, not a status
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


def test_toolkit_vector_store_comes_only_from_the_current_project(session_factory):
    shared_only = FakePlatformClient(configurations=[
        {"id": 9, "type": "pgvector", "elitea_title": "other-project-db", "label": "x", "project_id": 7, "shared": True}])
    with session_factory() as s, pytest.raises(SourceError, match="no PgVector configuration"):
        SourceService(shared_only).create_source(s, P, validate_new_source({"name": "Files"}))
    mixed = FakePlatformClient(configurations=[
        {"id": 9, "type": "pgvector", "elitea_title": "other-project-db", "label": "x", "project_id": 7, "shared": True},
        {"id": 1, "type": "pgvector", "elitea_title": "own-db", "label": "own", "project_id": P, "shared": False}])
    with session_factory() as s:
        SourceService(mixed).create_source(s, P, validate_new_source({"name": "Files"}))
        s.commit()
    assert mixed.toolkits[1]["settings"]["pgvector_configuration"] == {"elitea_title": "own-db", "private": False}
    assert [c[1]["include_shared"] for c in mixed.calls if c[0] == "list_configurations"] == [False]


def test_patch_with_one_toolkit_field_checks_the_pair_against_the_stored_other_half(session_factory):
    fake = _fake()
    first = _own_toolkit(fake, IndexMeta(state="completed", index_name="idx"))
    second = _own_toolkit(fake, IndexMeta(state="completed", index_name="other"))
    sid = _other(session_factory, fake, first)
    service = SourceService(fake)
    with session_factory() as s:
        source = s.get(Source, sid)
        with pytest.raises(SourceError, match="no index with this name"):
            service.patch_source(P, source, {"settings": {"toolkit_id": second}})   # stored index_name "idx" is not in it
        with pytest.raises(SourceError, match="no index with this name"):
            service.patch_source(P, source, {"settings": {"index_name": "other"}})   # stored toolkit has no "other"
        assert (source.toolkit_id, source.index_name) == (first, "idx")
        service.patch_source(P, source, {"settings": {"index_name": "idx"}})
    with session_factory() as s:
        source = s.get(Source, sid)
        fake.index_states[second] = [IndexMeta(state="completed", index_name="idx")]
        service.patch_source(P, source, {"settings": {"toolkit_id": second}})
        assert source.toolkit_id == second and source.index_name == "idx"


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


def _sync_stage_for(sf, fake, source_id, started_by=77, sleep=lambda _seconds: None, overrides=None):
    """Run the sync stage for a run that another user started than the one who made the source.

    ``source_id`` is one id or a list of ids; ``overrides`` replaces project settings."""
    with sf() as s:
        run = Run(project_id=P, name="Run", status=lifecycle.QUEUED,
                  source_ids=list(source_id) if isinstance(source_id, list) else [source_id], files=[],
                  started_by=started_by, worker_credential=b"fake")
        s.add(run)
        s.commit()
        run_id = run.id
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    ctx = RunContext(run_id=run_id, project_id=P, session_factory=sf, lease=LeaseHandle("w1"),
                     services=FakeRunServices(platform=fake, llm=None, overrides=overrides or {}))
    return run_id, lambda: SyncStage(poll_seconds=0, sleep=sleep).execute(ctx)


def _stops_with(sf, run_id, execute, sid, code, *, count=1, total=1):
    """Run the stage to the point where it hands the choice to the user; returns the entry of the failed source."""
    with pytest.raises(RunWaitsForUser) as caught:
        execute()
    assert (caught.value.count, caught.value.total) == (count, total)
    with sf() as s:
        entry = s.get(Run, run_id).sources_snapshot[str(sid)]
    assert (entry["decision"], entry["error_code"], entry["error"]) == ("sync_failed", code, FAILURE_TEXTS[code])
    return entry


def test_run_sync_stage_reuses_completed_other_toolkit_index(session_factory):
    fake = _fake()
    tid = _own_toolkit(fake, IndexMeta(state="completed", indexed=7, total=7, index_name="idx"))
    sid = _other(session_factory, fake, tid)
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    execute()
    with session_factory() as s:
        entry = s.get(Run, run_id).sources_snapshot[str(sid)]
        assert entry["index_name"] == "idx" and entry["toolkit_id"] == tid and entry["item_count"] == 7
        assert entry["decision"] == "toolkit_index" and "index_updated_at" in entry
        assert (entry["added"], entry["changed"], entry["removed"]) == (0, 0, 0)
        assert s.get(Source, sid).status == "ok"
        assert "Sources up to date" in [e.message for e in s.query(RunEvent).filter_by(run_id=run_id)]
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


def test_the_sync_of_a_run_hands_the_sealed_run_session_to_the_map_refresh(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES})
    sid = _sharepoint(session_factory, fake)
    fake.index_states[1] = [IndexMeta(state="completed", indexed=2, total=2, index_name=f"qsrc{sid}")]
    _, execute = _sync_stage_for(session_factory, fake, sid)
    execute()
    with session_factory() as s:
        sync = s.query(SourceSync).one()
        assert (sync.trigger, sync.map_state, sync.map_credential) == ("run", "due", b"fake")


@pytest.mark.parametrize("status, has_index", [("ok", True), ("new", False)], ids=["with-index", "without-index"])
def test_a_sharepoint_run_waits_for_a_live_claim_and_saves_the_decision_of_that_sync(session_factory, status, has_index):
    fake = _fake(tool_results={"get_files_list": FILES})
    sid = _sharepoint(session_factory, fake)
    now = dt.datetime.now(dt.UTC)   # another sync lists the source; this run cannot check it, so it waits
    _settle(session_factory, sid, sync_state="indexing", status=status, last_sync_at=now if has_index else None,
            sync_lock_until=now + dt.timedelta(minutes=10))
    fake.index_states[1] = [IndexMeta(state="completed", indexed=2, total=2, index_name=f"qsrc{sid}")]
    waited = []

    def the_other_sync_starts_its_index(_seconds):
        assert _toolkit_calls(fake) == []   # the run starts nothing while the claim lives
        waited.append(True)
        assert len(waited) == 1
        _settle(session_factory, sid, sync_state="idle", status="new", last_sync_at=None, sync_lock_until=None)
        _sync(session_factory, fake, sid)

    run_id, execute = _sync_stage_for(session_factory, fake, sid, sleep=the_other_sync_starts_its_index)
    execute()
    with session_factory() as s:
        run = s.get(Run, run_id)
        entry = run.sources_snapshot[str(sid)]
        assert entry["decision"] == "clean_reindex" and run.stale_sources is False
        assert entry["sync_id"] == s.query(SourceSync).one().id
    assert len([task for task in fake.started_tasks if task[0] == "index_data"]) == 1


@pytest.mark.parametrize("lock_minutes, polls", [
    (10, 2),
    # a dead listing leaves an expired lock: the run takes it over and lists again
    (-1, 0),
], ids=["live-lock-is-waited-for", "expired-lock-is-synced-again"])
@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_run_sync_stage_does_not_reuse_a_confluence_or_jira_index_marked_as_listing(
        session_factory, source_type, lock_minutes, polls):
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": _search_reply([]), "search_using_jql": []})
    sid = _add(session_factory, fake, source_type)
    _settle(session_factory, sid, sync_state="indexing",
            sync_lock_until=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=lock_minutes))
    waited = []

    def expire_the_claim_on_the_second_poll(_seconds):
        assert _toolkit_calls(fake) == []   # the run starts nothing while the claim lives
        waited.append(True)
        assert len(waited) <= 2
        if len(waited) == 2:
            _settle(session_factory, sid, sync_state="indexing",
                    sync_lock_until=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1))

    run_id, execute = _sync_stage_for(session_factory, fake, sid, sleep=expire_the_claim_on_the_second_poll)
    # the run's own listing is empty, so it ends here
    _stops_with(session_factory, run_id, execute, sid, "sync_failed")
    messages = _run_events(session_factory, run_id)
    assert sum(m.endswith("waiting for the sync already running") for m in messages) == min(polls, 1)
    assert len(waited) == polls and len(_toolkit_calls(fake)) == 1


# ---------------------------------------------------------------- category column, file types, clean marker

def _settle(sf, sid, **fields):
    """A source that finished a sync earlier: idle, with a last sync time."""
    with sf() as s:
        src = s.get(Source, sid)
        src.sync_state, src.sync_lock_owner, src.sync_lock_until = "idle", None, None
        src.last_sync_at, src.status = dt.datetime.now(dt.UTC), "ok"
        for key, value in fields.items():
            setattr(src, key, value)
        s.commit()


def _patch(sf, fake, sid, settings):
    with sf() as s:
        SourceService(fake).patch_source(P, s.get(Source, sid), validate_source_patch({"settings": settings}, "sharepoint"))
        s.commit()


def _sync(sf, fake, sid, trigger="manual"):
    with sf() as s:
        outcome = SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger=trigger)
        s.commit()
        return outcome


@pytest.mark.parametrize("column, expected", [
    ("_Category", {"library_lists": ["Policies"], "metadata_fields": ["_Category=category"]}), ("", {})])
def test_sharepoint_listing_sends_library_fields_only_with_a_category_column(session_factory, column, expected):
    fake = _fake(tool_results={"get_files_list": FILES})
    sid = _sharepoint(session_factory, fake, library="Policies", category_field=column)
    _sync(session_factory, fake, sid)
    listing, index = _toolkit_calls(fake)
    sent = {k: v for k, v in listing["tool_params"].items() if k in ("library_lists", "metadata_fields")}
    assert sent == expected
    assert "library_lists" not in index["tool_params"] and "metadata_fields" not in index["tool_params"]


@pytest.mark.parametrize("raw, expected", [
    ("  Legal  ", "Legal"), (7, "7"), (2.5, "2.5"), (["", " ", "HR", "Legal"], "HR"), ([], None), ("   ", None),
    ("x" * 300, "x" * 255), ("  " + "y" * 254 + "  z", "y" * 254), (True, None), ({"a": 1}, None), (None, None),
    ("Zażółć gęślą jaźń", "Zażółć gęślą jaźń"), ("İ" * 300, "İ" * 255)])
def test_sharepoint_catalog_stores_the_category_of_each_file(session_factory, raw, expected):
    fake = _fake(tool_results={"get_files_list": [{"Name": "A.pdf", "Path": "/a/A.pdf", "category": raw}]})
    sid = _sharepoint(session_factory, fake, library="Policies", category_field="_Category")
    _sync(session_factory, fake, sid)
    with session_factory() as s:
        assert s.query(CatalogItem).filter_by(source_id=sid).one().metadata_ == ({"category": expected} if expected else {})


@pytest.mark.parametrize("column", ["_Category", "Document Area", "Sub-area.v2", "c" * 64])
def test_category_column_shape_accepts_plain_column_names(column):
    data = validate_new_source({"name": "a", "type": "sharepoint", "settings": {
        "site_url": SITE, "credential": "c", "library": "Docs", "category_field": column}})
    assert data["settings"]["category_field"] == column


@pytest.mark.parametrize("column", ["a=b", "*", "x,y", "c" * 65, "<b>", "line\nbreak", "tab\tx", "a;b", "näme", ["x"], 5])
def test_category_column_shape_refuses_anything_that_could_change_the_mapping(column):
    with pytest.raises(SourceError, match="category_field|text of at most"):
        validate_new_source({"name": "a", "type": "sharepoint", "settings": {
            "site_url": SITE, "credential": "c", "library": "Docs", "category_field": column}})
    with pytest.raises(SourceError):
        validate_source_patch({"settings": {"category_field": column}}, "sharepoint")


@pytest.mark.parametrize("blank", ["", "   ", None])
def test_blank_category_column_clears_the_setting(session_factory, blank):
    fake = _fake()
    sid = _sharepoint(session_factory, fake, library="Docs", category_field="_Category")
    _patch(session_factory, fake, sid, {"category_field": blank})
    with session_factory() as s:
        assert source_to_dict(s.get(Source, sid))["settings"]["category_field"] == ""


def test_category_column_needs_the_library(session_factory):
    fake = _fake()
    with pytest.raises(SourceError, match="needs the library"), session_factory() as s:
        SourceService(fake).create_source(s, P, validate_new_source({"name": "a", "type": "sharepoint", "settings": {
            "site_url": SITE, "credential": "sp-cred", "category_field": "_Category"}}))
    sid = _sharepoint(session_factory, fake, library="Docs", category_field="_Category")
    with session_factory() as s, pytest.raises(SourceError, match="needs the library"):
        # clearing the library while the column stays would leave the merged state broken
        SourceService(fake).patch_source(P, s.get(Source, sid), validate_source_patch({"settings": {"library": ""}}, "sharepoint"))
    with session_factory() as s:
        SourceService(fake).patch_source(P, s.get(Source, sid), validate_source_patch(
            {"settings": {"library": "", "category_field": ""}}, "sharepoint"))   # both cleared together is fine
    plain = _sharepoint(session_factory, fake)
    with session_factory() as s, pytest.raises(SourceError, match="needs the library"):
        SourceService(fake).patch_source(P, s.get(Source, plain), validate_source_patch(
            {"settings": {"category_field": "_Category"}}, "sharepoint"))


@pytest.mark.parametrize("types", [[".pdf"], [".pdf", ".docx"], []])
def test_file_types_of_the_indexers_are_accepted(types):
    data = validate_new_source({"name": "a", "type": "sharepoint", "settings": {
        "site_url": SITE, "credential": "c", "file_types": types}})
    assert data["settings"]["file_types"] == types


@pytest.mark.parametrize("types", [[".exe"], [".pdf", ".pdf"], ["pdf;docx"], ".pdf", [".pdf", 3], [None], ["\x00.pdf"], [".PDF"], {"a": 1}])
def test_file_types_outside_the_offer_are_refused(types):
    with pytest.raises(SourceError, match="file_types"):
        validate_new_source({"name": "a", "type": "sharepoint", "settings": {
            "site_url": SITE, "credential": "c", "file_types": types}})
    with pytest.raises(SourceError, match="file_types"):
        validate_source_patch({"settings": {"file_types": types}}, "sharepoint")


def test_file_types_belong_to_sharepoint_only():
    with pytest.raises(SourceError, match="unknown settings"):
        validate_new_source({"name": "a", "type": "uploaded_files", "settings": {"file_types": [".pdf"]}})


@pytest.mark.parametrize("types", [[".pdf", ".docx"], []], ids=["set", "empty"])
def test_sharepoint_sync_sends_file_types_to_listing_and_index(session_factory, types):
    fake = _fake(tool_results={"get_files_list": FILES})
    sid = _sharepoint(session_factory, fake, file_types=types)
    _sync(session_factory, fake, sid)
    for call in _toolkit_calls(fake):
        assert call["tool_params"].get("include_extensions") == (types or None)


def test_sharepoint_sync_of_an_old_source_without_file_types_sends_none(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES})
    sid = _sharepoint(session_factory, fake)
    _sync(session_factory, fake, sid)
    assert all("include_extensions" not in call["tool_params"] for call in _toolkit_calls(fake))


@pytest.mark.parametrize("change", [
    {"site_url": "https://other.sharepoint.com/sites/b"}, {"path": "Other"}, {"library": "Other"},
    {"file_types": [".pdf"]}, {"credential": "sp-cred-2"}, {"site_path": "/sites/b"}])
def test_scope_change_forces_clean_index_on_next_sync(session_factory, change):
    fake = _fake(tool_results={"get_files_list": FILES}, index_states={1: [IndexMeta(state="completed", indexed=2, total=2)]})
    fake.configurations.append({**CRED, "id": 3, "elitea_title": "sp-cred-2", "label": "Two"})
    sid = _sharepoint(session_factory, fake, library="Docs")
    _settle(session_factory, sid)
    _patch(session_factory, fake, sid, change)
    _sync(session_factory, fake, sid)
    assert _toolkit_calls(fake)[1]["tool_params"]["clean_index"] is True
    with session_factory() as s:
        assert "clean_next_sync" not in (s.get(Source, sid).scope or {})      # settled by the accepted index start
    _settle(session_factory, sid)
    fake.calls.clear()
    _sync(session_factory, fake, sid)
    assert _toolkit_calls(fake)[1]["tool_params"]["clean_index"] is False


def test_a_name_only_patch_and_an_unchanged_scope_keep_the_index(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES}, index_states={1: [IndexMeta(state="completed", indexed=2, total=2)]})
    sid = _sharepoint(session_factory, fake, library="Docs", file_types=[".pdf"])
    _settle(session_factory, sid)
    with session_factory() as s:
        SourceService(fake).patch_source(P, s.get(Source, sid), validate_source_patch({"name": "Renamed"}, "sharepoint"))
        s.commit()
    _patch(session_factory, fake, sid, {"library": "Docs", "file_types": [".pdf"]})
    _sync(session_factory, fake, sid)
    assert _toolkit_calls(fake)[1]["tool_params"]["clean_index"] is False


def test_scope_and_category_change_together_clean_and_write_new_categories(session_factory):
    fake = _fake(tool_results={"get_files_list": [{"Name": "A.pdf", "Path": "/a/A.pdf", "category": "Legal"}]})
    sid = _sharepoint(session_factory, fake, library="Docs")
    _sync(session_factory, fake, sid)
    _settle(session_factory, sid)
    _patch(session_factory, fake, sid, {"path": "Policies", "category_field": "_Category"})
    fake.calls.clear()
    _sync(session_factory, fake, sid)
    listing, index = _toolkit_calls(fake)
    assert listing["tool_params"]["metadata_fields"] == ["_Category=category"] and index["tool_params"]["clean_index"] is True
    with session_factory() as s:
        assert s.query(CatalogItem).filter_by(source_id=sid).one().metadata_ == {"category": "Legal"}


def test_category_change_alone_lists_again_without_clean_index(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES}, index_states={1: [IndexMeta(state="completed", indexed=2, total=2)]})
    sid = _sharepoint(session_factory, fake, library="Docs")
    _settle(session_factory, sid)
    _patch(session_factory, fake, sid, {"category_field": "_Category"})
    with session_factory() as s:
        src = s.get(Source, sid)
        assert src.status == "settings_changed" and "clean_next_sync" not in (src.scope or {})
    _sync(session_factory, fake, sid)
    listing, index = _toolkit_calls(fake)
    assert listing["tool_params"]["metadata_fields"] == ["_Category=category"] and index["tool_params"]["clean_index"] is False


def test_failed_sync_keeps_the_clean_marker_out_of_the_response(session_factory):
    fake = _fake(tool_results={"get_files_list": ToolInvocation(success=False, error="boom")})
    sid = _sharepoint(session_factory, fake, library="Docs")
    _settle(session_factory, sid)
    _patch(session_factory, fake, sid, {"path": "Policies"})
    with session_factory() as s, pytest.raises(PlatformError):
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
    with session_factory() as s:
        src = s.get(Source, sid)
        assert src.scope["clean_next_sync"] is True and "clean_next_sync" not in json.dumps(source_to_dict(src))
    fake.tool_results["get_files_list"] = FILES
    fake.calls.clear()
    _sync(session_factory, fake, sid)
    assert _toolkit_calls(fake)[1]["tool_params"]["clean_index"] is True


def test_other_toolkit_source_gets_no_clean_marker(session_factory):
    fake = _fake()
    first = _own_toolkit(fake, IndexMeta(state="completed", index_name="idx"), IndexMeta(state="completed", index_name="idx2"))
    sid = _other(session_factory, fake, first)
    with session_factory() as s:
        SourceService(fake).patch_source(P, s.get(Source, sid), validate_source_patch(
            {"settings": {"index_name": "idx2"}}, "other_toolkit"))
        assert "clean_next_sync" not in (s.get(Source, sid).scope or {})


def test_patch_after_a_committed_claim_answers_conflict(session_factory):
    fake = _fake()
    sid = _sharepoint(session_factory, fake)
    with session_factory() as stale:
        source = stale.get(Source, sid)            # read while the source is idle
        with session_factory() as other:
            row = other.get(Source, sid)
            row.sync_state = "indexing"
            row.sync_lock_until = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=10)
            other.commit()                          # a second request claims the source and commits
        with pytest.raises(SyncRunning):
            SourceService(fake).patch_source(P, source, {"name": "late"})
    with session_factory() as s:
        assert s.get(Source, sid).name == "Team site"


def test_sync_running_is_a_source_error_for_the_three_sites(session_factory):
    assert issubclass(SyncRunning, SourceError)
    fake = _fake(tool_results={"get_files_list": FILES})
    sharepoint = _sharepoint(session_factory, fake)
    other = _other(session_factory, fake, _own_toolkit(fake, IndexMeta(state="completed", index_name="idx")))
    for sid in (sharepoint, other):
        _settle(session_factory, sid, sync_state="indexing", sync_lock_until=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1))
        with session_factory() as s, pytest.raises(SyncRunning):
            SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
    with session_factory() as s, pytest.raises(SyncRunning):
        SourceService(fake).patch_source(P, s.get(Source, sharepoint), {"name": "x"})
    with session_factory() as s, pytest.raises(SourceError) as other_error:
        validate_source_patch({"role": "boss"}, "sharepoint")
    assert not isinstance(other_error.value, SyncRunning)


def test_other_toolkit_repeated_index_name_uses_the_newest_row(session_factory):
    newest = IndexMeta(state="completed", indexed=9, index_name="idx")
    fake = _fake()
    tid = _own_toolkit(fake, newest, IndexMeta(state="failed", indexed=1, index_name="idx"))
    picker = SourceService(fake).list_toolkit_indexes(P, tid)
    assert picker == [{"index_name": "idx", "state": "completed", "indexed": 9}]
    sid = _other(session_factory, fake, tid)
    with session_factory() as s:
        outcome = SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
        s.commit()
    assert outcome.status == "finished"
    assert any(c[0] == "index_meta" and c[1]["index_name"] == "idx" for c in fake.calls)


def test_listing_at_the_file_limit_keeps_unseen_rows_and_says_so(session_factory):
    listed = [{"Name": f"F{i}.pdf", "Path": f"/d/F{i}.pdf"} for i in range(5000)]
    fake = _fake(tool_results={"get_files_list": listed},
                 index_states={1: [IndexMeta(state="completed", indexed=5000, total=5000)]})
    sid = _sharepoint(session_factory, fake)
    with session_factory() as s:
        s.add(CatalogItem(project_id=P, source_id=sid, item_key="/d/Old.pdf", kind="file", name="Old.pdf", metadata_={}))
        s.commit()
    with session_factory() as s:
        service = SourceService(fake)
        service.start_sync(s, P, s.get(Source, sid), trigger="manual")
        s.commit()
        outcome = service.refresh_sync(s, P, s.get(Source, sid))
        s.commit()
        src = s.get(Source, sid)
        assert outcome.status == "finished" and outcome.message.startswith("the listing stopped at 5000")
        assert src.status == "partial" and status_line(src) == "ok" and "5000 files" in src.error
        assert s.query(CatalogItem).filter_by(source_id=sid, name="Old.pdf").one().removed_at is None
        assert s.query(SourceSync).one().report["capped"] is True


def test_listing_below_the_file_limit_removes_unseen_rows(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES}, index_states={1: [IndexMeta(state="completed", indexed=2, total=2)]})
    sid = _sharepoint(session_factory, fake)
    with session_factory() as s:
        s.add(CatalogItem(project_id=P, source_id=sid, item_key="/d/Old.pdf", kind="file", name="Old.pdf", metadata_={}))
        s.commit()
    with session_factory() as s:
        service = SourceService(fake)
        service.start_sync(s, P, s.get(Source, sid), trigger="manual")
        service.refresh_sync(s, P, s.get(Source, sid))
        s.commit()
        assert s.query(CatalogItem).filter_by(source_id=sid, name="Old.pdf").one().removed_at is not None
        assert s.get(Source, sid).status == "ok" and s.get(Source, sid).error is None


def _row(session_factory, sid, key):
    with session_factory() as s:
        s.add(CatalogItem(project_id=P, source_id=sid, item_key=key, kind="file", name=key.rsplit("/", 1)[-1], metadata_={}))
        s.commit()


def _live(session_factory, sid, key):
    with session_factory() as s:
        return s.query(CatalogItem).filter_by(source_id=sid, item_key=key).one().removed_at is None


def _sync_and_poll(session_factory, fake, sid):
    with session_factory() as s:
        service = SourceService(fake)
        service.start_sync(s, P, s.get(Source, sid), trigger="manual")
        s.commit()
        outcome = service.refresh_sync(s, P, s.get(Source, sid))
        s.commit()
        return outcome


def test_capped_listing_after_a_scope_change_removes_the_old_location_rows(session_factory):
    listed = [{"Name": f"F{i}.pdf", "Path": f"/new/F{i}.pdf"} for i in range(5000)]
    fake = _fake(tool_results={"get_files_list": listed},
                 index_states={1: [IndexMeta(state="completed", indexed=5000, total=5000)]})
    sid = _sharepoint(session_factory, fake, path="Old")
    _settle(session_factory, sid)
    _row(session_factory, sid, "/old/Gone.pdf")
    _patch(session_factory, fake, sid, {"path": "New"})
    outcome = _sync_and_poll(session_factory, fake, sid)
    assert not _live(session_factory, sid, "/old/Gone.pdf")
    with session_factory() as s:
        assert s.query(SourceSync).one().report["capped"] is True
        assert s.get(Source, sid).status == "partial" and outcome.message.startswith("the listing stopped at 5000")


def test_capped_listing_without_a_scope_change_keeps_unseen_rows(session_factory):
    listed = [{"Name": f"F{i}.pdf", "Path": f"/d/F{i}.pdf"} for i in range(5000)]
    fake = _fake(tool_results={"get_files_list": listed},
                 index_states={1: [IndexMeta(state="completed", indexed=5000, total=5000)]})
    sid = _sharepoint(session_factory, fake)
    _settle(session_factory, sid)
    _row(session_factory, sid, "/d/Old.pdf")
    _sync_and_poll(session_factory, fake, sid)
    assert _live(session_factory, sid, "/d/Old.pdf")


def test_listing_at_the_limit_with_a_dropped_row_counts_as_capped(session_factory):
    listed = [{"Name": f"F{i}.pdf", "Path": f"/d/F{i}.pdf"} for i in range(4999)] + [{"Name": "", "Path": ""}]
    fake = _fake(tool_results={"get_files_list": listed},
                 index_states={1: [IndexMeta(state="completed", indexed=4999, total=4999)]})
    sid = _sharepoint(session_factory, fake)
    _settle(session_factory, sid)
    _row(session_factory, sid, "/d/Old.pdf")
    _sync_and_poll(session_factory, fake, sid)
    assert _live(session_factory, sid, "/d/Old.pdf")
    with session_factory() as s:
        assert s.query(SourceSync).one().report["capped"] is True


def test_listing_below_the_limit_with_a_dropped_row_still_removes_unseen_rows(session_factory):
    listed = [*FILES, {"Name": "", "Path": ""}]
    fake = _fake(tool_results={"get_files_list": listed}, index_states={1: [IndexMeta(state="completed", indexed=2, total=2)]})
    sid = _sharepoint(session_factory, fake)
    _settle(session_factory, sid)
    _row(session_factory, sid, "/d/Old.pdf")
    _sync_and_poll(session_factory, fake, sid)
    assert not _live(session_factory, sid, "/d/Old.pdf")


def _meta_at(state, seconds_ago, **fields):
    updated = dt.datetime.now(dt.UTC).timestamp() - seconds_ago
    return IndexMeta(state=state, index_name="idx", raw={"metadata": {"updated_on": updated}}, **fields)


@pytest.mark.parametrize("old_state", ["completed", "failed", "cancelled"])
def test_poll_ignores_a_terminal_row_of_an_earlier_run_until_a_new_one_comes(session_factory, old_state):
    # The first row is read by the sync start (it looks for an index before it decides), the next two by the polls.
    fake = _fake(tool_results={"get_files_list": FILES},
                 index_states={1: [_meta_at(old_state, 3600, indexed=9), _meta_at(old_state, 3600, indexed=9),
                                   _meta_at("completed", 0, indexed=2, total=2)]})
    sid = _sharepoint(session_factory, fake)
    _settle(session_factory, sid)
    first = _sync_and_poll(session_factory, fake, sid)
    assert first.status == "running"
    with session_factory() as s:
        assert s.get(Source, sid).sync_state == "indexing" and s.query(SourceSync).one().status == "running"
        second = SourceService(fake).refresh_sync(s, P, s.get(Source, sid))
        s.commit()
        assert second.status == "finished" and s.get(Source, sid).status == "ok"


def test_poll_fails_a_sync_that_only_ever_sees_a_row_of_an_earlier_run(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES}, index_states={1: [_meta_at("completed", 3600, indexed=9)]})
    sid = _sharepoint(session_factory, fake)
    _settle(session_factory, sid)
    _sync_and_poll(session_factory, fake, sid)
    with session_factory() as s:
        row = s.query(SourceSync).one()
        row.started_at = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=11)
        s.commit()
        outcome = SourceService(fake).refresh_sync(s, P, s.get(Source, sid))
        s.commit()
        assert outcome.status == "failed" and s.get(Source, sid).status == "error"
        assert s.get(Source, sid).error == "index was never created by the platform"


def test_other_toolkit_poll_accepts_a_row_older_than_the_sync(session_factory):
    fake = _fake()
    tid = _own_toolkit(fake, _meta_at("running", 7200, indexed=1), _meta_at("completed", 3600, indexed=5))
    sid = _other(session_factory, fake, tid)
    first = _sync_and_poll(session_factory, fake, sid)
    assert first.status == "finished" and first.item_count == 5


def test_poll_accepts_a_row_without_an_index_time(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES}, index_states={1: [IndexMeta(state="completed", indexed=2, total=2)]})
    sid = _sharepoint(session_factory, fake)
    _settle(session_factory, sid)
    assert _sync_and_poll(session_factory, fake, sid).status == "finished"


def test_status_line_has_three_values_and_a_running_flag(session_factory):
    soon, past = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1), dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
    rows = [
        ({"status": "ok"}, "ok", False),
        ({"status": "error", "sync_state": "error"}, "error", False),
        ({"status": "settings_changed"}, "needs_sync", False),
        ({"status": "error", "sync_state": "indexing", "sync_lock_until": soon}, "error", True),
        ({"status": "ok", "sync_state": "indexing", "sync_lock_until": soon}, "ok", True),
        ({"status": "ok", "sync_state": "indexing", "sync_lock_until": past}, "ok", False),    # a dead sync is not running
        ({"status": "new", "sync_state": "indexing", "sync_lock_until": None}, "needs_sync", False),
    ]
    for fields, line, syncing in rows:
        body = source_to_dict(Source(id=1, type="uploaded_files", name="n", role="primary", enabled=True, **fields))
        assert (body["status_line"], body["syncing"]) == (line, syncing), fields


@pytest.mark.parametrize("kind", ["sharepoint", "uploaded"])
def test_claim_of_an_expired_lock_closes_the_old_running_sync(session_factory, kind):
    fake = _fake(tool_results={"get_files_list": FILES})
    if kind == "sharepoint":
        sid = _sharepoint(session_factory, fake)
    else:
        with session_factory() as s:
            source = Source(project_id=P, name="Docs", type="uploaded_files", scope={})
            s.add(source)
            s.commit()
            sid = source.id
            fake.buckets[P][f"questionnaire-{P}-src-{sid}"] = {"a.pdf": b"x"}
    old = dt.datetime.now(dt.UTC) - dt.timedelta(hours=7)
    with session_factory() as s:
        s.add(SourceSync(project_id=P, source_id=sid, trigger="manual", decision="clean_reindex", started_at=old, status="running", report={}))
        src = s.get(Source, sid)
        src.sync_state, src.sync_lock_until = "indexing", dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)
        s.commit()
    _sync(session_factory, fake, sid)
    with session_factory() as s:
        rows = s.query(SourceSync).order_by(SourceSync.id).all()
        assert [r.status for r in rows] == ["failed", "running"]
        assert rows[0].report["error"] == "the sync stopped before it finished" and rows[0].finished_at is not None


def test_a_live_sync_row_is_never_closed(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES})
    sid = _sharepoint(session_factory, fake)
    with session_factory() as s:
        s.add(SourceSync(project_id=P, source_id=sid, trigger="manual", decision="add_only", started_at=dt.datetime.now(dt.UTC), status="running", report={}))
        src = s.get(Source, sid)
        src.sync_state, src.sync_lock_until = "indexing", dt.datetime.now(dt.UTC) + dt.timedelta(hours=5)
        s.commit()
    with session_factory() as s, pytest.raises(SyncRunning):
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
    with session_factory() as s:
        assert [r.status for r in s.query(SourceSync)] == ["running"]


@pytest.mark.parametrize("link, kept", [
    ("https://x.sharepoint.com/sites/a/p.docx", True), ("  https://x.sharepoint.com/p  ", True), ("javascript:alert(1)", False),
    ("file:///etc/passwd", False), ("/relative/path", False), ("data:text/html,x", False), ("", False), (None, False), (5, False)])
def test_catalog_keeps_only_safe_links(session_factory, link, kept):
    fake = _fake(tool_results={"get_files_list": [{"Name": "A.pdf", "Path": "/a/A.pdf", "Link": link}]})
    sid = _sharepoint(session_factory, fake)
    _sync(session_factory, fake, sid)
    with session_factory() as s:
        assert s.query(CatalogItem).filter_by(source_id=sid).one().url == (link.strip() if kept else None)


def test_finished_sync_stores_the_index_time_of_the_toolkit(session_factory):
    fake = _fake()
    meta = IndexMeta(state="completed", indexed=3, index_name="idx", raw={"metadata": {"updated_on": 1_700_000_000}})
    sid = _other(session_factory, fake, _own_toolkit(fake, meta))
    with session_factory() as s:
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
        s.commit()
        body = source_to_dict(s.get(Source, sid))
        assert body["toolkit_indexed_at"] == "2023-11-14T22:13:20+00:00"
        assert s.query(SourceSync).one().report["index_updated_at"] == "2023-11-14T22:13:20+00:00"


@pytest.mark.parametrize("raw", [{}, {"metadata": {}}, {"metadata": {"updated_on": "soon"}}, {"metadata": {"updated_on": True}},
                                 {"metadata": {"updated_on": 1e30}}, {"metadata": "x"}])
def test_finished_sync_without_a_usable_index_time_says_unknown(session_factory, raw):
    fake = _fake()
    sid = _other(session_factory, fake, _own_toolkit(fake, IndexMeta(state="completed", indexed=3, index_name="idx", raw=raw)))
    with session_factory() as s:
        SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual")
        s.commit()
        assert source_to_dict(s.get(Source, sid))["toolkit_indexed_at"] is None


# ----------------------------------------------------------------------------- Confluence and Jira

CONF_CRED = {"id": 3, "type": "confluence", "section": "credentials", "elitea_title": "conf-cred", "label": "Conf cred",
             "project_id": 1, "shared": False, "data": {"token": "hidden-confluence-token"}}
JIRA_CRED = {"id": 4, "type": "jira", "section": "credentials", "elitea_title": "jira-cred", "label": "Jira cred",
             "project_id": 1, "shared": False, "data": {"token": "hidden-jira-token"}}
SCOPES = {"confluence": {"space_key": "DOCS", "credential": "conf-cred"},
          "jira": {"project_key": "OPS", "credential": "jira-cred"}}


def _atlassian_fake(**kw):
    fake = _fake(**kw)
    fake.configurations += [dict(CONF_CRED), dict(JIRA_CRED)]
    return fake


def _valid(source_type, **settings):
    return validate_new_source({"name": "Listed", "type": source_type, "settings": settings})


def _add(sf, fake, source_type, **settings):
    data = _valid(source_type, **(settings or SCOPES[source_type]))
    with sf() as s:
        source = SourceService(fake).create_source(s, P, data)
        s.commit()
        return source.id


def _change(sf, fake, sid, settings):
    with sf() as s:
        source = s.get(Source, sid)
        SourceService(fake).patch_source(P, source, validate_source_patch({"settings": settings}, source.type))
        s.commit()


def _read_rules(user=(), group=()):
    """The read restrictions of a page as the search reply expands them; two empty lists are an open page."""
    return {"read": {"restrictions": {"user": {"results": list(user)}, "group": {"results": list(group)}}}}


def _page(number, ancestors=(), **restricted_to):
    return {"id": str(number), "title": f"Page {number}", "version": {"number": 3},
            "_links": {"webui": f"/spaces/DOCS/pages/{number}"}, "restrictions": _read_rules(**restricted_to),
            "ancestors": list(ancestors)}


def _parent(**restricted_to):
    return {"id": "9", "restrictions": _read_rules(**restricted_to)}


EXPAND = ("version,restrictions.read.restrictions.user,restrictions.read.restrictions.group,"
          "ancestors.restrictions.read.restrictions.user,ancestors.restrictions.read.restrictions.group")


def _search_reply(results, next_link=None, status="200OK"):
    links = {"base": "https://wiki.example/wiki", **({"next": next_link} if next_link else {})}
    return f"HTTP: GETrest/api/content/search -> {status}{json.dumps({'results': results, '_links': links})}"


def _issue(number, **fields):
    return {"key": f"OPS-{number}", "summary": f"Fix {number}", "updated": "2026-02-03T10:00:00.000+0000",
            "url": f"https://jira.example/browse/OPS-{number}", **fields}


def test_confluence_space_source_is_valid_and_stores_its_scope(session_factory):
    sid = _add(session_factory, _atlassian_fake(), "confluence")
    with session_factory() as s:
        source = s.get(Source, sid)
        assert source.credential_ref == "conf-cred" and source.scope == {"space_key": "DOCS"}
        assert source_to_dict(source)["settings"] == {"space_key": "DOCS", "page_ids": [], "include_children": False}


@pytest.mark.parametrize("scope", [
    {"page_ids": ["1"]},
    {"page_ids": ["12345678901234567890", "7"], "include_children": True},
    {"page_ids": [str(n) for n in range(50)], "include_children": False},
    {"page_ids": ["7"], "space_key": ""},
    {"space_key": "DOCS", "page_ids": [], "include_children": False},
])
def test_confluence_pages_source_with_and_without_children_is_valid(scope):
    settings = _valid("confluence", credential="conf-cred", **scope)["settings"]
    assert settings == {**scope, "credential": "conf-cred"}


@pytest.mark.parametrize("scope", [
    {"space_key": "DOCS", "page_ids": ["1"]},
    {},
    {"space_key": "", "page_ids": []},
    {"space_key": "DOCS", "include_children": True},
    {"page_ids": ["12 OR 1=1"]},
    {"page_ids": ["123456789012345678901"]},
    {"page_ids": ["١٢"]},
    {"page_ids": [""]},
    {"page_ids": ["1\n"]},
    {"page_ids": [12]},
    {"page_ids": "12"},
    {"page_ids": None},
    {"page_ids": [str(n) for n in range(51)]},
    {"page_ids": ["5", "5"]},
    {"page_ids": ["5"], "include_children": "yes"},
    {"page_ids": ["5"], "include_children": None},
    {"space_key": 'DO"CS'},
    {"space_key": 7},
    {"page_ids": ["5"], "cql": "type = page"},
    {"space_key": "DOCS", "credential": ""},
])
def test_invalid_confluence_settings_are_refused(scope):
    with pytest.raises(SourceError):
        _valid("confluence", **{"credential": "conf-cred", **scope})
    with pytest.raises(SourceError, match="credential"):
        _valid("confluence", space_key="DOCS")


@pytest.mark.parametrize("space_key, accepted", [
    ("DOCS", True), ("a-b_9", True), ("~john.doe", True), ("~user@example.com", True), ("K" * 128, True),
    ("~" + "k" * 127, True), ("K" * 129, False), ('DO"CS', False), ("DO CS", False), ("a\\b", False), ("~", False),
    ("john.doe", False), ("DOCS\n", False), (" DOCS", False), ("DÖCS", False), ("DO\x00CS", False), ("a'b", False),
])
def test_confluence_space_key_shapes(space_key, accepted):
    if accepted:
        assert _valid("confluence", credential="c", space_key=space_key)["settings"]["space_key"] == space_key
    else:
        with pytest.raises(SourceError, match="space_key"):
            _valid("confluence", credential="c", space_key=space_key)


@pytest.mark.parametrize("jql", [
    None, "", "status = Done", "(a = 1 OR b = 2) AND c in (3, 4)", "summary ~ 'a\\' ) OR (b'", 'summary ~ "a ) b ("',
    'summary ~ "it\'s )"', "summary ~ 'Zażółć )'", "x" * 1000,
])
def test_jira_source_is_valid_with_and_without_a_filter(jql):
    sent = {} if jql is None else {"jql": jql}
    assert _valid("jira", credential="jira-cred", project_key="OPS_2", **sent)["settings"] == {
        "credential": "jira-cred", "project_key": "OPS_2", **sent}


@pytest.mark.parametrize("settings", [
    {"project_key": "ops"}, {"project_key": 'OP"S'}, {"project_key": "O"}, {"project_key": "O" * 51},
    {"project_key": "9OPS"}, {"project_key": "OPS\n"}, {"project_key": ""}, {"project_key": ["OPS"]}, {},
    {"project_key": "OPS", "jql": "status = Done ORDER BY created"}, {"project_key": "OPS", "jql": "a = 1 order  by b"},
    {"project_key": "OPS", "jql": ") OR (project = OTHER"}, {"project_key": "OPS", "jql": 'summary ~ ")" OR (x'},
    {"project_key": "OPS", "jql": "a = 1)"}, {"project_key": "OPS", "jql": "(a = 1"},
    {"project_key": "OPS", "jql": "summary ~ 'open"}, {"project_key": "OPS", "jql": 'summary ~ "open\\"'},
    {"project_key": "OPS", "jql": "a = 1\\"}, {"project_key": "OPS", "jql": "x" * 1001},
    {"project_key": "OPS", "jql": "a = 1\x00"}, {"project_key": "OPS", "jql": "a = 1\nOR b = 2"},
    {"project_key": "OPS", "jql": "a = 1\x85"}, {"project_key": "OPS", "jql": 5},
])
def test_invalid_jira_settings_are_refused(settings):
    with pytest.raises(SourceError, match="^(project_key|jql) "):
        _valid("jira", credential="jira-cred", **settings)


def test_confluence_scope_patch_checks_the_merged_scope(session_factory):
    fake = _atlassian_fake()
    sid = _add(session_factory, fake, "confluence")
    for refused in ({"page_ids": ["1"]}, {"include_children": True}, {"space_key": ""}):
        with pytest.raises(SourceError):
            _change(session_factory, fake, sid, refused)
    _change(session_factory, fake, sid, {"space_key": "", "page_ids": ["1"], "include_children": True})
    with pytest.raises(SourceError, match="include_children"):
        _change(session_factory, fake, sid, {"space_key": "DOCS", "page_ids": []})
    _change(session_factory, fake, sid, {"space_key": "NEW", "page_ids": [], "include_children": False})
    with session_factory() as s:
        assert source_to_dict(s.get(Source, sid))["settings"] == {
            "space_key": "NEW", "page_ids": [], "include_children": False}


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_confluence_and_jira_toolkits_get_a_credential_reference_and_no_url(session_factory, source_type):
    fake = _atlassian_fake()
    sid = _add(session_factory, fake, source_type)
    toolkit = fake.toolkits[1]
    key, reference = f"{source_type}_configuration", {"elitea_title": f"{SCOPES[source_type]['credential']}", "private": False}
    assert toolkit["type"] == source_type and toolkit["name"] == f"questionnaire-src-{sid}"
    extra = {"additional_fields": "parent,components"} if source_type == "jira" else {}
    assert set(toolkit["settings"]) == {"pgvector_configuration", "embedding_model", "selected_tools", key, *extra}
    assert toolkit["settings"][key] == reference and toolkit["settings"]["selected_tools"] == []
    assert not [c for c in fake.calls if c[0] == "ensure_bucket"]
    with session_factory() as s:
        source = s.get(Source, sid)
        assert source.index_name == f"qsrc{sid}"
        sent = toolkit_config_for(source, {"name": "t", "settings": {key: {"elitea_title": "old", "private": False}}})
        assert sent["type"] == source_type and sent["settings"] == {key: reference, **extra}


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_credential_change_puts_only_the_toolkit_key_of_its_type(session_factory, source_type):
    fake = _atlassian_fake()
    fake.configurations.append({"type": source_type, "elitea_title": "second", "project_id": 1, "shared": False})
    sid = _add(session_factory, fake, source_type)
    before = dict(fake.toolkits[1]["settings"])
    _change(session_factory, fake, sid, {"space_key": "NEW"} if source_type == "confluence" else {"project_key": "NEW"})
    assert not [c for c in fake.calls if c[0] == "update_toolkit"]
    _change(session_factory, fake, sid, {"credential": "second"})
    assert len([c for c in fake.calls if c[0] == "update_toolkit"]) == 1
    assert fake.toolkits[1]["settings"] == {
        **before, f"{source_type}_configuration": {"elitea_title": "second", "private": False}}


@pytest.mark.parametrize("source_type, other, named", [
    ("confluence", "jira-cred", "Confluence"), ("confluence", "sp-cred", "Confluence"),
    ("jira", "conf-cred", "Jira"), ("jira", "sp-cred", "Jira"),
])
def test_a_credential_of_another_type_is_refused(session_factory, source_type, other, named):
    fake = _atlassian_fake()
    with pytest.raises(SourceError, match=f"shared {named} credential"):
        _add(session_factory, fake, source_type, **{**SCOPES[source_type], "credential": other})
    sid = _add(session_factory, fake, source_type)
    with pytest.raises(SourceError, match=f"shared {named} credential"):
        _change(session_factory, fake, sid, {"credential": other})


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_personal_credentials_are_never_offered_for_confluence_or_jira(session_factory, source_type):
    fake = _atlassian_fake()
    fake.configurations += [
        {"type": source_type, "elitea_title": "shared-one", "project_id": 7, "shared": True},
        {"type": source_type, "elitea_title": "personal", "project_id": 999, "shared": False}]
    offered = SourceService(fake).offered_credentials(P, source_type)
    assert [c["elitea_title"] for c in offered] == [SCOPES[source_type]["credential"], "shared-one"]
    assert "hidden" not in json.dumps(offered)
    with pytest.raises(SourceError, match="not available"):
        _add(session_factory, fake, source_type, **{**SCOPES[source_type], "credential": "personal"})


def test_confluence_space_sync_lists_pages_into_the_catalog_then_indexes(session_factory):
    rows = [_page(1), _page(2), _page(2), "junk", {"id": "3"}, {"title": "no id"},
            {"id": "4", "title": "Zażółć" * 300, "_links": {"webui": "javascript:alert(1)"}, "version": "x",
             "restrictions": _read_rules(), "ancestors": []}]
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": _search_reply(rows)})
    sid = _add(session_factory, fake, "confluence")
    with session_factory() as s:
        outcome = SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual", mcp_tokens=TOKENS)
        s.commit()
    assert outcome.message == "indexing 4 pages" and outcome.decision == "clean_reindex"
    listing, index = _toolkit_calls(fake)
    assert listing["tool_name"] == "execute_generic_confluence" and listing["await_response"] is True
    assert listing["tool_params"]["method"] == "GET"
    assert listing["tool_params"]["relative_url"] == "rest/api/content/search"
    assert json.loads(listing["tool_params"]["params"]) == {
        "cql": 'space = "DOCS" AND type = page', "limit": 100, "expand": EXPAND}
    assert index["tool_name"] == "index_data" and index["tool_params"] == {
        "index_name": f"qsrc{sid}", "clean_index": True, "progress_step": 10, "page_ids": ["1", "2", "4"],
        "max_pages": 1000}
    assert listing["mcp_tokens"] is None and index["mcp_tokens"] is None
    with session_factory() as s:
        items = {i.item_key: i for i in s.query(CatalogItem).filter_by(source_id=sid)}
        assert set(items) == {"1", "2", "4"} and {i.kind for i in items.values()} == {"page"}
        assert (items["1"].name, items["1"].version) == ("Page 1", "3")
        assert items["1"].url == "https://wiki.example/wiki/spaces/DOCS/pages/1"
        assert len(items["4"].name) == 1024 and items["4"].url is None and items["4"].version == ""


@pytest.mark.parametrize("include_children, cql, listed", [
    # page 22 of the stored list is deleted or unreadable: the listing does not return it
    (False, "type = page AND id in (11,22)", [11]),
    (True, "type = page AND (id in (11,22) OR ancestor in (11,22))", [11, 33]),
])
def test_confluence_page_list_indexes_exactly_the_listed_pages(session_factory, include_children, cql, listed):
    reply = _search_reply([_page(number) for number in listed])
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": reply})
    sid = _add(session_factory, fake, "confluence", credential="conf-cred", page_ids=["11", "22"],
               include_children=include_children)
    _sync(session_factory, fake, sid)
    listing, index = _toolkit_calls(fake)
    assert json.loads(listing["tool_params"]["params"])["cql"] == cql
    assert index["tool_params"] == {"index_name": f"qsrc{sid}", "clean_index": True, "progress_step": 10,
                                    "max_pages": 1000, "page_ids": [str(number) for number in listed]}


@pytest.mark.parametrize("paging, link", [
    ({"start": "100"}, "/rest/api/content/search?cql=other&limit=5&start=100"),
    ({"cursor": "_f_MTAw+a=="}, "/rest/api/content/search?cursor=_f_MTAw%2Ba%3D%3D&cql=other"),
])
def test_confluence_listing_follows_the_next_link_until_it_is_absent(session_factory, paging, link):
    replies = [_search_reply([_page(1)], link), _search_reply([_page(2)])]
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": lambda config, params: replies.pop(0)})
    sid = _add(session_factory, fake, "confluence")
    outcome = _sync(session_factory, fake, sid)
    sent = [json.loads(c["tool_params"]["params"]) for c in _toolkit_calls(fake)[:-1]]
    first = {"cql": 'space = "DOCS" AND type = page', "limit": 100, "expand": EXPAND}
    assert sent == [first, {**first, **paging}] and outcome.item_count == 2
    with session_factory() as s:
        assert s.query(SourceSync).one().report.get("capped") is None


@pytest.mark.parametrize("link", [
    "/rest/api/content/search?start=100", "/rest/api/content/search?limit=100", {"href": "x"},
    "//[wiki.example/search?start=100",     # urlparse raises ValueError on the unclosed bracket
])
def test_confluence_listing_that_does_not_advance_fails_instead_of_looping(session_factory, link):
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": _search_reply([], link)})
    sid = _add(session_factory, fake, "confluence")
    with pytest.raises(PlatformError, match="did not advance"):
        _sync(session_factory, fake, sid)
    assert len(_toolkit_calls(fake)) <= 2 and not fake.started_tasks


@pytest.mark.parametrize("reply, stored", [
    ("HTTP: GETrest/api/content/search -> 401Unauthorized{\"message\": \"private-body\"}", "tool_failed"),
    ("HTTP: GETrest/api/content/search -> 200OK<html>private-body</html>", "tool_failed"),
    ("HTTP: GETrest/api/content/search -> 200OK{private-body", "tool_failed"),
    ("HTTP: GETrest/api/content/search -> 200OK{\"private-body\": 1}", "tool_failed"),
    ("Tool error: private-body", "bad_payload"),
    (None, "bad_payload"),
    (ToolInvocation(success=False, error="private-body"), "tool_failed"),
    (ToolInvocation(requires_authorization=True), "sign in to this credential"),
    (_search_reply([]), "no pages to index"),
    (_search_reply([_page(1, user=["private-body"])]), "no pages to index"),
])
def test_confluence_listing_error_fails_the_sync_and_frees_the_source(session_factory, reply, stored):
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": reply})
    sid = _add(session_factory, fake, "confluence")
    with pytest.raises((PlatformError, SourceError)) as raised:
        _sync(session_factory, fake, sid)
    if isinstance(reply, str):
        assert "private-body" not in str(raised.value)
    assert not fake.started_tasks
    with session_factory() as s:
        source = s.get(Source, sid)
        assert stored in source.error and "private-body" not in source.error
        assert source.sync_state == "error" and source.sync_lock_until is None
        assert s.query(CatalogItem).count() == 0


@pytest.mark.parametrize("restrictions", [
    _read_rules(user=[{"accountId": "u1"}]),
    _read_rules(group=[{"name": "staff"}]),
    # a reply that does not show both lists as empty does not show an open page
    None, "none", {}, {"read": {"restrictions": {"user": {"results": []}}}},
    {"read": {"restrictions": {"user": {"results": None}, "group": {"results": []}}}},
])
def test_confluence_page_not_shown_as_open_to_read_stays_out_of_the_items(session_factory, restrictions):
    reply = _search_reply([_page(1), {**_page(2), "restrictions": restrictions}])
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": reply})
    sid = _add(session_factory, fake, "confluence")
    outcome = _sync(session_factory, fake, sid)
    assert outcome.item_count == 1 and outcome.message == "indexing 1 pages"
    with session_factory() as s:
        assert [i.item_key for i in s.query(CatalogItem).filter_by(source_id=sid)] == ["1"]
    index = _toolkit_calls(fake)[-1]["tool_params"]
    assert index["page_ids"] == ["1"] and "include_restricted_content" not in index


@pytest.mark.parametrize("ancestors", [
    [_parent(user=["u1"])],
    [_parent(), _parent(group=["staff"])],
    # a parent without both empty lists does not show that it is open
    [{"id": "9"}], [_parent(), "junk"], [{"id": "9", "restrictions": {"read": {"restrictions": {}}}}],
    # a row that does not show its parents
    None, "none", {}, "absent",
])
def test_confluence_page_below_a_restricted_or_unshown_parent_stays_out(session_factory, ancestors):
    child = _page(2)
    if ancestors == "absent":
        del child["ancestors"]
    else:
        child["ancestors"] = ancestors
    reply = _search_reply([_page(1, ancestors=[_parent(), _parent()]), child])
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": reply})
    sid = _add(session_factory, fake, "confluence")
    outcome = _sync(session_factory, fake, sid)
    assert outcome.item_count == 1 and outcome.message == "indexing 1 pages"
    with session_factory() as s:
        assert [i.item_key for i in s.query(CatalogItem).filter_by(source_id=sid)] == ["1"]
    assert _toolkit_calls(fake)[-1]["tool_params"]["page_ids"] == ["1"]


@pytest.mark.parametrize("rows", [
    [_page(1), _page(2), _page(2, user=["u1"])],
    [_page(2, user=["u1"]), _page(1), _page(2)],
], ids=["restricted-last", "restricted-first"])
def test_a_confluence_page_shown_both_ways_counts_as_restricted(session_factory, rows):
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": _search_reply(rows)})
    sid = _add(session_factory, fake, "confluence")
    assert _sync(session_factory, fake, sid).item_count == 1
    assert _toolkit_calls(fake)[-1]["tool_params"]["page_ids"] == ["1"]


def _refuse_index_start(fake):
    run_tool = fake.test_toolkit_tool

    def refusing(project_id, **kwargs):
        if kwargs["tool_name"] == "index_data":
            raise PlatformError("refused", kind="tool_failed")
        return run_tool(project_id, **kwargs)

    fake.test_toolkit_tool = refusing


@pytest.mark.parametrize("second, failing, raises, live", [
    # the whole listing is restricted
    ([_page(1, user=["u1"]), _page(2, ancestors=[_parent(user=["u1"])])], None, SourceError, set()),
    # the listing stops at its limit, no longer reaches page 1 and finds no index: both pages go
    ([_page(2, group=["staff"])] + [_page(n) for n in range(100, 1099)], None, None, set()),
    # a later step fails: the restriction still holds
    ([_page(1), _page(2, user=["u1"])], "index_data", PlatformError, {"1"}),
    # the index state cannot be read, so the old index may still hold the page
    ([_page(1), _page(2, user=["u1"])], "index_meta", PlatformError, {"1"}),
], ids=["all-restricted", "capped", "index-refused", "index-state-unread"])
def test_a_newly_restricted_confluence_page_leaves_the_items_whatever_happens_next(
        session_factory, second, failing, raises, live):
    replies = [_search_reply([_page(1), _page(2)]), _search_reply(second)]
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": lambda config, params: replies.pop(0)})
    sid = _add(session_factory, fake, "confluence")
    _sync(session_factory, fake, sid)
    _settle(session_factory, sid)
    if failing == "index_data":
        _refuse_index_start(fake)
    elif failing == "index_meta":
        fake.fail_with, fake.fail_on = PlatformError("down", kind="tool_failed"), {"index_meta"}
    if raises:
        with pytest.raises(raises):
            _sync(session_factory, fake, sid)
    else:
        _sync(session_factory, fake, sid)
    assert not _live(session_factory, sid, "2")
    assert {key for key in ("1", "2") if _live(session_factory, sid, key)} == live
    with session_factory() as s:
        if raises:
            source = s.get(Source, sid)
            assert source.item_count == len(live)
            # a run must sync this source again instead of reusing its index
            assert source.status not in INDEX_OK_STATUSES and source.sync_lock_until is None
        else:
            assert s.query(SourceSync).order_by(SourceSync.id.desc()).first().removed == 2


def test_a_removal_committed_before_a_refused_index_start_marks_the_map_at_the_next_sync(session_factory):
    fake = _atlassian_fake(tool_results={"search_using_jql": [_issue(1), _issue(2)]})
    fake.index_states[1] = [IndexMeta(state="completed", indexed=2, total=2, indexed_chunks=2)]
    sid = _add(session_factory, fake, "jira")
    service = SourceService(fake)

    def poll():
        with session_factory() as s:
            assert service.refresh_sync(s, P, s.get(Source, sid)).status == "finished"
            s.commit()

    _sync(session_factory, fake, sid)
    poll()
    with session_factory() as s:
        source = s.get(Source, sid)
        source.last_sync_report = {**source.last_sync_report, "map": map_report()}
        s.query(SourceSync).update({"map_state": None})
        gone = s.query(CatalogItem).filter_by(item_key="OPS-2").one()
        s.add(Topic(project_id=P, item_id=gone.id, label="old"))
        s.commit()
    fake.tool_results["search_using_jql"] = [_issue(1)]
    run_tool = fake.test_toolkit_tool
    _refuse_index_start(fake)
    with pytest.raises(PlatformError):
        _sync(session_factory, fake, sid)
    fake.test_toolkit_tool = run_tool
    third = _sync(session_factory, fake, sid)
    poll()
    with session_factory() as s:
        sync = s.get(SourceSync, third.sync_id)
        # The refused start left no sync row, so neither the counts nor an earlier status show the removal.
        assert [row.status for row in s.query(SourceSync).order_by(SourceSync.id)] == ["finished", "finished"]
        assert (sync.added, sync.changed, sync.removed, sync.map_state) == (0, 0, 0, "due")


def test_confluence_page_restricted_after_a_sync_leaves_the_items(session_factory):
    replies = [_search_reply([_page(1), _page(2)]), _search_reply([_page(1), _page(2, group=["staff"])])]
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": lambda config, params: replies.pop(0)})
    sid = _add(session_factory, fake, "confluence")
    _sync(session_factory, fake, sid)
    assert _live(session_factory, sid, "2")
    _settle(session_factory, sid)
    assert _sync(session_factory, fake, sid).item_count == 1
    assert _live(session_factory, sid, "1") and not _live(session_factory, sid, "2")


def test_restricted_confluence_pages_still_count_toward_the_listing_limit(session_factory):
    def confluence(config, params):
        start = int(json.loads(params["params"]).get("start", 0))
        rows = [_page(n, user=["u1"] if n == 0 else []) for n in range(start, start + 100)]
        return _search_reply(rows, f"/search?start={start + 100}")

    fake = _atlassian_fake(tool_results={"execute_generic_confluence": confluence})
    sid = _add(session_factory, fake, "confluence")
    assert _sync(session_factory, fake, sid).item_count == 999
    assert len(_toolkit_calls(fake)) == 11
    with session_factory() as s:
        assert s.query(SourceSync).one().report["capped"] is True


@pytest.mark.parametrize("sent, cleans", [
    (["22", "11"], False), (["11", "22"], False), (["11", "33"], True), (["11"], True),
])
def test_only_another_set_of_page_ids_cleans_the_next_index(session_factory, sent, cleans):
    fake = _atlassian_fake()
    sid = _add(session_factory, fake, "confluence", credential="conf-cred", page_ids=["11", "22"])
    _settle(session_factory, sid)
    _change(session_factory, fake, sid, {"page_ids": sent})
    with session_factory() as s:
        source = s.get(Source, sid)
        assert ("clean_next_sync" in source.scope) is cleans
        assert (source.status == "ok") is not cleans
        assert source.scope["page_ids"] == sent


def test_jira_sync_lists_issues_into_the_catalog_then_indexes(session_factory):
    rows = [_issue(1), _issue(2, summary="", url="javascript:alert(1)", updated=None), _issue(3, summary="s" * 2000),
            {"summary": "no key"}, "junk"]
    fake = _atlassian_fake(tool_results={"search_using_jql": rows})
    sid = _add(session_factory, fake, "jira", credential="jira-cred", project_key="OPS", jql="status = Done")
    with session_factory() as s:
        outcome = SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual", mcp_tokens=TOKENS)
        s.commit()
    assert outcome.message == "indexing 3 issues"
    listing, index = _toolkit_calls(fake)
    jql = 'project = "OPS" AND (status = Done)'
    assert listing["tool_name"] == "search_using_jql" and listing["tool_params"] == {"jql": jql, "limit": 1000}
    assert index["tool_params"] == {"index_name": f"qsrc{sid}", "clean_index": True, "progress_step": 10,
                                    "jql": jql, "max_total_issues": 1000}
    assert listing["mcp_tokens"] is None and index["mcp_tokens"] is None
    with session_factory() as s:
        items = {i.item_key: i for i in s.query(CatalogItem).filter_by(source_id=sid)}
        assert set(items) == {"OPS-1", "OPS-2", "OPS-3"} and {i.kind for i in items.values()} == {"issue"}
        assert (items["OPS-1"].name, items["OPS-1"].version) == ("OPS-1: Fix 1", "2026-02-03T10:00:00.000+0000")
        assert items["OPS-1"].url == "https://jira.example/browse/OPS-1"
        assert (items["OPS-2"].name, items["OPS-2"].url, items["OPS-2"].version) == ("OPS-2", None, "")
        assert len(items["OPS-3"].name) == 1024


@pytest.mark.parametrize("jql, effective", [
    ("", 'project = "OPS"'),
    ("project = OTHER OR assignee is EMPTY", 'project = "OPS" AND (project = OTHER OR assignee is EMPTY)'),
])
def test_jira_filter_only_narrows_the_project(session_factory, jql, effective):
    fake = _atlassian_fake(tool_results={"search_using_jql": [_issue(1)]})
    sid = _add(session_factory, fake, "jira", credential="jira-cred", project_key="OPS", jql=jql)
    _sync(session_factory, fake, sid)
    assert [c["tool_params"]["jql"] for c in _toolkit_calls(fake)] == [effective, effective]


def _synced_listed_source(session_factory, source_type):
    """A Confluence or Jira source whose last sync finished and left an index."""
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": _search_reply([_page(1)]),
                                         "search_using_jql": [_issue(1)]})
    sid = _add(session_factory, fake, source_type)
    _sync(session_factory, fake, sid)
    _settle(session_factory, sid)
    fake.index_states[1] = [IndexMeta(state="completed", indexed=1, total=1)]
    fake.calls.clear()
    return fake, sid


def _listing_tool(source_type):
    return {"sharepoint": "get_files_list", "confluence": "execute_generic_confluence"}.get(source_type, "search_using_jql")


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_confluence_or_jira_resync_removes_the_index_between_the_listing_and_index_data(session_factory, source_type):
    fake, sid = _synced_listed_source(session_factory, source_type)
    seen = []

    def remove(config, params):
        with session_factory() as other:
            seen.append(other.get(Source, sid).status)

    fake.tool_results["remove_index"] = remove
    assert _sync(session_factory, fake, sid).decision == "clean_reindex"   # the check gave no report: rebuild
    listing, removal, index = _toolkit_calls(fake)
    assert [c["tool_name"] for c in (listing, removal, index)] == [_listing_tool(source_type), "remove_index", "index_data"]
    assert removal["tool_params"] == {"index_name": f"qsrc{sid}"} and removal["await_response"] is True
    assert removal["toolkit_config"] == index["toolkit_config"] and removal["mcp_tokens"] is None
    # already committed during the removal: a run that starts then, or after a stop, does not reuse the index
    assert seen == ["new"]


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_confluence_or_jira_source_without_an_index_removes_nothing(session_factory, source_type):
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": _search_reply([_page(1)]),
                                         "search_using_jql": [_issue(1)]})
    sid = _add(session_factory, fake, source_type)
    _sync(session_factory, fake, sid)
    assert [c["tool_name"] for c in _toolkit_calls(fake)] == [_listing_tool(source_type), "index_data"]


def test_a_sharepoint_resync_keeps_its_index(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES}, index_states={1: [IndexMeta(state="completed")]})
    sid = _sharepoint(session_factory, fake)
    _settle(session_factory, sid)
    _sync(session_factory, fake, sid)
    assert [c["tool_name"] for c in _toolkit_calls(fake)] == ["get_files_list", "index_data"]


@pytest.mark.parametrize("failing, raises, calls, status", [
    ("listing", PlatformError, ["search_using_jql"], "ok"),
    ("index_meta", PlatformError, ["search_using_jql"], "ok"),
    ("remove_index", PlatformError, ["search_using_jql", "remove_index"], "error"),
    ("empty", SourceError, ["search_using_jql", "remove_index"], "error"),
    ("index_data", PlatformError, ["search_using_jql", "remove_index"], "error"),
])
def test_a_failed_jira_resync_keeps_the_good_status_only_while_the_index_is_untouched(
        session_factory, failing, raises, calls, status):
    fake, sid = _synced_listed_source(session_factory, "jira")
    refused = ToolInvocation(success=False, error="private-body")
    if failing == "listing":
        fake.tool_results["search_using_jql"] = refused
    elif failing == "index_meta":
        fake.fail_with, fake.fail_on = PlatformError("down", kind="tool_failed"), {"index_meta"}
    elif failing == "remove_index":
        fake.tool_results["remove_index"] = refused
    elif failing == "empty":
        fake.tool_results["search_using_jql"] = []
    else:
        _refuse_index_start(fake)   # raises before the fake records the call
    with pytest.raises(raises):
        _sync(session_factory, fake, sid)
    assert [c["tool_name"] for c in _toolkit_calls(fake)] == calls
    with session_factory() as s:
        source = s.get(Source, sid)
        assert (source.status, source.sync_lock_until) == (status, None)
        assert "private-body" not in (source.error or "")


_NOT_ROW_LISTS = ["Tool error: private-body", "", "{private-body", "null", '{"errorMessages": ["private-body"]}',
                  {"items": []}, {"errorMessages": ["private-body"]}, None, 7]
_NOT_ROW_LIST_IDS = ["error-text", "empty-text", "broken-json", "json-null", "json-object", "wrapped-list",
                     "error-object", "no-result", "number"]


@pytest.mark.parametrize("reply", _NOT_ROW_LISTS, ids=_NOT_ROW_LIST_IDS)
def test_a_jira_reply_that_is_not_a_row_list_fails_before_the_index_is_removed(session_factory, reply):
    fake, sid = _synced_listed_source(session_factory, "jira")
    _settle(session_factory, sid, item_count=1)
    fake.tool_results["search_using_jql"] = reply
    with pytest.raises(PlatformError) as raised:
        _sync(session_factory, fake, sid)
    assert raised.value.kind == "bad_payload" and "private-body" not in str(raised.value)
    assert [c["tool_name"] for c in _toolkit_calls(fake)] == ["search_using_jql"] and not fake.started_tasks[1:]
    assert _live(session_factory, sid, "OPS-1")
    with session_factory() as s:
        source = s.get(Source, sid)
        assert (source.status, source.item_count, source.sync_state, source.sync_lock_until) == ("ok", 1, "idle", None)


def test_a_first_jira_sync_stores_why_an_unreadable_reply_failed(session_factory):
    fake = _atlassian_fake(tool_results={"search_using_jql": "Tool error: private-body"})
    sid = _add(session_factory, fake, "jira")
    with pytest.raises(PlatformError):
        _sync(session_factory, fake, sid)
    with session_factory() as s:
        source = s.get(Source, sid)
        assert (source.status, source.error) == ("error", "the platform refused the sync (bad_payload)")


def test_a_jira_listing_sent_as_json_text_is_read(session_factory):
    fake = _atlassian_fake(tool_results={"search_using_jql": json.dumps([_issue(1), _issue(2)])})
    sid = _add(session_factory, fake, "jira")
    assert _sync(session_factory, fake, sid).item_count == 2


@pytest.mark.parametrize("reply, count", [
    ({"files": FILES}, 2), ({"items": FILES}, 2), ("Tool error", None), (None, None),
])
def test_a_sharepoint_listing_reads_a_wrapped_list_and_takes_other_replies_as_empty(session_factory, reply, count):
    fake = _fake(tool_results={"get_files_list": reply})
    sid = _sharepoint(session_factory, fake)
    if count is None:
        with pytest.raises(SourceError, match="no files to index"):
            _sync(session_factory, fake, sid)
    else:
        assert _sync(session_factory, fake, sid).item_count == count


def _live_keys(session_factory, sid):
    with session_factory() as s:
        return {i.item_key for i in s.query(CatalogItem).filter_by(source_id=sid) if i.removed_at is None}


@pytest.mark.parametrize("refused", [False, True], ids=["index-started", "index-refused"])
@pytest.mark.parametrize("source_type, kept", [("confluence", "1"), ("jira", "OPS-1")])
def test_a_capped_resync_removes_the_unlisted_rows_with_the_index(session_factory, source_type, kept, refused):
    fake, sid = _synced_listed_source(session_factory, source_type)
    _row(session_factory, sid, "older")
    fake.tool_results.update(execute_generic_confluence=_search_reply([_page(n) for n in range(1, 1001)]),
                             search_using_jql=[_issue(n) for n in range(1, 1001)])
    if refused:
        _refuse_index_start(fake)
        with pytest.raises(PlatformError):
            _sync(session_factory, fake, sid)
        # the rows that are new in this listing are rolled back; the removal of the unlisted row is not
        assert _live_keys(session_factory, sid) == {kept}
    else:
        assert _sync(session_factory, fake, sid).item_count == 1000
        assert not _live(session_factory, sid, "older") and _live(session_factory, sid, kept)
    with session_factory() as s:
        if refused:
            assert s.get(Source, sid).item_count == 1
        else:
            sync = s.query(SourceSync).order_by(SourceSync.id.desc()).first()
            assert (sync.removed, sync.report["capped"]) == (1, True)


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_an_empty_resync_removes_every_row_with_the_index(session_factory, source_type):
    fake, sid = _synced_listed_source(session_factory, source_type)
    _row(session_factory, sid, "older")
    _settle(session_factory, sid, item_count=2)
    fake.tool_results.update(execute_generic_confluence=_search_reply([]), search_using_jql=[])
    with pytest.raises(SourceError, match="to index"):
        _sync(session_factory, fake, sid)
    assert _live_keys(session_factory, sid) == set()
    with session_factory() as s:
        source = s.get(Source, sid)
        assert (source.item_count, source.status, source.sync_lock_until) == (0, "error", None)


@pytest.mark.parametrize("listed", [0, 1000], ids=["empty", "capped"])
def test_a_refused_index_removal_keeps_the_unlisted_rows(session_factory, listed):
    fake, sid = _synced_listed_source(session_factory, "jira")
    _row(session_factory, sid, "older")
    fake.tool_results.update(search_using_jql=[_issue(n) for n in range(2, 2 + listed)],
                             remove_index=ToolInvocation(success=False, error="private-body"))
    with pytest.raises(PlatformError):
        _sync(session_factory, fake, sid)
    assert _live_keys(session_factory, sid) == {"OPS-1", "older"}


@pytest.mark.parametrize("source_type, items, narrow", [
    ("confluence", "pages", "the space or pages"), ("jira", "issues", "the JQL filter"),
])
def test_listing_at_the_limit_ends_partial_for_pages_and_issues(session_factory, source_type, items, narrow):
    def confluence(config, params):
        start = int(json.loads(params["params"]).get("start", 0))
        return _search_reply([_page(n) for n in range(start, start + 100)], f"/search?start={start + 100}")

    fake = _atlassian_fake(tool_results={"execute_generic_confluence": confluence,
                                         "search_using_jql": [_issue(n) for n in range(1000)]},
                           index_states={1: ["not_found",   # the answer before the first sync
                                             IndexMeta(state="completed", indexed=1000, total=1000, indexed_chunks=4)]})
    sid = _add(session_factory, fake, source_type)
    _row(session_factory, sid, "older")
    outcome = _sync_and_poll(session_factory, fake, sid)
    assert len(_toolkit_calls(fake)) == (11 if source_type == "confluence" else 2)
    message = f"the listing stopped at 1000 {items}; narrow {narrow}"
    assert outcome.message == message and outcome.item_count == 1000
    assert not _live(session_factory, sid, "older")      # no index holds it, so it goes although the listing is capped
    with session_factory() as s:
        source = s.get(Source, sid)
        assert (source.status, source.error, source.item_count) == ("partial", message, 1000)
        assert s.query(SourceSync).one().report["capped"] is True


@pytest.mark.parametrize("failing", ["empty", "index_data"])
@pytest.mark.parametrize("index", ["present", "absent"])
@pytest.mark.parametrize("source_type, kept", [("confluence", "1"), ("jira", "OPS-1")])
def test_a_failed_confluence_or_jira_resync_lists_nothing_that_the_listing_did_not_return(
        session_factory, source_type, kept, index, failing):
    fake, sid = _synced_listed_source(session_factory, source_type)
    _row(session_factory, sid, "older")
    _settle(session_factory, sid, item_count=2)
    if index == "absent":
        fake.index_states[1] = ["not_found"]
    if failing == "empty":
        fake.tool_results.update(execute_generic_confluence=_search_reply([]), search_using_jql=[])
        raises, live = SourceError, set()
    else:
        _refuse_index_start(fake)
        raises, live = PlatformError, {kept}
    with pytest.raises(raises):
        _sync(session_factory, fake, sid)
    assert _live_keys(session_factory, sid) == live
    assert ("remove_index" in [c["tool_name"] for c in _toolkit_calls(fake)]) is (index == "present")
    with session_factory() as s:
        source = s.get(Source, sid)
        assert (source.item_count, source.status, source.sync_lock_until) == (len(live), "error", None)


@pytest.mark.parametrize("index", ["present", "absent"])
@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_confluence_or_jira_resync_counts_each_removed_item_once_and_shows_the_listed_count(
        session_factory, source_type, index):
    fake, sid = _synced_listed_source(session_factory, source_type)
    _row(session_factory, sid, "older")
    _row(session_factory, sid, "oldest")
    _settle(session_factory, sid, item_count=3)
    if index == "absent":
        fake.index_states[1] = ["not_found"]
    fake.tool_results.update(execute_generic_confluence=_search_reply([_page(1), _page(3)]),
                             search_using_jql=[_issue(1), _issue(3)])
    _sync(session_factory, fake, sid)
    assert len(_live_keys(session_factory, sid)) == 2
    with session_factory() as s:
        sync = s.query(SourceSync).order_by(SourceSync.id.desc()).first()
        assert (sync.added, sync.removed, s.get(Source, sid).item_count) == (1, 2, 2)


def _run_holding(session_factory, project_id, status, source_id):
    """A run that passed its sync stage for the source: the source is in its snapshot."""
    with session_factory() as s:
        run = Run(project_id=project_id, name="Run", status=status, source_ids=[source_id], files=[],
                  sources_snapshot={str(source_id): {"index_name": f"qsrc{source_id}"}})
        s.add(run)
        s.commit()
        return run.id


@pytest.mark.parametrize("status", sorted(lifecycle.ALL_STATUSES - lifecycle.TERMINAL - {lifecycle.DRAFT}))
@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_confluence_or_jira_resync_is_refused_while_a_run_uses_the_source(session_factory, source_type, status):
    fake, sid = _synced_listed_source(session_factory, source_type)
    first = _run_holding(session_factory, P, status, sid)
    _run_holding(session_factory, P, status, sid)
    with pytest.raises(SyncRunning, match=f"run #{first} is using this source"):
        _sync(session_factory, fake, sid)
    assert fake.calls == []
    with session_factory() as s:
        source = s.get(Source, sid)
        assert (source.status, source.error, source.sync_state, source.sync_lock_until) == ("ok", None, "idle", None)
        assert s.query(SourceSync).count() == 1


@pytest.mark.parametrize("project_id, status, offset", [
    (P, lifecycle.FINISHED, 0), (P, lifecycle.CANCELLED, 0), (P, lifecycle.ANSWERING, 100), (2, lifecycle.ANSWERING, 0),
], ids=["finished", "cancelled", "run-of-another-source", "run-of-another-project"])
@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_confluence_or_jira_resync_goes_on_when_no_open_run_uses_the_source(
        session_factory, source_type, project_id, status, offset):
    fake, sid = _synced_listed_source(session_factory, source_type)
    _run_holding(session_factory, project_id, status, sid + offset)
    assert _sync(session_factory, fake, sid).status == "running"
    assert "remove_index" in [c["tool_name"] for c in _toolkit_calls(fake)]


def test_a_sharepoint_resync_goes_on_while_a_run_uses_the_source(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES}, index_states={1: [IndexMeta(state="completed")]})
    sid = _sharepoint(session_factory, fake)
    _settle(session_factory, sid)
    _run_holding(session_factory, P, lifecycle.ANSWERING, sid)
    assert _sync(session_factory, fake, sid).status == "running"


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_run_syncs_a_new_confluence_or_jira_source_itself(session_factory, source_type):
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": _search_reply([_page(1)]),
                                         "search_using_jql": [_issue(1)]},
                           index_states={1: ["not_found", IndexMeta(state="completed", indexed=1, total=1, indexed_chunks=1)]})
    sid = _add(session_factory, fake, source_type)
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    execute()
    with session_factory() as s:
        assert s.get(Run, run_id).sources_snapshot[str(sid)]["item_count"] == 1


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_run_that_must_sync_a_source_in_use_with_no_index_asks_the_user(session_factory, source_type):
    fake = _atlassian_fake()
    sid = _add(session_factory, fake, source_type)
    fake.calls.clear()
    _run_holding(session_factory, P, lifecycle.PAUSED, sid)
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    entry = _stops_with(session_factory, run_id, execute, sid, "in_use")
    assert entry["reusable"] is False and fake.calls == []
    assert not [m for m in _run_events(session_factory, run_id) if "#" in m]   # the other run is not named


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_resync_is_refused_when_a_run_takes_the_source_during_the_listing(session_factory, source_type):
    fake, sid = _synced_listed_source(session_factory, source_type)
    listed = fake.tool_results[_listing_tool(source_type)]
    took = []

    def list_while_a_run_takes_the_source(config, params):
        took.append(_run_holding(session_factory, P, lifecycle.EXTRACTING, sid))
        return listed

    fake.tool_results[_listing_tool(source_type)] = list_while_a_run_takes_the_source
    with pytest.raises(SyncRunning) as refusal:
        _sync(session_factory, fake, sid)
    assert str(refusal.value) == (f"run #{took[0]} is using this source; sync it again when that run has finished "
                                  "or is cancelled")
    assert [c["tool_name"] for c in _toolkit_calls(fake)] == [_listing_tool(source_type)]
    with session_factory() as s:
        source = s.get(Source, sid)
        assert (source.status, source.error, source.sync_state, source.sync_lock_until) == ("ok", None, "idle", None)
        assert s.query(SourceSync).count() == 1


def test_a_late_refusal_after_a_new_restriction_leaves_the_source_in_error(session_factory):
    fake, sid = _synced_listed_source(session_factory, "confluence")

    def list_a_restricted_page_while_a_run_takes_the_source(config, params):
        _run_holding(session_factory, P, lifecycle.EXTRACTING, sid)
        return _search_reply([_page(1, user=["u1"]), _page(2)])

    fake.tool_results["execute_generic_confluence"] = list_a_restricted_page_while_a_run_takes_the_source
    with pytest.raises(SyncRunning) as refusal:
        _sync(session_factory, fake, sid)
    assert [c["tool_name"] for c in _toolkit_calls(fake)] == ["execute_generic_confluence"]
    with session_factory() as s:
        source = s.get(Source, sid)
        assert (source.status, source.error) == ("error", str(refusal.value))
        assert (source.sync_state, source.sync_lock_until, source.item_count) == ("error", None, 0)


def _newest_sync(session_factory):
    with session_factory() as s:
        return s.query(SourceSync).order_by(SourceSync.id.desc()).first().id


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_run_waits_for_a_sync_that_starts_before_it_saves_a_checked_source(session_factory, source_type, monkeypatch):
    fake, sid = _synced_listed_source(session_factory, source_type)
    with session_factory() as s:   # no sync row stays open, so the run's own check finds the source unchanged
        assert SourceService(fake).refresh_sync(s, P, s.get(Source, sid)).status == "finished"
        s.commit()
    # the run's check says unchanged; the manual sync that comes in before the save finds a change
    replies = [_report("up_to_date"), _report("needs_clean_reindex")]
    fake.tool_results["check_for_changes"] = lambda config, params: replies.pop(0) if len(replies) > 1 else replies[0]
    fake.calls.clear()
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    save = SyncStage._save
    manual = []

    def save_after_a_manual_sync(stage, *args):
        if not manual:
            manual.append(_sync(session_factory, fake, sid).sync_id)
        return save(stage, *args)

    monkeypatch.setattr(SyncStage, "_save", save_after_a_manual_sync)
    execute()
    with session_factory() as s:
        assert s.get(Run, run_id).sources_snapshot[str(sid)]["sync_id"] == manual[0]
        assert s.get(Source, sid).sync_state == "idle"
        messages = [e.message for e in s.query(RunEvent).filter_by(run_id=run_id).order_by(RunEvent.id)]
        assert any(message.endswith("waiting for the sync already running") for message in messages)
    # the run listed once for its own check, the manual sync did the rest: the run waited for it
    assert [c["tool_name"] for c in _toolkit_calls(fake)] == [
        _listing_tool(source_type), _listing_tool(source_type), "remove_index", "index_data"]


def _after_the_first_wait(monkeypatch, interfere):
    """Call ``interfere`` between the end of the sync a run waits for and the save of the run's snapshot."""
    poll = SourceService.poll_sync
    done = []

    def poll_then_interfere(service, *args, **kwargs):
        outcome = poll(service, *args, **kwargs)
        if outcome.status != "running" and not done:
            done.append(True)
            interfere()
        return outcome

    monkeypatch.setattr(SourceService, "poll_sync", poll_then_interfere)


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_run_waits_for_a_sync_that_starts_after_the_one_it_waited_for(session_factory, source_type, monkeypatch):
    fake, sid = _synced_listed_source(session_factory, source_type)
    _sync(session_factory, fake, sid)
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    manual = []
    _after_the_first_wait(monkeypatch, lambda: manual.append(_sync(session_factory, fake, sid).sync_id))
    execute()
    with session_factory() as s:
        assert s.get(Run, run_id).sources_snapshot[str(sid)]["sync_id"] == manual[0]
        assert s.get(Source, sid).sync_state == "idle"


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_run_does_not_save_a_source_that_is_listed_again_after_its_wait(session_factory, source_type, monkeypatch):
    fake, sid = _synced_listed_source(session_factory, source_type)
    _sync(session_factory, fake, sid)
    fake.tool_results["check_for_changes"] = _report("up_to_date")   # the run's own check, after the wait
    seen = []

    def end_the_listing(_seconds):
        with session_factory() as s:
            seen.append(s.query(Run).one().sources_snapshot)
        assert len(seen) == 1
        _settle(session_factory, sid)

    run_id, execute = _sync_stage_for(session_factory, fake, sid, sleep=end_the_listing)
    _after_the_first_wait(monkeypatch, lambda: _list_again(session_factory, sid))
    execute()
    assert seen == [{}]   # nothing was saved while the source was listed
    with session_factory() as s:
        assert s.get(Run, run_id).sources_snapshot[str(sid)]["decision"] == "up_to_date"


def _list_again(sf, sid, **fields):
    """The state that another sync leaves while it lists the source: a live claim and no sync row."""
    _settle(sf, sid, sync_state="indexing", sync_lock_until=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=10),
            **fields)


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_run_waits_when_a_listing_claims_the_source_after_the_run_read_it(
        session_factory, source_type, monkeypatch):
    fake, sid = _synced_listed_source(session_factory, source_type)
    with session_factory() as s:   # no sync row stays open
        assert SourceService(fake).refresh_sync(s, P, s.get(Source, sid)).status == "finished"
        s.commit()
    fake.tool_results["check_for_changes"] = _report("up_to_date")
    fake.calls.clear()
    claim = SourceService._claim_listing
    claimed = []

    def claim_after_another_sync(service, session, project_id, source):
        if not claimed:   # only the first claim meets the other listing
            claimed.append(True)
            _list_again(session_factory, sid)
        return claim(service, session, project_id, source)

    monkeypatch.setattr(SourceService, "_claim_listing", claim_after_another_sync)
    waited = []

    def end_the_listing(_seconds):
        waited.append(True)
        assert len(waited) == 1
        _settle(session_factory, sid)

    run_id, execute = _sync_stage_for(session_factory, fake, sid, sleep=end_the_listing)
    execute()
    # the run listed only after the other listing ended, found nothing changed and indexed nothing
    assert waited == [True] and [c["tool_name"] for c in _toolkit_calls(fake)] == [_listing_tool(source_type)]
    with session_factory() as s:
        assert s.get(Run, run_id).sources_snapshot[str(sid)]["decision"] == "up_to_date"


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_run_saves_the_failure_when_the_listing_it_waits_for_fails(session_factory, source_type):
    fake = _atlassian_fake()
    sid = _add(session_factory, fake, source_type)
    _list_again(session_factory, sid, status="new")
    fake.calls.clear()
    waited = []

    def fail_the_listing(_seconds):
        waited.append(True)
        assert len(waited) == 1
        _settle(session_factory, sid, sync_state="error", status="error", error="remove_index refused")

    run_id, execute = _sync_stage_for(session_factory, fake, sid, sleep=fail_the_listing)
    entry = _stops_with(session_factory, run_id, execute, sid, "sync_failed")
    assert fake.calls == [] and entry["reusable"] is False
    assert not [m for m in _run_events(session_factory, run_id) if "remove_index" in m]   # the raw text stays out


def test_a_cancel_request_ends_the_wait_for_a_listing(session_factory):
    fake = _atlassian_fake()
    sid = _add(session_factory, fake, "jira")
    _list_again(session_factory, sid)
    fake.calls.clear()
    waited = []

    def request_cancel(_seconds):
        waited.append(True)
        assert len(waited) == 1
        with session_factory() as s:
            s.query(Run).one().cancel_requested = True
            s.commit()

    _, execute = _sync_stage_for(session_factory, fake, sid, sleep=request_cancel)
    with pytest.raises(RunCancelled):
        execute()
    assert fake.calls == []


@pytest.mark.parametrize("own_sync", [False, True], ids=["sync-of-another-user", "sync-of-the-run"])
@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_run_does_not_repeat_a_failed_sync_that_the_sources_list_recorded_first(
        session_factory, source_type, own_sync):
    fake, sid = _synced_listed_source(session_factory, source_type)
    if own_sync:
        with session_factory() as s:   # no sync row stays open and no index is usable, so the run syncs itself
            assert SourceService(fake).refresh_sync(s, P, s.get(Source, sid)).status == "finished"
            s.commit()
        _settle(session_factory, sid, status="new")
    else:
        _sync(session_factory, fake, sid)
    fake.calls.clear()
    fake.index_states[1] = [IndexMeta(state="in_progress", indexed=0, total=1)]
    waited = []

    def record_the_failure_between_two_polls(_seconds):
        waited.append(True)
        assert len(waited) == 1, "the run waits for a second sync"
        fake.index_states[1] = [IndexMeta(state="failed", indexed=0, total=1)]
        with session_factory() as s:   # what the Sources list does for a source that is indexing
            assert SourceService(fake).refresh_sync(s, P, s.get(Source, sid)).status == "failed"
            s.commit()
        fake.index_states[1] = [IndexMeta(state="in_progress", indexed=0, total=1)]

    run_id, execute = _sync_stage_for(session_factory, fake, sid, sleep=record_the_failure_between_two_polls)
    _stops_with(session_factory, run_id, execute, sid, "sync_failed")
    started = [_listing_tool(source_type), "remove_index", "index_data"] if own_sync else []
    assert [c["tool_name"] for c in _toolkit_calls(fake)] == started


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_run_does_not_repeat_a_later_sync_that_failed_during_the_same_wait(session_factory, source_type):
    fake, sid = _synced_listed_source(session_factory, source_type)
    _sync(session_factory, fake, sid)
    fake.index_states[1] = [IndexMeta(state="in_progress", indexed=0, total=1)]
    waited = []

    def poll_from_the_sources_list(state):
        fake.index_states[1] = [IndexMeta(state=state, indexed=0, total=1)]
        with session_factory() as s:
            SourceService(fake).refresh_sync(s, P, s.get(Source, sid))
            s.commit()

    def end_one_sync_then_fail_the_next(_seconds):
        waited.append(True)
        assert len(waited) <= 2, "the run waits for a third sync"
        if len(waited) == 1:
            poll_from_the_sources_list("completed")
            _sync(session_factory, fake, sid)
            fake.calls.clear()
        else:
            poll_from_the_sources_list("failed")
        fake.index_states[1] = [IndexMeta(state="in_progress", indexed=0, total=1)]

    run_id, execute = _sync_stage_for(session_factory, fake, sid, sleep=end_one_sync_then_fail_the_next)
    _stops_with(session_factory, run_id, execute, sid, "sync_failed")
    assert _toolkit_calls(fake) == []


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_run_syncs_again_when_a_sync_removed_the_index_after_its_wait(session_factory, source_type, monkeypatch):
    fake, sid = _synced_listed_source(session_factory, source_type)
    _sync(session_factory, fake, sid)
    run_id, execute = _sync_stage_for(session_factory, fake, sid)

    def fail_a_manual_sync_after_the_removal():
        run_tool = fake.test_toolkit_tool
        _refuse_index_start(fake)
        with pytest.raises(PlatformError):
            _sync(session_factory, fake, sid)
        fake.test_toolkit_tool = run_tool

    _after_the_first_wait(monkeypatch, fail_a_manual_sync_after_the_removal)
    execute()
    newest = _newest_sync(session_factory)
    with session_factory() as s:
        assert s.get(SourceSync, newest).trigger == "run"
        assert s.get(Run, run_id).sources_snapshot[str(sid)]["sync_id"] == newest
        assert s.get(Source, sid).status == "ok"


@pytest.mark.parametrize("source_type, bad, good_key", [
    ("sharepoint", "/a/Bad.pdf", "/a/Good.pdf"), ("jira", "OPS-1", "OPS-2"), ("confluence", "1", None)])
def test_a_link_that_does_not_parse_leaves_the_item_without_a_link(session_factory, source_type, bad, good_key):
    broken = "https://[wiki.example/wiki"      # urlsplit raises ValueError on the unclosed bracket
    if source_type == "sharepoint":
        fake = _fake(tool_results={"get_files_list": [{"Name": "Bad.pdf", "Path": bad, "Link": broken},
                                                      {"Name": "Good.pdf", "Path": good_key, "Link": "https://x/g"}]})
        sid = _sharepoint(session_factory, fake)
    else:
        fake = _atlassian_fake(tool_results={
            "execute_generic_confluence": _search_reply([_page(1)]).replace("https://wiki.example/wiki", broken),
            "search_using_jql": [_issue(1, url=broken), _issue(2)]})
        sid = _add(session_factory, fake, source_type)
    _sync(session_factory, fake, sid)
    with session_factory() as s:
        links = {row.item_key: row.url for row in s.query(CatalogItem).filter_by(source_id=sid)}
    assert links[bad] is None and (good_key is None or links[good_key])


@pytest.mark.parametrize("source_type, items", [("confluence", "pages"), ("jira", "issues")])
def test_finish_sync_counts_listed_pages_and_issues(session_factory, source_type, items):
    fake = _atlassian_fake(
        tool_results={"execute_generic_confluence": _search_reply([_page(1), _page(2)]),
                      "search_using_jql": [_issue(1), _issue(2)]},
        index_states={1: ["not_found", "in_progress",
                          IndexMeta(state="completed", indexed=2, total=2, indexed_chunks=5)]})
    sid = _add(session_factory, fake, source_type)
    running = _sync_and_poll(session_factory, fake, sid)
    assert running.status == "running" and running.message.endswith(f"{items} indexed")
    with session_factory() as s:
        done = SourceService(fake).refresh_sync(s, P, s.get(Source, sid))
        s.commit()
        assert done.message == f"2 {items}, 5 chunks (completed)" and done.item_count == 2
        source = s.get(Source, sid)
        assert (source.status, source.item_count, source.error) == ("ok", 2, None)


@pytest.mark.parametrize("source_type, change", [
    ("confluence", {"space_key": "NEW"}), ("confluence", {"space_key": "", "page_ids": ["9"]}),
    ("jira", {"project_key": "NEW"}), ("jira", {"jql": "status = Done"}),
])
def test_scope_change_of_confluence_or_jira_cleans_the_next_index(session_factory, source_type, change):
    fake = _atlassian_fake(tool_results={"execute_generic_confluence": _search_reply([_page(1)]),
                                         "search_using_jql": [_issue(1)],
                                         "check_for_changes": _report("add_only")},
                           index_states={1: [IndexMeta(state="completed", indexed=1, total=1)]})
    sid = _add(session_factory, fake, source_type)
    _settle(session_factory, sid)
    assert _sync(session_factory, fake, sid).decision == "add_only"
    _settle(session_factory, sid)
    _row(session_factory, sid, "older")
    _change(session_factory, fake, sid, change)
    assert _sync(session_factory, fake, sid).decision == "clean_reindex"
    assert not _live(session_factory, sid, "older")
    with session_factory() as s:
        assert "clean_next_sync" not in s.get(Source, sid).scope


@pytest.mark.parametrize("source_type, created, sent", [
    ("confluence", {"space_key": "DOCS"}, {"space_key": "DOCS", "page_ids": [], "include_children": False}),
    ("confluence", {"page_ids": ["11"]}, {"space_key": "", "page_ids": ["11"], "include_children": False}),
    ("jira", {"project_key": "OPS"}, {"project_key": "OPS", "jql": ""}),
])
def test_a_rename_that_repeats_every_setting_keeps_the_index(session_factory, source_type, created, sent):
    """The edit form sends every setting of the type on each save, also the ones never stored."""
    fake = _atlassian_fake()
    credential = SCOPES[source_type]["credential"]
    sid = _add(session_factory, fake, source_type, **created, credential=credential)
    _settle(session_factory, sid)
    with session_factory() as s:
        source = s.get(Source, sid)
        body = {"name": "Renamed", "settings": {**sent, "credential": credential}}
        SourceService(fake).patch_source(P, source, validate_source_patch(body, source.type))
        s.commit()
    with session_factory() as s:
        source = s.get(Source, sid)
        assert (source.name, source.status) == ("Renamed", "ok")
        assert "clean_next_sync" not in source.scope
    assert not [c for c in fake.calls if c[0] == "update_toolkit"]


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_confluence_and_jira_replies_hold_no_secret(session_factory, source_type):
    fake = _atlassian_fake()
    sid = _add(session_factory, fake, source_type)
    _change(session_factory, fake, sid, {"space_key": "NEW"} if source_type == "confluence" else {"jql": "a = 1"})
    with session_factory() as s:
        body = source_to_dict(s.get(Source, sid))
    title = SCOPES[source_type]["credential"]
    assert body["credential"] == {"elitea_title": title, "label": title}
    assert set(body["settings"]) == ({"space_key", "page_ids", "include_children"} if source_type == "confluence"
                                     else {"project_key", "jql"})
    assert "hidden" not in json.dumps(body) and "clean_next_sync" not in json.dumps(body)


def test_a_source_type_without_a_branch_never_syncs_as_uploaded_files(session_factory):
    fake = _fake()
    with session_factory() as s:
        source = Source(project_id=P, name="x", type="wiki", scope={})
        s.add(source)
        s.commit()
        for call in (lambda: SourceService(fake).start_sync(s, P, source, trigger="manual"),
                     lambda: SourceService(fake).ensure_toolkit(P, source)):
            with pytest.raises(SourceError, match="not supported"):
                call()
    assert not [c for c in fake.calls if c[0] in ("ensure_bucket", "create_toolkit", "test_toolkit_tool")]


# ----------------------------------------------------------------------------- rows that name nothing

_UNUSABLE_JIRA_ROWS = [["Error: private-body"], [{"summary": "no key"}], [{"key": "   "}], [None, 7, []],
                       json.dumps(["Error: private-body"])]


@pytest.mark.parametrize("reply", _UNUSABLE_JIRA_ROWS,
                         ids=["error-string", "no-key", "blank-key", "not-objects", "json-text"])
def test_a_jira_reply_without_one_usable_row_fails_before_the_index_is_removed(session_factory, reply):
    fake, sid = _synced_listed_source(session_factory, "jira")
    _settle(session_factory, sid, item_count=1)
    fake.tool_results["search_using_jql"] = reply
    with pytest.raises(PlatformError) as raised:
        _sync(session_factory, fake, sid)
    assert raised.value.kind == "bad_payload" and "private-body" not in str(raised.value)
    assert [c["tool_name"] for c in _toolkit_calls(fake)] == ["search_using_jql"] and not fake.started_tasks[1:]
    assert _live(session_factory, sid, "OPS-1")
    with session_factory() as s:
        source = s.get(Source, sid)
        assert (source.status, source.item_count, source.sync_state, source.sync_lock_until) == ("ok", 1, "idle", None)


def test_a_jira_reply_with_one_usable_row_among_others_is_indexed(session_factory):
    fake, sid = _synced_listed_source(session_factory, "jira")
    fake.tool_results["search_using_jql"] = ["Error: one row", {"summary": "no key"}, _issue(2)]
    assert _sync(session_factory, fake, sid).item_count == 1
    assert _live(session_factory, sid, "OPS-2") and not _live(session_factory, sid, "OPS-1")


@pytest.mark.parametrize("rows", [
    ["Error: private-body"], [{"title": "no id"}], [{**_page(1), "title": " "}], [None, 7]],
    ids=["error-string", "no-id", "no-title", "not-objects"])
def test_a_confluence_reply_without_one_usable_row_fails_before_the_index_is_removed(session_factory, rows):
    fake, sid = _synced_listed_source(session_factory, "confluence")
    _settle(session_factory, sid, item_count=1)
    fake.tool_results["execute_generic_confluence"] = _search_reply(rows)
    with pytest.raises(PlatformError) as raised:
        _sync(session_factory, fake, sid)
    assert raised.value.kind == "bad_payload" and "private-body" not in str(raised.value)
    assert [c["tool_name"] for c in _toolkit_calls(fake)] == ["execute_generic_confluence"]
    assert _live(session_factory, sid, "1")
    with session_factory() as s:
        source = s.get(Source, sid)
        assert (source.status, source.item_count, source.sync_lock_until) == ("ok", 1, None)


# ----------------------------------------------------------------------------- a claim that another sync took over

_NEWER_UNTIL = dt.datetime(2100, 1, 1, tzinfo=dt.UTC)


def _newer_claim():
    """What the source row holds once an expired claim went to another sync."""
    return {"sync_state": "indexing", "sync_lock_owner": "listing:newer", "sync_lock_until": _NEWER_UNTIL}


def _take_over(sf, sid):
    with sf() as s:
        source = s.get(Source, sid)
        for key, value in _newer_claim().items():
            setattr(source, key, value)
        s.commit()


def _take_over_during(sf, sid, call):
    """``call``, with the takeover made while it is out."""
    def wrapped(*args, **kwargs):
        _take_over(sf, sid)
        return call(*args, **kwargs)
    return wrapped


def _claim_of(sf, sid):
    with sf() as s:
        source = s.get(Source, sid)
        until = source.sync_lock_until
        return (source.sync_state, source.sync_lock_owner, until if until.tzinfo else until.replace(tzinfo=dt.UTC),
                source.status, source.item_count, source.error)


def _listing_reply(source_type, *numbers):
    if source_type == "confluence":
        return _search_reply([_page(number) for number in numbers])
    return [_issue(number) for number in numbers]


def _item_key(source_type, number):
    return str(number) if source_type == "confluence" else f"OPS-{number}"


def _sync_rows(sf, sid):
    with sf() as s:
        rows = s.query(SourceSync).filter_by(source_id=sid).order_by(SourceSync.id)
        return [(row.id, row.status) for row in rows]


def _expire_claim(sf, sid):
    with sf() as s:
        s.get(Source, sid).sync_lock_until = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
        s.commit()


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_an_overtaken_sync_leaves_the_newer_sync_its_index_and_its_rows(session_factory, source_type):
    fake, sid = _synced_listed_source(session_factory, source_type)
    tool, reply, newer = _listing_tool(source_type), _listing_reply(source_type, 1), {}

    def slow_first_listing(config, params):
        fake.tool_results[tool] = _listing_reply(source_type, 2)
        _expire_claim(session_factory, sid)
        _sync(session_factory, fake, sid)
        newer.update(claim=_claim_of(session_factory, sid), calls=len(_toolkit_calls(fake)),
                     syncs=_sync_rows(session_factory, sid))
        return reply

    fake.tool_results[tool] = slow_first_listing
    with pytest.raises(SyncRunning):
        _sync(session_factory, fake, sid)
    assert _toolkit_calls(fake)[newer["calls"]:] == []
    assert _claim_of(session_factory, sid) == newer["claim"]
    assert _sync_rows(session_factory, sid) == newer["syncs"] and newer["syncs"][-1][1] == "running"
    assert _live(session_factory, sid, _item_key(source_type, 2))
    assert not _live(session_factory, sid, _item_key(source_type, 1))


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
@pytest.mark.parametrize("during, calls, status", [
    ("listing", ["listing"], "ok"),
    ("index_meta", ["listing"], "ok"),
    ("remove_index", ["listing", "remove_index"], "new"),
])
def test_a_sync_that_lost_its_claim_stops_before_its_next_step(session_factory, source_type, during, calls, status):
    fake, sid = _synced_listed_source(session_factory, source_type)
    _settle(session_factory, sid, item_count=1)
    tool, reply = _listing_tool(source_type), _listing_reply(source_type, 2)
    fake.tool_results[tool] = reply
    if during == "index_meta":
        fake.index_meta = _take_over_during(session_factory, sid, fake.index_meta)
    else:
        name = tool if during == "listing" else during
        fake.tool_results[name] = _take_over_during(
            session_factory, sid, lambda config, params: reply if during == "listing" else None)
    syncs = _sync_rows(session_factory, sid)
    with pytest.raises(SyncRunning):
        _sync(session_factory, fake, sid)
    assert [c["tool_name"] for c in _toolkit_calls(fake)] == [tool if call == "listing" else call for call in calls]
    assert _claim_of(session_factory, sid) == ("indexing", "listing:newer", _NEWER_UNTIL, status, 1, None)
    assert _live(session_factory, sid, _item_key(source_type, 1))
    assert len(_sync_rows(session_factory, sid)) == len(syncs)


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_sync_that_lost_its_claim_does_not_save_its_new_toolkit(session_factory, source_type):
    fake, sid = _synced_listed_source(session_factory, source_type)
    _settle(session_factory, sid, toolkit_id=None)
    fake.create_toolkit = _take_over_during(session_factory, sid, fake.create_toolkit)
    with pytest.raises(SyncRunning):
        _sync(session_factory, fake, sid)
    assert _toolkit_calls(fake) == []
    with session_factory() as s:
        source = s.get(Source, sid)
        assert (source.toolkit_id, source.sync_lock_owner) == (None, "listing:newer")


def test_a_failed_listing_does_not_free_the_claim_of_a_newer_sync(session_factory):
    fake, sid = _synced_listed_source(session_factory, "jira")
    _settle(session_factory, sid, item_count=1)
    fake.tool_results["search_using_jql"] = _take_over_during(
        session_factory, sid, lambda config, params: ToolInvocation(success=False, error="down"))
    with pytest.raises(PlatformError):
        _sync(session_factory, fake, sid)
    assert _claim_of(session_factory, sid) == ("indexing", "listing:newer", _NEWER_UNTIL, "ok", 1, None)


def test_a_sync_that_lost_its_claim_does_not_hide_a_restricted_page(session_factory):
    fake, sid = _synced_listed_source(session_factory, "confluence")
    _settle(session_factory, sid, item_count=1)
    closed = _search_reply([_page(1, user=["someone"]), _page(2)])
    fake.tool_results["execute_generic_confluence"] = _take_over_during(
        session_factory, sid, lambda config, params: closed)
    with pytest.raises(SyncRunning):
        _sync(session_factory, fake, sid)
    assert [c["tool_name"] for c in _toolkit_calls(fake)] == ["execute_generic_confluence"]
    assert _live(session_factory, sid, "1")
    assert _claim_of(session_factory, sid) == ("indexing", "listing:newer", _NEWER_UNTIL, "ok", 1, None)


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
@pytest.mark.parametrize("when, calls", [
    ("before index_data", ["listing", "remove_index"]),
    ("during index_data", ["listing", "remove_index", "index_data"]),
])
def test_a_sync_that_lost_its_claim_at_the_index_start_commits_nothing_more(session_factory, source_type, when, calls):
    fake, sid = _synced_listed_source(session_factory, source_type)
    fake.tool_results[_listing_tool(source_type)] = _listing_reply(source_type, 2)
    service = SourceService(fake)
    syncs = _sync_rows(session_factory, sid)
    with session_factory() as s:
        def take_over():
            # The catalog write holds SQLite's one write slot, so the takeover goes through the same connection.
            s.connection().execute(Source.__table__.update().where(Source.id == sid).values(**_newer_claim()))

        if when == "before index_data":
            write = service._write_catalog

            def write_then_lose(*args, **kwargs):
                written = write(*args, **kwargs)
                take_over()
                return written

            service._write_catalog = write_then_lose
        else:
            call = fake.test_toolkit_tool

            def lose_then_call(project_id, **kwargs):
                if kwargs["tool_name"] == "index_data":
                    take_over()
                return call(project_id, **kwargs)

            fake.test_toolkit_tool = lose_then_call
        with pytest.raises(SyncRunning):
            service.start_sync(s, P, s.get(Source, sid), trigger="manual")
        s.rollback()
    assert [c["tool_name"] for c in _toolkit_calls(fake)] == [
        _listing_tool(source_type) if call == "listing" else call for call in calls]
    assert len(_sync_rows(session_factory, sid)) == len(syncs)
    with session_factory() as s:
        assert not s.query(CatalogItem).filter_by(source_id=sid, item_key=_item_key(source_type, 2)).count()


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_sync_whose_claim_expired_but_was_not_taken_still_completes(session_factory, source_type):
    fake, sid = _synced_listed_source(session_factory, source_type)
    reply = _listing_reply(source_type, 2)

    def expire(config, params):
        _expire_claim(session_factory, sid)
        return reply

    fake.tool_results[_listing_tool(source_type)] = expire
    assert _sync(session_factory, fake, sid).status == "running"
    assert [c["tool_name"] for c in _toolkit_calls(fake)][1:] == ["remove_index", "index_data"]
    assert _claim_of(session_factory, sid)[1].startswith("sync:fake-task-")


def test_a_sharepoint_sync_goes_on_after_another_claim(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES})
    sid = _sharepoint(session_factory, fake)
    _settle(session_factory, sid)
    fake.tool_results["get_files_list"] = _take_over_during(session_factory, sid, lambda config, params: FILES)
    assert _sync(session_factory, fake, sid).status == "running"
    assert _claim_of(session_factory, sid)[1].startswith("sync:fake-task-")


# ------------------------------------------------------------------ the change check of a listed source

ALL_LISTED = ["sharepoint", "confluence", "jira"]


def _checked_source(session_factory, source_type, reply):
    """A listed source with two items whose first sync finished and left an index; the next check answers ``reply``."""
    if source_type == "sharepoint":
        fake = _fake(tool_results={"get_files_list": FILES})
        sid = _sharepoint(session_factory, fake)
    else:
        fake = _atlassian_fake(tool_results={_listing_tool(source_type): _listing_reply(source_type, 1, 2)})
        sid = _add(session_factory, fake, source_type)
    _sync(session_factory, fake, sid)
    fake.index_states[1] = [IndexMeta(state="completed", indexed=2, total=2)]
    with session_factory() as s:
        assert SourceService(fake).refresh_sync(s, P, s.get(Source, sid)).status == "finished"
        s.commit()
    fake.tool_results["check_for_changes"] = reply
    fake.calls.clear()
    fake.started_tasks.clear()
    return fake, sid


def _names(fake):
    return [c["tool_name"] for c in _toolkit_calls(fake, checks=True)]


def _source_row(session_factory, sid):
    with session_factory() as s:
        row = s.get(Source, sid)
        return row.status, row.sync_state, row.sync_lock_owner, row.error


@pytest.mark.parametrize("source_type", ALL_LISTED)
def test_an_unchanged_source_indexes_nothing_and_keeps_its_index(session_factory, source_type):
    fake, sid = _checked_source(session_factory, source_type, _report("up_to_date"))
    outcome = _sync(session_factory, fake, sid, "run")
    assert (outcome.status, outcome.decision) == ("finished", "up_to_date")
    assert _names(fake) == [_listing_tool(source_type), "check_for_changes"]
    assert fake.started_tasks == []
    assert _source_row(session_factory, sid) == ("ok", "idle", None, None)
    with session_factory() as s:
        sync = s.query(SourceSync).order_by(SourceSync.id.desc()).first()
        assert (sync.decision, sync.status, sync.trigger) == ("up_to_date", "finished", "run")
        assert sync.report["check"]["status"] == "up_to_date" and sync.report["items_recorded"] is True
        assert sync.unchanged == 2 and sync.added == sync.changed == sync.removed == 0
        keys = {row.item_key for row in s.query(SourceSyncItem).filter_by(sync_id=sync.id)}
        assert keys == {row.item_key for row in s.query(CatalogItem).filter_by(source_id=sid, removed_at=None)}
        assert len(keys) == 2


@pytest.mark.parametrize("source_type", ALL_LISTED)
def test_each_check_keeps_its_own_item_list(session_factory, source_type):
    fake, sid = _checked_source(session_factory, source_type, _report("up_to_date"))
    first, second = _sync(session_factory, fake, sid, "run").sync_id, _sync(session_factory, fake, sid, "run").sync_id
    with session_factory() as s:
        assert first != second
        for sync_id in (first, second):
            assert s.query(SourceSyncItem).filter_by(sync_id=sync_id).count() == 2


@pytest.mark.parametrize("source_type", ALL_LISTED)
def test_added_items_index_without_a_clean_and_remove_no_index(session_factory, source_type):
    fake, sid = _checked_source(session_factory, source_type, _report("add_only"))
    outcome = _sync(session_factory, fake, sid, "run")
    assert (outcome.status, outcome.decision) == ("running", "add_only")
    assert _names(fake) == [_listing_tool(source_type), "check_for_changes", "index_data"]
    assert fake.started_tasks[-1][2]["clean_index"] is False
    checked = next(c for c in _toolkit_calls(fake, checks=True) if c["tool_name"] == "check_for_changes")
    assert set(checked["tool_params"]) == {"index_name"} and checked["await_response"] is True


@pytest.mark.parametrize("source_type", ALL_LISTED)
def test_changed_or_removed_items_rebuild_the_index(session_factory, source_type):
    fake, sid = _checked_source(session_factory, source_type, _report("needs_clean_reindex"))
    outcome = _sync(session_factory, fake, sid, "run")
    assert (outcome.status, outcome.decision) == ("running", "clean_reindex")
    expected = [_listing_tool(source_type), "check_for_changes", "index_data"]
    if source_type != "sharepoint":
        expected.insert(2, "remove_index")
    assert _names(fake) == expected
    assert fake.started_tasks[-1][2]["clean_index"] is True


def test_a_report_sent_as_json_text_is_read_like_a_dict(session_factory):
    fake, sid = _checked_source(session_factory, "confluence", json.dumps(_report("up_to_date")))
    assert _sync(session_factory, fake, sid, "run").decision == "up_to_date"


@pytest.mark.parametrize("source_type", ALL_LISTED)
def test_an_item_removed_from_the_source_leaves_the_next_item_list(session_factory, source_type):
    fake, sid = _checked_source(session_factory, source_type, _report("needs_clean_reindex"))
    if source_type == "sharepoint":
        fake.tool_results["get_files_list"] = FILES[:1]
    else:
        fake.tool_results[_listing_tool(source_type)] = _listing_reply(source_type, 1)
    outcome = _sync(session_factory, fake, sid, "run")
    with session_factory() as s:
        assert SourceService(fake).refresh_sync(s, P, s.get(Source, sid)).status == "finished"
        s.commit()
        removed = s.query(CatalogItem).filter(CatalogItem.source_id == sid, CatalogItem.removed_at.isnot(None)).all()
        listed = {row.item_key for row in s.query(SourceSyncItem).filter_by(sync_id=outcome.sync_id)}
        assert len(removed) == 1 and removed[0].item_key not in listed and len(listed) == 1


BAD_REPORTS = [
    pytest.param(ToolInvocation(success=False, error="boom"), id="tool error"),
    pytest.param(_report("incomplete", listing_complete=False, reason="the listing was cut"), id="incomplete"),
    pytest.param(_report("up_to_date", listing_complete=False), id="listing not complete"),
    pytest.param(_report("up_to_date", schema_version=2), id="other schema version"),
    pytest.param(_report("something_new"), id="unknown status"),
    pytest.param("not json", id="text"),
    pytest.param("a\x00b", id="NUL byte"),
    pytest.param(["up_to_date"], id="list"),
    pytest.param(None, id="no reply"),
]


@pytest.mark.parametrize("reply", BAD_REPORTS)
@pytest.mark.parametrize("source_type", ALL_LISTED)
def test_a_run_whose_check_cannot_run_frees_the_claim_and_keeps_the_index(session_factory, source_type, reply):
    fake, sid = _checked_source(session_factory, source_type, reply)
    with pytest.raises(ChangeCheckFailed):
        _sync(session_factory, fake, sid, "run")
    assert _names(fake) == [_listing_tool(source_type), "check_for_changes"]
    assert fake.started_tasks == []
    assert _source_row(session_factory, sid) == ("ok", "idle", None, None)
    assert len(_sync_rows(session_factory, sid)) == 1     # no failed row: the run stage reads none


@pytest.mark.parametrize("reply", BAD_REPORTS)
@pytest.mark.parametrize("source_type", ALL_LISTED)
def test_sync_now_goes_on_without_the_check(session_factory, source_type, reply):
    fake, sid = _checked_source(session_factory, source_type, reply)
    outcome = _sync(session_factory, fake, sid)
    assert outcome.status == "running"
    assert outcome.decision == ("add_only" if source_type == "sharepoint" else "clean_reindex")
    with session_factory() as s:
        sync = s.query(SourceSync).order_by(SourceSync.id.desc()).first()
        assert sync.report["check"]["status"] == "check_failed"
    if source_type != "sharepoint":
        assert "remove_index" in _names(fake)


@pytest.mark.parametrize("source_type", ALL_LISTED)
def test_a_listing_that_fails_at_a_run_start_is_a_failed_check(session_factory, source_type):
    fake, sid = _checked_source(session_factory, source_type, _report("up_to_date"))
    fake.tool_results[_listing_tool(source_type)] = ToolInvocation(success=False, error="down")
    with pytest.raises(ChangeCheckFailed):
        _sync(session_factory, fake, sid, "run")
    assert _source_row(session_factory, sid) == ("ok", "idle", None, None)
    with pytest.raises(PlatformError):
        _sync(session_factory, fake, sid)           # "Sync now" keeps the error it had before


def _mark(session_factory, sid, **fields):
    with session_factory() as s:
        row = s.get(Source, sid)
        for key, value in fields.items():
            setattr(row, key, value)
        s.commit()


@pytest.mark.parametrize("source_type", ALL_LISTED)
def test_a_failed_check_keeps_the_status_of_a_settings_changed_source(session_factory, source_type):
    fake, sid = _checked_source(session_factory, source_type, _report("up_to_date"))
    _mark(session_factory, sid, status="settings_changed")
    fake.tool_results[_listing_tool(source_type)] = ToolInvocation(success=False, error="down")
    with pytest.raises(ChangeCheckFailed):
        _sync(session_factory, fake, sid, "run")
    assert _source_row(session_factory, sid) == ("settings_changed", "idle", None, None)


@pytest.mark.parametrize("status", ["new", "error"])
def test_a_failed_check_still_marks_a_source_without_an_index_as_error(session_factory, status):
    fake, sid = _checked_source(session_factory, "confluence", _report("up_to_date"))
    _mark(session_factory, sid, status=status)
    fake.tool_results[_listing_tool("confluence")] = ToolInvocation(success=False, error="down")
    with pytest.raises(ChangeCheckFailed):
        _sync(session_factory, fake, sid, "run")
    assert _source_row(session_factory, sid)[:2] == ("error", "error")


@pytest.mark.parametrize("source_type", ALL_LISTED)
@pytest.mark.parametrize("error", [CredentialExpired("expired"), BudgetExceeded("budget")])
def test_an_expired_credential_or_budget_at_a_run_start_reaches_the_stage_unchanged(
        session_factory, source_type, error):
    fake, sid = _checked_source(session_factory, source_type, _report("up_to_date"))

    def refuse(config, params):
        raise error

    fake.tool_results["check_for_changes"] = refuse
    with pytest.raises(type(error)) as caught:
        _sync(session_factory, fake, sid, "run")
    assert not isinstance(caught.value, ChangeCheckFailed)
    assert _source_row(session_factory, sid) == ("ok", "idle", None, None)


@pytest.mark.parametrize("error", [CredentialExpired("expired"), BudgetExceeded("budget")])
def test_an_expired_credential_or_budget_for_uploaded_files_reaches_the_stage_unchanged(session_factory, error):
    fake = _fake()
    sid = _uploaded(session_factory, fake, ("a.pdf", b"x"))
    fake.fail_with, fake.fail_on = error, {"get_toolkit"}
    with pytest.raises(type(error)) as caught:
        _sync(session_factory, fake, sid, "run")
    assert not isinstance(caught.value, ChangeCheckFailed)


@pytest.mark.parametrize("source_type", ALL_LISTED)
@pytest.mark.parametrize("why", ["no index", "status new", "status error", "no last sync", "clean marker"])
def test_a_source_with_no_usable_index_rebuilds_without_a_check(session_factory, source_type, why):
    fake, sid = _checked_source(session_factory, source_type, _report("up_to_date"))
    if why == "no index":
        fake.index_states[1] = []
    elif why == "no last sync":
        _mark(session_factory, sid, last_sync_at=None)
    elif why == "clean marker":
        with session_factory() as s:
            row = s.get(Source, sid)
            row.scope = {**row.scope, "clean_next_sync": True}
            s.commit()
    else:
        _mark(session_factory, sid, status=why.split()[1])
    outcome = _sync(session_factory, fake, sid, "run")
    assert (outcome.status, outcome.decision) == ("running", "clean_reindex")
    assert "check_for_changes" not in _names(fake)
    assert fake.started_tasks[-1][2]["clean_index"] is True


@pytest.mark.parametrize("source_type", ALL_LISTED)
def test_a_clean_request_skips_the_check(session_factory, source_type):
    fake, sid = _checked_source(session_factory, source_type, _report("up_to_date"))
    with session_factory() as s:
        outcome = SourceService(fake).start_sync(s, P, s.get(Source, sid), trigger="manual", clean=True)
        s.commit()
    assert outcome.decision == "clean_reindex" and "check_for_changes" not in _names(fake)


def test_a_source_whose_settings_changed_is_still_compared_with_its_index(session_factory):
    fake, sid = _checked_source(session_factory, "sharepoint", _report("up_to_date"))
    _mark(session_factory, sid, status="settings_changed")
    assert _sync(session_factory, fake, sid, "run").decision == "up_to_date"
    assert _source_row(session_factory, sid)[0] == "ok"


@pytest.mark.parametrize("trigger, refused", [("run", True), ("manual", False)])
def test_a_run_start_never_cleans_a_sharepoint_index_that_another_run_searches(session_factory, trigger, refused):
    fake, sid = _checked_source(session_factory, "sharepoint", _report("needs_clean_reindex"))
    _run_holding(session_factory, P, lifecycle.EXTRACTING, sid)
    if refused:
        with pytest.raises(SourceInUse):
            _sync(session_factory, fake, sid, trigger)
        assert fake.started_tasks == [] and _source_row(session_factory, sid) == ("ok", "idle", None, None)
    else:
        assert _sync(session_factory, fake, sid, trigger).decision == "clean_reindex"


def test_another_run_does_not_stop_an_unchanged_sharepoint_check(session_factory):
    fake, sid = _checked_source(session_factory, "sharepoint", _report("up_to_date"))
    _run_holding(session_factory, P, lifecycle.EXTRACTING, sid)
    assert _sync(session_factory, fake, sid, "run").decision == "up_to_date"


def test_an_other_toolkit_sync_is_a_toolkit_index_with_no_item_list(session_factory):
    fake = _fake()
    tid = _own_toolkit(fake, IndexMeta(state="completed", indexed=3, total=3, index_name="idx"))
    sid = _other(session_factory, fake, toolkit_id=tid)
    outcome = _sync(session_factory, fake, sid, "run")
    assert (outcome.status, outcome.decision) == ("finished", "toolkit_index")
    with session_factory() as s:
        sync = s.query(SourceSync).one()
        assert sync.decision == "toolkit_index" and "items_recorded" not in sync.report
        assert s.query(SourceSyncItem).count() == 0


@pytest.mark.parametrize("reply, decision", [
    (_report("up_to_date"), "up_to_date"), (_report("add_only"), "add_only"),
    (_report("needs_clean_reindex"), "clean_reindex"), (json.dumps(_report("add_only")), "add_only")])
def test_the_status_map(reply, decision):
    assert parse_change_report(reply)[0] == decision


def test_the_stored_check_is_capped_and_holds_only_numbers_as_counts():
    reply = _report("add_only", warnings=[f"w{i}" + "é" * 400 for i in range(9)], items=[{"key": "k"}] * 50,
                    counts={"added": 2, "changed": True, "removed": "x", "unchanged": 0})
    _, check = parse_change_report(reply)
    assert len(check["warnings"]) == 5 and all(len(w) == 300 for w in check["warnings"])
    assert check["counts"] == {"added": 2, "unchanged": 0} and "items" not in check


def test_an_incomplete_report_names_its_reason_with_a_cap():
    with pytest.raises(SourceError, match="the change check could not finish: .{0,400}") as caught:
        parse_change_report(_report("incomplete", listing_complete=False, reason="ü" * 1000))
    assert len(str(caught.value)) < 400


# ------------------------------------------------------------------ the sync stage checks every source

def _run_events(sf, run_id):
    with sf() as s:
        return [e.message for e in s.query(RunEvent).filter_by(run_id=run_id).order_by(RunEvent.id)]


@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_run_on_an_unchanged_source_indexes_nothing_and_says_so(session_factory, source_type):
    fake, sid = _checked_source(session_factory, source_type, _report("up_to_date"))
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    execute()
    assert fake.started_tasks == [] and "remove_index" not in _names(fake)
    with session_factory() as s:
        run = s.get(Run, run_id)
        entry = run.sources_snapshot[str(sid)]
        assert entry["decision"] == "up_to_date" and entry["item_count"] == 2 and run.stale_sources is False
        assert (entry["added"], entry["changed"], entry["removed"]) == (0, 0, 0)
        assert entry["sync_id"] == _newest_sync(session_factory)
    assert _run_events(session_factory, run_id)[-1] == "Sources up to date"


def test_a_run_that_indexed_something_does_not_say_sources_are_up_to_date(session_factory):
    fake, sid = _checked_source(session_factory, "jira", _report("add_only", counts={"added": 1}))
    fake.tool_results[_listing_tool("jira")] = _listing_reply("jira", 1, 2, 3)
    fake.index_states[1] = [IndexMeta(state="completed", indexed=3, total=3)]
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    execute()
    with session_factory() as s:
        entry = s.get(Run, run_id).sources_snapshot[str(sid)]
        assert entry["decision"] == "add_only" and entry["added"] == 1
    assert "Sources up to date" not in _run_events(session_factory, run_id)


@pytest.mark.parametrize("source_type", ALL_LISTED)
def test_a_run_whose_check_fails_uses_the_last_index_and_names_it_on_the_run(session_factory, source_type):
    fake, sid = _checked_source(session_factory, source_type, _report("incomplete", listing_complete=False))
    before = _source_row(session_factory, sid)
    syncs = _sync_rows(session_factory, sid)
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    execute()
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert run.sources_snapshot[str(sid)]["decision"] == "check_failed" and run.stale_sources is True
        assert run.sources_snapshot[str(sid)]["added"] == 0
        name = s.get(Source, sid).name
    assert f"{name}: change check failed, last index used" in _run_events(session_factory, run_id)
    assert "Sources up to date" not in _run_events(session_factory, run_id)
    assert _source_row(session_factory, sid) == before and _sync_rows(session_factory, sid) == syncs
    assert fake.started_tasks == []


def test_a_run_saves_a_failure_when_the_first_check_of_a_source_cannot_run(session_factory):
    def refuse(config, params):
        raise PlatformError("listing refused", kind="tool_failed")

    fake = _fake(tool_results={"get_files_list": refuse})
    sid = _sharepoint(session_factory, fake)
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    entry = _stops_with(session_factory, run_id, execute, sid, "sync_failed")
    assert entry["reusable"] is False
    with session_factory() as s:
        assert s.get(Run, run_id).stale_sources is False
    assert not [m for m in _run_events(session_factory, run_id) if "listing refused" in m]


def test_a_run_uses_the_last_index_of_a_source_that_another_run_holds(session_factory):
    fake, sid = _synced_listed_source(session_factory, "jira")
    with session_factory() as s:
        assert SourceService(fake).refresh_sync(s, P, s.get(Source, sid)).status == "finished"
        s.commit()
    fake.tool_results["check_for_changes"] = _report("needs_clean_reindex")
    fake.calls.clear()
    fake.started_tasks.clear()
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    _run_holding(session_factory, P, lifecycle.ANSWERING, sid)   # after the claim: the worker leases its own run
    execute()
    assert "remove_index" not in _names(fake) and fake.started_tasks == []
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert run.sources_snapshot[str(sid)]["decision"] == "in_use" and run.stale_sources is True
    assert "Listed: another run is using the source, last index used" in _run_events(session_factory, run_id)


def _count_open_syncs_then_finish_them(session_factory, fake, seen):
    """What a poll tick does in the tests below: note how many syncs are open, then let the platform finish them all."""
    def sleep(_seconds):
        with session_factory() as s:
            seen.append(s.query(SourceSync).filter(SourceSync.status.in_(("running", "finalising"))).count())
            for toolkit_id in {row.toolkit_id for row in s.query(Source) if row.toolkit_id}:
                fake.index_states[toolkit_id] = [IndexMeta(state="completed", indexed=2, total=2)]
    return sleep


@pytest.mark.parametrize("setting, sources, most_at_once",
                         [(3, 5, 3), (1, 5, 1), (0, 5, 1), (None, 5, 3), (50, 11, 10)],
                         ids=["three", "one", "zero-is-one", "default", "fifty-is-the-cap"])
def test_the_sync_stage_runs_at_most_the_set_number_of_syncs_at_once(session_factory, setting, sources, most_at_once):
    fake = _fake(tool_results={"get_files_list": FILES})
    ids = [_sharepoint(session_factory, fake) for _ in range(sources)]
    seen: list[int] = []
    overrides = {} if setting is None else {"sync.parallel_sources": setting}
    run_id, execute = _sync_stage_for(session_factory, fake, ids, overrides=overrides,
                                      sleep=_count_open_syncs_then_finish_them(session_factory, fake, seen))
    execute()
    assert max(seen) == most_at_once
    with session_factory() as s:
        snapshot = s.get(Run, run_id).sources_snapshot
        assert sorted(snapshot) == sorted(str(sid) for sid in ids)
        assert {entry["decision"] for entry in snapshot.values()} == {"clean_reindex"}


def test_a_sync_that_runs_too_long_is_saved_as_failed_with_the_timeout_text(session_factory, monkeypatch):
    monkeypatch.setattr("plugins.questionnaire_plugin.core.pipeline.sync.SYNC_TIMEOUT_SECONDS", -1.0)
    fake = _fake(tool_results={"get_files_list": FILES})
    sid = _sharepoint(session_factory, fake)
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    entry = _stops_with(session_factory, run_id, execute, sid, "timed_out")
    assert entry["reusable"] is False      # a clean rebuild removed the old index first
    with session_factory() as s:
        assert s.get(Source, sid).status == "error"


def test_a_new_confluence_page_that_the_toolkit_check_cannot_see_is_added(session_factory):
    fake, sid = _synced_listed_source(session_factory, "confluence")
    # the app listing shows page 2, but the toolkit check lists only the saved page ids and says up to date
    fake.tool_results["execute_generic_confluence"] = _search_reply([_page(1), _page(2)])
    fake.tool_results["check_for_changes"] = _report("up_to_date")
    fake.calls.clear()
    outcome = _sync(session_factory, fake, sid, "run")
    assert (outcome.status, outcome.decision) == ("running", "add_only")
    assert _names(fake) == ["execute_generic_confluence", "check_for_changes", "index_data"]
    assert fake.started_tasks[-1][2]["clean_index"] is False and fake.started_tasks[-1][2]["page_ids"] == ["1", "2"]
    with session_factory() as s:
        assert s.query(SourceSync).order_by(SourceSync.id.desc()).first().report["check"]["status"] == "add_only"
        assert sorted(r.item_key for r in s.query(CatalogItem).filter_by(source_id=sid, removed_at=None)) == ["1", "2"]


def test_a_confluence_listing_with_no_new_page_stays_up_to_date(session_factory):
    fake, sid = _synced_listed_source(session_factory, "confluence")
    fake.tool_results["check_for_changes"] = _report("up_to_date")
    fake.started_tasks.clear()
    outcome = _sync(session_factory, fake, sid, "run")
    assert (outcome.status, outcome.decision) == ("finished", "up_to_date")
    assert fake.started_tasks == []


def _uploaded(session_factory, fake, *files):
    service = SourceService(fake)
    with session_factory() as s:
        source = service.create_source(s, P, validate_new_source({"name": "Docs"}))
        s.commit()
        sid = source.id
    with session_factory() as s:
        for name, data in files:
            service.upload_file(P, s.get(Source, sid), name, data, "application/pdf")
    return sid


def _finish_sync_of(session_factory, fake, sid):
    with session_factory() as s:
        source = s.get(Source, sid)
        fake.index_states[source.toolkit_id] = ["completed"]
        assert SourceService(fake).refresh_sync(s, P, source).status == "finished"
        s.commit()


def test_a_run_keeps_the_decision_of_a_sync_that_the_sources_page_ended_first(session_factory, monkeypatch):
    fake = _fake()
    sid = _uploaded(session_factory, fake, ("a.pdf", b"x"))
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    poll = SourceService.poll_sync

    def sources_page_polls_first(service, *args):
        _finish_sync_of(session_factory, fake, sid)
        return poll(service, *args)

    monkeypatch.setattr(SourceService, "poll_sync", sources_page_polls_first)
    execute()
    with session_factory() as s:
        assert s.get(Run, run_id).sources_snapshot[str(sid)]["decision"] == "clean_reindex"
    assert "Sources up to date" not in _run_events(session_factory, run_id)


def test_a_run_reuses_the_index_of_uploaded_files_when_the_platform_fails_at_its_start(session_factory):
    fake = _fake()
    sid = _uploaded(session_factory, fake, ("a.pdf", b"x"))
    _sync(session_factory, fake, sid)
    _finish_sync_of(session_factory, fake, sid)
    fake.fail_with, fake.fail_on = PlatformError("timeout", kind="timeout"), {"get_toolkit"}
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    execute()
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert run.sources_snapshot[str(sid)]["decision"] == "check_failed" and run.stale_sources is True
        details = [e.data for e in s.query(RunEvent).filter_by(run_id=run_id)]
    assert not [d for d in details if "detail" in (d or {})]      # the platform text stays out of the events


def test_one_failed_source_of_three_is_saved_and_the_others_keep_their_result(session_factory):
    fake = _fake(tool_results={"get_files_list": FILES})
    ids = [_sharepoint(session_factory, fake) for _ in range(3)]
    with session_factory() as s:
        s.get(Source, ids[1]).enabled = False
        s.commit()
    run_id, execute = _sync_stage_for(session_factory, fake, ids,
                                      sleep=_count_open_syncs_then_finish_them(session_factory, fake, []))
    entry = _stops_with(session_factory, run_id, execute, ids[1], "source_unavailable", count=1, total=3)
    assert entry["reusable"] is False
    with session_factory() as s:
        snapshot = s.get(Run, run_id).sources_snapshot
    assert [snapshot[str(i)]["decision"] for i in (ids[0], ids[2])] == ["clean_reindex"] * 2


def test_a_source_that_needs_a_new_sign_in_gets_its_own_code(session_factory):
    fake = _fake(tool_results={"get_files_list": ToolInvocation(success=False, requires_authorization=True)})
    sid = _sharepoint(session_factory, fake)
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    _stops_with(session_factory, run_id, execute, sid, "needs_sign_in")


@pytest.mark.parametrize("sync_decision, last_sync, expected", [
    ("add_only", True, True), ("clean_reindex", True, False), (None, True, False), ("add_only", False, False)])
def test_an_index_is_reusable_after_a_failed_sync_row_only_when_the_sync_added_to_it(sync_decision, last_sync, expected):
    from plugins.questionnaire_plugin.core.pipeline.sync import _reusable
    source = Source(status="error", last_sync_at=dt.datetime.now(dt.UTC) if last_sync else None)
    assert _reusable(source, after_sync_row=True, sync_decision=sync_decision) is expected


@pytest.mark.parametrize("status, last_sync, expected", [("ok", True, True), ("partial", True, True),
                                                          ("error", True, False), ("ok", False, False)])
def test_an_index_is_reusable_after_a_refused_start_when_the_source_status_says_it_answers(status, last_sync, expected):
    from plugins.questionnaire_plugin.core.pipeline.sync import _reusable
    source = Source(status=status, last_sync_at=dt.datetime.now(dt.UTC) if last_sync else None)
    assert _reusable(source, after_sync_row=False, sync_decision=None) is expected


@pytest.mark.parametrize("error", [CredentialExpired("expired"), BudgetExceeded("budget")])
def test_an_expired_sign_in_in_the_sync_stage_writes_no_failure_and_resume_skips_saved_sources(session_factory, error):
    calls = []

    def listing(config, params):
        calls.append(1)
        if len(calls) == 2:
            raise error
        return FILES

    fake = _fake(tool_results={"get_files_list": listing})
    ids = [_sharepoint(session_factory, fake) for _ in range(2)]
    run_id, execute = _sync_stage_for(session_factory, fake, ids, overrides={"sync.parallel_sources": 1},
                                      sleep=_count_open_syncs_then_finish_them(session_factory, fake, []))
    with pytest.raises(type(error)):
        execute()
    with session_factory() as s:
        assert sorted(s.get(Run, run_id).sources_snapshot) == [str(ids[0])]      # no entry for the refused source
    execute()                                                                   # Resume: only the second source is left
    with session_factory() as s:
        assert sorted(s.get(Run, run_id).sources_snapshot) == sorted(str(i) for i in ids)


def test_a_refused_index_start_of_uploaded_files_asks_the_user_and_keeps_the_index_usable(session_factory):
    fake = _fake()
    sid = _uploaded(session_factory, fake, ("a.pdf", b"x"))
    _sync(session_factory, fake, sid)
    _finish_sync_of(session_factory, fake, sid)
    with session_factory() as s:
        SourceService(fake).upload_file(P, s.get(Source, sid), "b.pdf", b"y", "application/pdf")
    _refuse_index_start(fake)
    run_id, execute = _sync_stage_for(session_factory, fake, sid)
    entry = _stops_with(session_factory, run_id, execute, sid, "sync_failed")
    assert entry["reusable"] is True
    assert not [m for m in _run_events(session_factory, run_id) if "refused" in m]


def test_a_run_waits_for_a_live_claim_on_uploaded_files_and_then_syncs(session_factory):
    fake = _fake()
    sid = _uploaded(session_factory, fake, ("a.pdf", b"x"))
    _settle(session_factory, sid, sync_state="indexing", status="new", last_sync_at=None,
            sync_lock_until=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=10))
    waited = []
    finish_syncs = _count_open_syncs_then_finish_them(session_factory, fake, [])

    def the_other_start_ends(seconds):
        waited.append(True)
        assert len(waited) < 20      # a stuck wait fails here and does not poll for hours
        if len(waited) == 1:
            assert fake.started_tasks == []      # nothing starts while the claim lives
            _settle(session_factory, sid, sync_state="idle", status="new", last_sync_at=None, sync_lock_until=None)
        else:
            finish_syncs(seconds)

    run_id, execute = _sync_stage_for(session_factory, fake, sid, sleep=the_other_start_ends)
    execute()
    assert len(fake.started_tasks) == 1 and waited
    with session_factory() as s:
        assert s.get(Run, run_id).sources_snapshot[str(sid)]["decision"] == "clean_reindex"
