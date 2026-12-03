"""A run's sync result end to end: the real sync stage writes the run, then the run routes read it back.

The stage tests of ``test_source_types`` and the route tests of ``test_runs_api`` each cover one half, with the other
half hand-built. These tests join the two: nothing is inserted by hand between the stage and the route.
"""

from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from plugins.questionnaire_plugin.core.db.models import Run, Source, SourceSyncItem
from plugins.questionnaire_plugin.core.platform.client import IndexMeta
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.platform.roles import StaticRoleResolver
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.tests.conftest import make_plugin_app
from plugins.questionnaire_plugin.tests.unit.test_api_authz import (
    P1,
    P2,
    SECRET,
    STRANGER,
    VIEWER,
    hdr,
)
from plugins.questionnaire_plugin.tests.unit.test_source_types import (
    ALL_LISTED,
    _add,
    _atlassian_fake,
    _checked_source,
    _finish_sync_of,
    _listing_reply,
    _listing_tool,
    _names,
    _other,
    _own_toolkit,
    _report,
    _run_events,
    _sync,
    _sync_stage_for,
    _uploaded,
)

KEY = Fernet.generate_key().decode()


def _client(session_factory, sqlite_url, fake):
    """The plugin app on the same database and the same fake platform the sync stage used."""
    settings = Settings(database_url=sqlite_url, ui_host_shared_secret=SECRET, platform_api_url="http://platform",
                        credential_key=KEY)
    roles = StaticRoleResolver({(P1, VIEWER): ["viewer"]})
    app, _module = make_plugin_app(session_factory, settings, roles, platform=fake)
    return app.test_client()


def _run_the_stage(session_factory, fake, source_ids):
    """Run the sync stage once; the second value is the list of waits it made while polling for an index."""
    waits = []
    run_id, execute = _sync_stage_for(session_factory, fake, source_ids, sleep=waits.append)
    execute()
    return run_id, waits


def _end_the_run(session_factory, run_id):
    """The stage alone leaves the run open, and an open run holds its sources; a real run ends before the next one."""
    with session_factory() as s:
        s.get(Run, run_id).status = lifecycle.FINISHED
        s.commit()


def _unchanged_source(session_factory, kind):
    """A source whose last sync finished and left an index, with nothing changed since."""
    if kind in ALL_LISTED:
        fake, sid = _checked_source(session_factory, kind, _report("up_to_date"))
    elif kind == "uploaded_files":
        fake = FakePlatformClient()
        sid = _uploaded(session_factory, fake, ("a.pdf", b"x"))
        _sync(session_factory, fake, sid)
        _finish_sync_of(session_factory, fake, sid)
    else:
        fake = FakePlatformClient()
        toolkit = _own_toolkit(fake, IndexMeta(state="completed", indexed=3, total=3, index_name="idx"))
        sid = _other(session_factory, fake, toolkit)
    fake.started_tasks.clear()
    return fake, sid


@pytest.mark.parametrize("kind", [*ALL_LISTED, "uploaded_files", "other_toolkit"])
def test_a_run_on_an_unchanged_source_waits_for_no_index_and_shows_sources_up_to_date(session_factory, sqlite_url, kind):
    fake, sid = _unchanged_source(session_factory, kind)
    run_id, waits = _run_the_stage(session_factory, fake, sid)
    assert fake.started_tasks == [] and waits == []
    assert "remove_index" not in _names(fake)
    client = _client(session_factory, sqlite_url, fake)
    shown = client.get(f"/backend/runs/{run_id}", headers=hdr(VIEWER))
    assert shown.status_code == 200
    summary = shown.get_json()["sources_summary"]
    assert summary["up_to_date"] is True and summary["title"] == "Sources up to date"
    assert len(summary["lines"]) == 1 and summary["lines"][0].endswith(": up to date") and summary["warnings"] == []
    assert _run_events(session_factory, run_id)[-1] == "Sources up to date"
    listed = next(r for r in client.get("/backend/runs", headers=hdr(VIEWER)).get_json()["items"] if r["id"] == run_id)
    assert listed["sources_summary"] == summary


