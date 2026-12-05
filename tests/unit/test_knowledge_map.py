"""The refresh of a source's knowledge map: chunk facts, topics, links, change-only work and the report."""

import datetime as dt
import json

import pytest
from plugins.questionnaire_plugin.core.db.base import utcnow
from plugins.questionnaire_plugin.core.db.models import (
    CatalogItem,
    CatalogRelation,
    Community,
    CommunityMember,
    Source,
    SourceSync,
    Topic,
    TopicChunk,
)
from plugins.questionnaire_plugin.core.platform.errors import (
    BudgetExceeded,
    CredentialExpired,
    PlatformError,
)
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.platform.llm import FakeLlmClient
from plugins.questionnaire_plugin.core.runs.settings_store import set_setting
from plugins.questionnaire_plugin.core.sources import knowledge_map
from plugins.questionnaire_plugin.core.sources.knowledge_map import (
    EXPIRED_SIGN_IN,
    MAX_CHUNK_ID,
    NO_MODEL,
    ChunkFacts,
    build_relations,
    chunk_facts,
    claim_map_refresh,
    item_chunks,
    refresh_source_map,
)
from plugins.questionnaire_plugin.core.sources.map_queries import neighbours
from sqlalchemy import event

P = 1
SITE = "https://contoso.sharepoint.com/sites/qa"


class MapPlatform(FakePlatformClient):
    """The platform fake, answering each filtered search with the chunks of the item the filter names."""

    def __init__(self, **options):
        super().__init__(**options)
        self.by_item = {}
        self.errors = {}

    def search_index(self, project_id, *, toolkit_config, query, index_name, filter=None, search_top=10,
                     cut_off=None, full_text_search=None, extended=False):
        key = next(iter(filter.values()))
        if key in self.errors:
            raise self.errors[key]
        self.search_results = self.by_item.get(key, [_hit(key)])
        return super().search_index(project_id, toolkit_config=toolkit_config, query=query, index_name=index_name,
                                    filter=filter, search_top=search_top, cut_off=cut_off)

    def searched(self):
        return [next(iter(c[1]["filter"].values())) for c in self.calls if c[0] == "search_index"]


def _hit(key, text=None, **metadata):
    return {"page_content": text if text is not None else f"text of {key}", "score": 0.9,
            "metadata": {"chunk_id": f"{key}-1", "page_number": 3, "section_number": "2.1", **metadata}}


def _answer(messages):
    name = messages[1]["content"].split("\n")[0].removeprefix("Document: ")
    return json.dumps({"topics": [{"label": f"About {name}", "summary": "A summary.", "chunks": [1]}]})


def _llm(answer=_answer, **options):
    return FakeLlmClient(answer, **options)


def _source(sf, platform, items, source_type="uploaded_files"):
    """A synced source with one catalog item per entry of ``items``: key -> extra column values."""
    toolkit = platform.create_toolkit(P, toolkit_type="artifact", name="t", settings={})
    with sf() as s:
        source = Source(project_id=P, name="docs", type=source_type, scope={"site_url": SITE},
                        toolkit_id=toolkit["id"], index_name="qsrc1")
        s.add(source)
        s.flush()
        for key, values in items.items():
            s.add(CatalogItem(project_id=P, source_id=source.id, item_key=key, kind="file",
                              **{"name": key, "version": "v1", "metadata_": {}, **values}))
        s.commit()
        return source.id


def _due(sf, source_id):
    with sf() as s:
        sync = SourceSync(project_id=P, source_id=source_id, trigger="manual", status="finished",
                          started_at=utcnow(), map_state="due", map_credential=b"sealed")
        s.add(sync)
        s.commit()
        claim = claim_map_refresh(s)
        s.commit()
        assert claim.sync_id == sync.id
        return claim


def _refresh(sf, platform, source_id, llm=None):
    claim = _due(sf, source_id)
    return claim, refresh_source_map(sf, claim, platform, llm or _llm())


def _item(s, key):
    return s.query(CatalogItem).filter_by(item_key=key).one()


def _topics(s, key):
    return [t.label for t in s.query(Topic).filter_by(item_id=_item(s, key).id).order_by(Topic.id)]


def _links(s):
    keys = {item.id: item.item_key for item in s.query(CatalogItem)}
    return sorted((keys[r.from_item_id], keys[r.to_item_id], r.kind, r.confidence) for r in s.query(CatalogRelation))


# --------------------------------------------------------------- chunk facts


def test_chunk_facts_read_the_page_rule_and_the_relation_keys():
    facts = chunk_facts({"chunk_id": 7, "page": 0, "section_number": "4.10", "section_path": "Home > Quality",
                         "related_docs": "d1; d2\nd3;", "linked_from": f"{SITE}/a.aspx; {SITE}/b.aspx"})
    assert facts == ChunkFacts("7", 1, "4.10", "Home > Quality", ("d1", "d2", "d3"),
                               (f"{SITE}/a.aspx", f"{SITE}/b.aspx"))
    assert chunk_facts({"section": "Quality"}).section_path == "Quality"


@pytest.mark.parametrize("metadata", [None, {}, {"related_docs": ["d1"], "linked_from": 5, "page_number": "x",
                                                  "section_number": 4.1, "section_path": 3}])
def test_missing_or_unreadable_chunk_keys_give_empty_facts(metadata):
    assert chunk_facts(metadata) == ChunkFacts()


def test_chunk_ids_and_page_numbers_fit_their_columns():
    facts = chunk_facts({"chunk_id": "é" * 300, "page_number": 2**40, "section_number": "9" * 100})
    assert facts.chunk_id == "é" * MAX_CHUNK_ID and facts.page_number is None and len(facts.section_number) == 64
    assert chunk_facts({"chunk_id": "\x00"}).chunk_id is None


@pytest.mark.parametrize("source_type, field", [
    ("sharepoint", "Path"), ("confluence", "id"), ("jira", "issue_key"), ("uploaded_files", "name")])
def test_the_chunks_of_an_item_come_from_a_search_filtered_to_its_key(session_factory, source_type, field):
    platform = MapPlatform()
    source_id = _source(session_factory, platform, {"k1": {"name": "The item"}}, source_type)
    with session_factory() as s:
        hits = item_chunks(platform, P, s.get(Source, source_id), _item(s, "k1"), 12)
    (call,) = [c[1] for c in platform.calls if c[0] == "search_index"]
    assert [h.page_content for h in hits] == ["text of k1"]
    assert (call["filter"], call["query"], call["index_name"], call["search_top"], call["cut_off"]) == (
        {field: "k1"}, "The item", "qsrc1", 12, 0.0)


# ----------------------------------------------------------------- relations


def test_a_url_in_the_text_links_the_item_once_and_never_to_itself():
    by_url = {f"{SITE}/a": 1, f"{SITE}/b": 2, f"{SITE}/c_(1)": 3}
    text = f"See ({SITE}/b). Again: {SITE}/b, and {SITE}/c_(1). Self {SITE}/a, other {SITE}/bb"
    found = build_relations(1, {}, [(text, ChunkFacts()), (text, ChunkFacts())], {}, {}, by_url)
    assert found == {(2, "text_link"): 0.5, (3, "text_link"): 0.5}


def test_sharepoint_related_documents_page_links_and_text_links_get_their_confidence(session_factory):
    platform = MapPlatform()
    platform.by_item["/a.docx"] = [_hit("/a.docx", f"Read {SITE}/b.docx", related_docs="doc-b; doc-gone",
                                        linked_from=f"{SITE}/page.aspx", section_path="Quality > Policies")]
    source_id = _source(session_factory, platform, {
        "/a.docx": {"metadata_": {"doc_id": "doc-a"}, "url": f"{SITE}/a.docx"},
        "/b.docx": {"metadata_": {"doc_id": "doc-b"}, "url": f"{SITE}/b.docx"},
        "/page.aspx": {"url": f"{SITE}/page.aspx"}}, "sharepoint")
    _, report = _refresh(session_factory, platform, source_id)
    with session_factory() as s:
        assert _links(s) == [("/a.docx", "/b.docx", "curated", 1.0), ("/a.docx", "/b.docx", "text_link", 0.5),
                             ("/a.docx", "/page.aspx", "page_link", 0.8)]
        assert report["relations"] == 3
        assert [(n.item_key, n.kind, n.confidence) for n in neighbours(s, P, _item(s, "/a.docx").id)] == [
            ("/b.docx", "curated", 1.0), ("/page.aspx", "page_link", 0.8)]
        assert _item(s, "/a.docx").metadata_ == {"doc_id": "doc-a", "map": {
            "version": "v1", "prompt_version": report["prompt_version"], "section_path": "Quality > Policies"}}