def test_two_runs_in_a_row_on_an_unchanged_source_both_show_sources_up_to_date(session_factory, sqlite_url):
    fake, sid = _checked_source(session_factory, "jira", _report("up_to_date"))
    first, first_waits = _run_the_stage(session_factory, fake, sid)
    _end_the_run(session_factory, first)
    second, second_waits = _run_the_stage(session_factory, fake, sid)
    assert first != second and first_waits == [] and second_waits == [] and fake.started_tasks == []
    client = _client(session_factory, sqlite_url, fake)
    titles = [client.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()["sources_summary"]["title"]
              for rid in (first, second)]
    assert titles == ["Sources up to date", "Sources up to date"]


def test_a_run_that_added_a_page_shows_sources_synced_and_not_up_to_date(session_factory, sqlite_url):
    fake, sid = _checked_source(session_factory, "jira", _report("add_only", counts={"added": 1}))
    fake.tool_results[_listing_tool("jira")] = _listing_reply("jira", 1, 2, 3)
    with session_factory() as s:
        source = s.get(Source, sid)
        name, toolkit_id = source.name, source.toolkit_id
    fake.index_states[toolkit_id] = [IndexMeta(state="completed", indexed=3, total=3)]
    run_id, _waits = _run_the_stage(session_factory, fake, sid)
    assert len(fake.started_tasks) == 1
    client = _client(session_factory, sqlite_url, fake)
    summary = client.get(f"/backend/runs/{run_id}", headers=hdr(VIEWER)).get_json()["sources_summary"]
    assert summary["up_to_date"] is False and summary["title"] == "Sources synced"
    assert summary["lines"] == [f"{name}: 1 added"]


def _two_listed_sources(session_factory):
    """A Jira source with two issues and a Confluence source with three pages, both indexed and unchanged."""
    fake = _atlassian_fake(tool_results={_listing_tool("jira"): _listing_reply("jira", 1, 2),
                                         _listing_tool("confluence"): _listing_reply("confluence", 3, 4, 5)})
    ids = {}
    for kind, count in (("jira", 2), ("confluence", 3)):
        ids[kind] = _add(session_factory, fake, kind)
        _sync(session_factory, fake, ids[kind])
        with session_factory() as s:
            fake.index_states[s.get(Source, ids[kind]).toolkit_id] = [IndexMeta(state="completed", indexed=count, total=count)]
        _finish_sync_of(session_factory, fake, ids[kind])
    fake.tool_results["check_for_changes"] = _report("up_to_date")
    fake.started_tasks.clear()
    return fake, ids


def test_a_run_stores_the_items_and_versions_of_each_source_and_the_route_returns_them(session_factory, sqlite_url):
    fake, ids = _two_listed_sources(session_factory)
    run_id, _waits = _run_the_stage(session_factory, fake, [ids["jira"], ids["confluence"]])
    with session_factory() as s:
        snapshot = s.get(Run, run_id).sources_snapshot
        sync_ids = {kind: snapshot[str(sid)]["sync_id"] for kind, sid in ids.items()}
    assert len(set(sync_ids.values())) == 2
    client = _client(session_factory, sqlite_url, fake)
    bodies = {kind: client.get(f"/backend/runs/{run_id}/sources/{sid}/items", headers=hdr(VIEWER)).get_json()
              for kind, sid in ids.items()}
    jira, confluence = bodies["jira"], bodies["confluence"]
    assert jira["listed"] is True and jira["sync_id"] == sync_ids["jira"] and jira["total"] == 2
    assert {i["key"]: i["version"] for i in jira["items"]} == {
        "OPS-1": "2026-02-03T10:00:00.000+0000", "OPS-2": "2026-02-03T10:00:00.000+0000"}
    assert confluence["listed"] is True and confluence["sync_id"] == sync_ids["confluence"] and confluence["total"] == 3
    assert {i["key"]: i["version"] for i in confluence["items"]} == {"3": "3", "4": "3", "5": "3"}
    assert all(i["name"] and i["url"] for i in jira["items"] + confluence["items"])
    assert jira["decision"] == confluence["decision"] == "up_to_date"
    with session_factory() as s:
        stored = {(row.sync_id, row.item_key) for row in s.query(SourceSyncItem)}
    assert {(sync_ids["jira"], "OPS-1"), (sync_ids["confluence"], "5")} <= stored