def test_jira_parents_and_issue_links_become_relations(session_factory):
    platform = MapPlatform()
    facts = {"parent": "QA-1", "components": ["Backup"], "links": ["QA-3", "OTHER-9", "QA-2"]}
    source_id = _source(session_factory, platform, {"QA-1": {}, "QA-2": {"metadata_": facts}, "QA-3": {}}, "jira")
    _refresh(session_factory, platform, source_id)
    with session_factory() as s:
        assert _links(s) == [("QA-2", "QA-1", "parent", 1.0), ("QA-2", "QA-3", "issue_link", 0.9)]
        built = _item(s, "QA-2").metadata_["map"]
        assert (built["parent"], built["components"]) == ("QA-1", ["Backup"])


def test_the_confluence_page_tree_becomes_parent_relations(session_factory):
    platform = MapPlatform()
    source_id = _source(session_factory, platform, {"10": {}, "11": {"metadata_": {"parent_id": "10"}}}, "confluence")
    _refresh(session_factory, platform, source_id)
    with session_factory() as s:
        assert _links(s) == [("11", "10", "parent", 1.0)]
        assert _item(s, "11").metadata_["map"]["parent_id"] == "10"


# ------------------------------------------------------------------- refresh


def test_each_item_gets_topics_that_point_to_its_chunks_and_the_report_counts_them(session_factory):
    platform, llm = MapPlatform(), _llm()
    source_id = _source(session_factory, platform, {"a.txt": {}, "b.txt": {}})
    claim, report = _refresh(session_factory, platform, source_id, llm)
    assert report == {"state": "done", "items": 2, "relations": 0, "topics": 2, "items_refreshed": 2,
                      "items_failed": 0, "prompt_version": report["prompt_version"],
                      "topic_cost": {"model": "fake-default-model", "model_calls": 2, "tokens_in": 20,
                                     "tokens_out": 10}}
    with session_factory() as s:
        assert _topics(s, "a.txt") == ["About a.txt"]
        chunk = s.query(TopicChunk).order_by(TopicChunk.id).first()
        assert (chunk.chunk_id, chunk.page_number, chunk.section_number) == ("a.txt-1", 3, "2.1")
        assert {t.extracted_by_prompt_version for t in s.query(Topic)} == {report["prompt_version"]}
        assert all(t.embedding is None for t in s.query(Topic))
        assert _item(s, "a.txt").metadata_ == {"map": {"version": "v1", "prompt_version": report["prompt_version"]}}
        sync = s.get(SourceSync, claim.sync_id)
        assert (sync.map_state, sync.map_credential) == ("done", None)
        assert sync.report["map"] == report == s.get(Source, source_id).last_sync_report["map"]
        assert s.query(Community).count() == 0 and s.query(CommunityMember).count() == 0


def test_a_refresh_with_no_change_calls_neither_the_index_nor_the_model(session_factory):
    platform, llm = MapPlatform(), _llm()
    source_id = _source(session_factory, platform, {"a.txt": {}})
    _refresh(session_factory, platform, source_id)
    platform.calls.clear()
    _, report = _refresh(session_factory, platform, source_id, llm)
    assert llm.calls == [] and platform.calls == []
    assert (report["state"], report["topics"], report["items_refreshed"]) == ("done", 1, 0)
    assert report["topic_cost"] == {"model": None, "model_calls": 0, "tokens_in": 0, "tokens_out": 0}


def test_only_a_changed_item_is_read_again_and_its_topics_are_replaced(session_factory):
    platform = MapPlatform()
    source_id = _source(session_factory, platform, {"a.txt": {}, "b.txt": {}})
    _refresh(session_factory, platform, source_id)
    with session_factory() as s:
        _item(s, "b.txt").version = "v2"
        _item(s, "b.txt").name = "b second.txt"
        s.commit()
    platform.calls.clear()
    _, report = _refresh(session_factory, platform, source_id)
    assert platform.searched() == ["b.txt"] and report["items_refreshed"] == 1 and report["topics"] == 2
    with session_factory() as s:
        assert _topics(s, "b.txt") == ["About b second.txt"] and s.query(TopicChunk).count() == 2


def test_a_new_topic_prompt_computes_every_item_again(session_factory):
    platform, llm = MapPlatform(), _llm()
    source_id = _source(session_factory, platform, {"a.txt": {}, "b.txt": {}})
    _, first = _refresh(session_factory, platform, source_id)
    with session_factory() as s:
        set_setting(s, P, "prompt.topics", "Name the topics of this text.", 1)
        set_setting(s, P, "model.topics", "topic-model", 1)
        s.commit()
    _, report = _refresh(session_factory, platform, source_id, llm)
    assert len(llm.calls) == 2 and llm.calls[0][0]["content"] == "Name the topics of this text."
    assert report["prompt_version"] != first["prompt_version"] and report["topics"] == 2
    assert report["topic_cost"]["model"] == "topic-model"


def test_a_removed_item_loses_its_topics_and_links_and_is_read_again_when_it_returns(session_factory):
    platform = MapPlatform()
    source_id = _source(session_factory, platform, {"1": {}, "2": {"metadata_": {"parent_id": "1"}},
                                                    "3": {"metadata_": {"parent_id": "2"}}}, "confluence")
    _refresh(session_factory, platform, source_id)
    with session_factory() as s:
        _item(s, "2").removed_at = utcnow()
        s.commit()
    _, report = _refresh(session_factory, platform, source_id)
    with session_factory() as s:
        assert (report["items"], report["topics"], report["relations"]) == (2, 2, 0)
        assert _topics(s, "2") == [] and _links(s) == [] and s.query(TopicChunk).count() == 2
        assert _item(s, "2").metadata_ == {"parent_id": "1"}
        _item(s, "2").removed_at = None
        s.commit()
    _, report = _refresh(session_factory, platform, source_id)
    assert (report["items_refreshed"], report["topics"]) == (1, 3)


def test_an_item_that_fails_stays_unrefreshed_while_the_others_go_on(session_factory):
    platform = MapPlatform()
    platform.by_item["empty.txt"] = []
    platform.by_item["anonymous.txt"] = [{"page_content": "x", "metadata": {}, "score": 1.0}]
    platform.errors["down.txt"] = PlatformError("boom", kind="server")
    source_id = _source(session_factory, platform, {
        key: {} for key in ("bad.txt", "empty.txt", "anonymous.txt", "down.txt", "good.txt")})
    llm = _llm(lambda messages: "not json" if "bad.txt" in messages[1]["content"] else _answer(messages))
    _, report = _refresh(session_factory, platform, source_id, llm)
    assert (report["state"], report["items_refreshed"], report["items_failed"], report["topics"]) == ("done", 1, 4, 1)
    assert report["topic_cost"]["model_calls"] == 2
    with session_factory() as s:
        assert "map" not in _item(s, "bad.txt").metadata_ and "map" in _item(s, "good.txt").metadata_


@pytest.mark.parametrize("where, error, state, reason", [
    ("search", PlatformError("log in", kind="requires_authorization"), "waiting", "sign in"),
    ("search", CredentialExpired("gone"), "waiting", EXPIRED_SIGN_IN),
    ("model", CredentialExpired("gone"), "waiting", EXPIRED_SIGN_IN),
    ("toolkit", PlatformError("boom", kind="server"), "failed", "(server)"),
    ("toolkit", RuntimeError("secret-session-text"), "failed", "unexpectedly"),
])
def test_a_refresh_that_cannot_go_on_ends_with_a_reason_and_drops_the_sign_in(
        session_factory, caplog, where, error, state, reason):
    platform = MapPlatform()
    source_id = _source(session_factory, platform, {"a.txt": {}})
    if where == "search":
        platform.errors["a.txt"] = error
    if where == "toolkit":
        platform.fail_with, platform.fail_on = error, ("get_toolkit",)
    llm = _llm(fail_with=error) if where == "model" else _llm()
    claim, report = _refresh(session_factory, platform, source_id, llm)
    assert report["state"] == state and reason in report["reason"]
    assert "secret-session-text" not in caplog.text + json.dumps(report)
    with session_factory() as s:
        sync = s.get(SourceSync, claim.sync_id)
        assert (sync.map_state, sync.map_credential) == (state, None)
        assert s.get(Source, source_id).last_sync_report["map"]["state"] == state