def test_the_items_of_a_finished_run_do_not_change_when_the_source_changes_later(session_factory, sqlite_url):
    fake, ids = _two_listed_sources(session_factory)
    sid = ids["jira"]
    run_id, _waits = _run_the_stage(session_factory, fake, sid)
    _end_the_run(session_factory, run_id)
    client = _client(session_factory, sqlite_url, fake)
    url = f"/backend/runs/{run_id}/sources/{sid}/items"
    before = client.get(url, headers=hdr(VIEWER)).get_json()
    fake.tool_results[_listing_tool("jira")] = _listing_reply("jira", 1, 2, 3)
    fake.tool_results["check_for_changes"] = _report("add_only", counts={"added": 1})
    with session_factory() as s:
        fake.index_states[s.get(Source, sid).toolkit_id] = [IndexMeta(state="completed", indexed=3, total=3)]
    _sync(session_factory, fake, sid)
    after = client.get(url, headers=hdr(VIEWER)).get_json()
    assert before["total"] == after["total"] == 2
    assert after["items"] == before["items"] and after["sync_id"] == before["sync_id"]


def test_a_source_of_the_run_without_an_item_list_says_so_and_lists_nothing(session_factory, sqlite_url):
    fake = FakePlatformClient()
    toolkit = _own_toolkit(fake, IndexMeta(state="completed", indexed=3, total=3, index_name="idx"))
    sid = _other(session_factory, fake, toolkit)
    run_id, _waits = _run_the_stage(session_factory, fake, sid)
    body = _client(session_factory, sqlite_url, fake).get(
        f"/backend/runs/{run_id}/sources/{sid}/items", headers=hdr(VIEWER)).get_json()
    assert body["listed"] is False and body["items"] == [] and body["decision"] == "toolkit_index"


def test_the_items_of_a_run_are_refused_to_a_user_of_another_project_and_to_a_stranger(session_factory, sqlite_url):
    fake, sid = _checked_source(session_factory, "jira", _report("up_to_date"))
    run_id, _waits = _run_the_stage(session_factory, fake, sid)
    client = _client(session_factory, sqlite_url, fake)
    url = f"/backend/runs/{run_id}/sources/{sid}/items"
    assert client.get(url, headers=hdr(VIEWER)).status_code == 200
    assert client.get(url, headers=hdr(VIEWER, project=P2)).status_code == 403
    assert client.get(url, headers=hdr(STRANGER)).status_code == 403
    assert client.get(url, headers=hdr(VIEWER, secret=None)).status_code == 403


def test_the_run_page_reads_the_summary_and_the_items_route_the_stage_and_routes_fill():
    """The UI has no JavaScript runner, so the wiring from the route bodies to the screen is read from the source."""
    src = Path(__file__).resolve().parents[2] / "static" / "ui" / "template" / "src"
    card, page = src / "components" / "SourcesUsed.jsx", src / "pages" / "RunPage.jsx"
    if not card.exists() or not page.exists():
        pytest.skip("UI source is not part of this deployment")
    card_text, page_text = card.read_text(encoding="utf-8"), page.read_text(encoding="utf-8")
    assert "`/runs/${runId}/sources/${sourceId}/items?limit=" in card_text
    assert "{item.version ? ` (${item.version})` : ''}" in card_text
    assert "summary?.title" in card_text and "summary?.lines" in card_text
    assert "summary={run.sources_summary}" in page_text