@pytest.mark.parametrize("where, model_calls", [("model", 1), ("search", 0)])
def test_a_used_up_budget_stops_the_refresh_at_the_first_item_and_leaves_it_waiting(
        session_factory, where, model_calls):
    platform = MapPlatform()
    source_id = _source(session_factory, platform, {"a.txt": {}, "b.txt": {}})
    error = BudgetExceeded("secret-budget-text")
    if where == "search":
        platform.errors["a.txt"] = error
    llm = _llm(fail_with=error) if where == "model" else _llm()
    claim, report = _refresh(session_factory, platform, source_id, llm)
    assert (report["state"], report["reason"]) == ("waiting", "the model budget is used up")
    assert (len(llm.calls), report["topic_cost"]["model_calls"]) == (model_calls, model_calls)
    assert "b.txt" not in platform.searched()
    with session_factory() as s:
        sync = s.get(SourceSync, claim.sync_id)
        assert (sync.map_state, sync.map_credential) == ("waiting", None)
        assert s.get(Source, source_id).last_sync_report["map"] == report


def test_a_project_with_no_model_ends_the_refresh_as_failed(session_factory):
    platform = MapPlatform(llm_model=None)
    source_id = _source(session_factory, platform, {"a.txt": {}})
    _, report = _refresh(session_factory, platform, source_id)
    assert (report["state"], report["reason"]) == ("failed", NO_MODEL)


@pytest.mark.parametrize("value, chunks", [(0, 1), (-4, 1), (7, 7), (200, 200), (201, 200), (1000000000, 200)])
def test_the_chunk_setting_stays_between_one_and_its_ceiling(session_factory, value, chunks):
    platform = MapPlatform()
    source_id = _source(session_factory, platform, {"a.txt": {}})
    with session_factory() as s:
        set_setting(s, P, "map.chunks_per_item", value, 1)
        s.commit()
    _refresh(session_factory, platform, source_id)
    assert [c[1]["search_top"] for c in platform.calls if c[0] == "search_index"] == [chunks]


@pytest.mark.parametrize("value, topics", [(0, 1), (-4, 1), (7, 7), (50, 50), (51, 50), (1000000000, 50)])
def test_the_topic_setting_stays_between_one_and_its_ceiling(session_factory, value, topics):
    platform, llm = MapPlatform(), _llm()
    source_id = _source(session_factory, platform, {"a.txt": {}})
    with session_factory() as s:
        set_setting(s, P, "map.topics_per_item", value, 1)
        s.commit()
    _refresh(session_factory, platform, source_id, llm)
    assert len(llm.calls) == 1
    assert f"Return at most {topics} topics." in json.dumps(llm.calls[0], default=str)


def test_the_claim_is_renewed_after_each_item(session_factory):
    platform = MapPlatform()
    source_id = _source(session_factory, platform, {"a.txt": {}, "b.txt": {}, "c.txt": {}})
    seen = []

    def answer(messages):
        with session_factory() as s:
            seen.append(s.query(SourceSync).one().map_claimed_at)
        return _answer(messages)

    _refresh(session_factory, platform, source_id, _llm(answer))
    assert seen[0] < seen[1] < seen[2]


def test_an_item_the_database_refuses_ends_the_refresh_as_failed_and_drops_the_sign_in(session_factory, monkeypatch):
    platform = MapPlatform()
    source_id = _source(session_factory, platform, {"a.txt": {}})
    # A relation with no kind is refused when the item is committed, after the claim was renewed in that transaction.
    monkeypatch.setattr(knowledge_map, "build_relations", lambda item_id, *_: {(item_id, None): 1.0})
    claim, report = _refresh(session_factory, platform, source_id)
    assert report is not None and (report["state"], report["topics"], report["items_refreshed"]) == ("failed", 0, 0)
    with session_factory() as s:
        sync = s.get(SourceSync, claim.sync_id)
        assert (sync.map_state, sync.map_credential) == ("failed", None)


def test_an_item_that_got_another_version_while_it_was_read_is_not_written(session_factory):
    platform = MapPlatform()
    source_id = _source(session_factory, platform, {"a.txt": {}, "b.txt": {}})

    def answer(messages):
        if "a.txt" in messages[1]["content"]:
            with session_factory() as s:
                item = _item(s, "a.txt")
                item.version, item.metadata_ = "v2", {"doc_id": "new"}
                s.commit()
        return _answer(messages)

    _, report = _refresh(session_factory, platform, source_id, _llm(answer))
    # Counted as left out, so a later sync marks a refresh as due even when it changes nothing itself.
    assert (report["state"], report["items_refreshed"], report["items_failed"], report["topics"]) == ("done", 1, 1, 1)
    with session_factory() as s:
        assert _topics(s, "a.txt") == [] and _item(s, "a.txt").metadata_ == {"doc_id": "new"}


@pytest.mark.parametrize("opened", ["running", "finalising", "listing"])
def test_a_sync_that_opens_after_the_claim_leaves_the_refresh_skipped(session_factory, opened):
    platform, llm = MapPlatform(), _llm()
    source_id = _source(session_factory, platform, {"a.txt": {}})
    claim = _due(session_factory, source_id)
    with session_factory() as s:
        if opened == "listing":
            source = s.get(Source, source_id)
            source.sync_state, source.sync_lock_until = "indexing", utcnow() + dt.timedelta(minutes=5)
        else:
            s.add(SourceSync(project_id=P, source_id=source_id, trigger="manual", status=opened, started_at=utcnow()))
        s.commit()
    platform.calls.clear()
    report = refresh_source_map(session_factory, claim, platform, llm)
    assert (report["state"], report["reason"]) == ("skipped", "a newer sync of the source is running")
    assert platform.calls == [] and llm.calls == []
    with session_factory() as s:
        sync = s.get(SourceSync, claim.sync_id)
        assert (sync.map_state, sync.map_credential) == ("skipped", None)
        assert s.get(Source, source_id).last_sync_report["map"]["state"] == "skipped"


@pytest.mark.parametrize("later, state, refreshed", [
    ("this source", "skipped", 0), ("other source", "done", 1), ("before the claimed one", "done", 1),
])
def test_a_newer_sync_of_the_source_that_failed_leaves_the_refresh_skipped(session_factory, later, state, refreshed):
    platform = MapPlatform()
    source_id = _source(session_factory, platform, {"a.txt": {}})
    _refresh(session_factory, platform, source_id)
    other = _source(session_factory, platform, {})

    def fail_a_sync(s, of):
        s.add(SourceSync(project_id=P, source_id=of, trigger="manual", status="failed", started_at=utcnow()))
        s.flush()

    with session_factory() as s:
        # A sync writes the new version to the catalog when it starts, whether its index run ends well or not.
        _item(s, "a.txt").version = "v2"
        if later == "before the claimed one":
            fail_a_sync(s, source_id)
        s.add(SourceSync(project_id=P, source_id=source_id, trigger="manual", status="finished", started_at=utcnow(),
                         map_state="due", map_credential=b"sealed"))
        s.flush()
        if later != "before the claimed one":
            fail_a_sync(s, source_id if later == "this source" else other)
        s.commit()
        claim = claim_map_refresh(s)
        s.commit()
    platform.calls.clear()
    llm = _llm()
    report = refresh_source_map(session_factory, claim, platform, llm)
    assert (report["state"], report["items_refreshed"], len(llm.calls)) == (state, refreshed, refreshed)
    assert platform.searched() == ["a.txt"] * refreshed
    with session_factory() as s:
        assert _item(s, "a.txt").metadata_["map"]["version"] == ("v2" if refreshed else "v1")
        sync = s.get(SourceSync, claim.sync_id)
        assert (sync.map_state, sync.map_credential) == (state, None)
    assert report.get("reason") == (None if refreshed else "a newer sync of the source did not finish")


def test_the_removed_items_are_locked_in_the_order_of_their_ids(session_factory):
    platform = MapPlatform()
    gone = {"removed_at": utcnow()}
    source_id = _source(session_factory, platform, {"b.txt": gone, "a.txt": gone})
    statements = []
    with session_factory() as s:
        event.listen(s.get_bind(), "before_cursor_execute", lambda conn, cur, sql, *rest: statements.append(sql))
        knowledge_map._forget_removed_items(s, P, source_id)
    locked = [sql for sql in statements if "FROM catalog_item" in sql and "removed_at IS NOT NULL" in sql]
    assert len(locked) == 1 and "ORDER BY catalog_item.id" in locked[0]


def test_a_refresh_that_was_taken_over_writes_nothing(session_factory):
    platform = MapPlatform()
    source_id = _source(session_factory, platform, {"a.txt": {}})
    taken = utcnow() + dt.timedelta(minutes=30)

    def answer(messages):
        with session_factory() as s:
            s.query(SourceSync).one().map_claimed_at = taken
            s.commit()
        return _answer(messages)

    claim, report = _refresh(session_factory, platform, source_id, _llm(answer))
    assert report is None
    with session_factory() as s:
        assert s.query(Topic).count() == 0 and s.get(SourceSync, claim.sync_id).map_state == "running"
