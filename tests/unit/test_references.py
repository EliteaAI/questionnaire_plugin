"""References are built from chunk metadata, plus the listed name of a Jira issue."""

import pytest

from plugins.questionnaire_plugin.core.answering.engine import (
    MAX_DOCUMENT_FIELD_CHARS, MAX_SECTION_NUMBER_CHARS, MAX_SECTION_TITLE_CHARS, dedupe_hits, reference_from_hit)
from plugins.questionnaire_plugin.core.db.base import utcnow
from plugins.questionnaire_plugin.core.db.models import CatalogItem, Run, RunAnswer, RunQuestion, Source
from plugins.questionnaire_plugin.core.pipeline.answering import AnsweringStage
from plugins.questionnaire_plugin.core.pipeline.stages import LeaseHandle, RunContext
from plugins.questionnaire_plugin.core.platform.client import SearchHit
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.runs.leasing import claim_run
from plugins.questionnaire_plugin.tests.fakes import services


def _ref(meta):
    return reference_from_hit(SearchHit("text", meta, 0.8), 1).reference()


def test_section_and_page_come_from_the_loader_metadata():
    ref = _ref({"name": "a/Handbook.pdf", "page": 6, "page_number": 7, "section_number": "4.2",
                "section_title": "Access review", "chunk_id": 3})
    assert (ref["name"], ref["page_number"], ref["section_number"], ref["section_title"]) == \
        ("Handbook.pdf", 7, "4.2", "Access review")


def test_old_index_without_sections_keeps_working():
    ref = _ref({"name": "Handbook.pdf", "page": 6})
    assert ref["page_number"] == 7 and ref["section_number"] is None and ref["section_title"] is None


def test_section_values_are_bounded_single_line_text():
    ref = _ref({"name": "x.pdf", "section_number": "9" * 500, "section_title": "Line one\n" + "t" * 500})
    assert len(ref["section_number"]) == MAX_SECTION_NUMBER_CHARS
    assert ref["section_title"].startswith("Line one t") and len(ref["section_title"]) == MAX_SECTION_TITLE_CHARS
    for bad in ({"x": 1}, ["a"], True, 4.1, 3, "", "   "):
        assert _ref({"name": "x.pdf", "section_title": bad})["section_title"] is None


def test_word_chunks_without_pages_still_carry_their_section():
    ref = _ref({"name": "Guide.docx", "section_number": "2.1", "section_title": "Access review"})
    assert ref["page_number"] is None and ref["section_title"] == "Access review"


def test_dedupe_keeps_distinct_chunks_of_one_page():
    hits = [(SearchHit("a", {"name": "x.pdf", "page_number": 1, "chunk_id": 1, "section_title": "A"}, 0.9), None),
            (SearchHit("b", {"name": "x.pdf", "page_number": 1, "chunk_id": 2, "section_title": "B"}, 0.8), None)]
    assert [e.section_title for e in dedupe_hits(hits)] == ["A", "B"]


def test_library_fields_and_link_reach_the_reference():
    """SharePoint library mode (EL-7352) stores these on every chunk of a file."""
    ref = _ref({"Name": "Travel Rules.pdf", "file_name": "Travel Rules.pdf", "page": 0,
                "web_url": "https://tenant.example/sites/handbook/Lib/Travel%20Rules.pdf",
                "document_id": "HB-001", "owner": "Head of Unit", "approver": "Board",
                "approval_date": "2026-01-15T00:00:00Z", "category": ["People", "Remote"],
                "area": "Operations", "metadata_status": "ok"})
    assert ref["name"] == "Travel Rules.pdf" and ref["page_number"] == 1
    assert ref["url"] == "https://tenant.example/sites/handbook/Lib/Travel%20Rules.pdf"
    assert (ref["document_id"], ref["owner"], ref["approver"], ref["approval_date"], ref["category"]) == \
        ("HB-001", "Head of Unit", "Board", "2026-01-15T00:00:00Z", "People, Remote")
    assert "area" not in ref and "metadata_status" not in ref


def test_files_without_library_fields_keep_the_old_reference_shape():
    ref = _ref({"name": "Handbook.pdf", "page": 6})
    assert ref["url"] is None
    assert not {"document_id", "owner", "approver", "approval_date", "category"} & set(ref)


def test_only_absolute_web_links_are_kept():
    for bad in ("javascript:alert(1)", "file:///etc/passwd", "/sites/x/a.pdf", "https://", "data:text/html,x",
                "https://x.test/a\r\nb", 5, ["https://x.test"], "https://x.test/" + "a" * 3000):
        assert _ref({"name": "a.pdf", "web_url": bad})["url"] is None


PAGE_URL = "https://x.test/wiki/spaces/K/pages/123/Access+review"
ISSUE_URL = "https://x.test/browse/K-1"


def _page(**extra):
    """Chunk metadata of a Confluence page as the search returns it."""
    return {"title": "Access review", "id": "123", "source": PAGE_URL, "chunk_id": 1, **extra}


def _issue(**extra):
    """Chunk metadata of a Jira issue as the search returns it: ``source`` is the chunker's temporary file."""
    return {"id": "10001", "issue_key": "K-1", "source": "/work/tmpab12.md", "type": "jira_issue", "chunk_id": 1,
            "source_info": {"type": "jira", "location": "K-1", "url": ISSUE_URL, "id": "10001"}, **extra}


def test_a_confluence_page_is_named_by_its_title_and_linked():
    ref = _ref(_page())
    assert (ref["name"], ref["url"]) == ("Access review", PAGE_URL)
    server = "https://x.test/pages/viewpage.action?pageId=123"
    ref = _ref(_page(source=server, title="  Zugriffsprüfung CI/CD  "))
    assert (ref["name"], ref["url"]) == ("Zugriffsprüfung CI/CD", server)


def test_a_page_without_a_usable_title_keeps_the_address_tail_as_its_name():
    for title in (None, "", "   ", 7, ["Access review"]):
        ref = _ref(_page(title=title))
        assert (ref["name"], ref["url"]) == ("Access+review", PAGE_URL)


def test_a_file_name_and_a_library_link_win_over_title_and_source():
    for key in ("name", "file_name"):
        ref = _ref(_page(**{key: "a/Handbook.pdf"}))
        assert (ref["name"], ref["url"]) == ("Handbook.pdf", PAGE_URL)
    assert _ref(_page(web_url="https://x.test/lib/a.pdf"))["url"] == "https://x.test/lib/a.pdf"


def test_a_source_that_is_no_web_address_gives_no_link_and_no_title_name():
    for source in ("javascript:alert(1)", "docs/a.md", "https://[x.test/a", "https://x.test/" + "a" * 3000):
        ref = _ref(_page(source=source))
        assert ref["url"] is None and ref["name"] == source.rsplit("/", 1)[-1]


def test_a_jira_issue_is_named_by_its_key_and_linked():
    ref = _ref(_issue())
    assert (ref["name"], ref["url"]) == ("K-1", ISSUE_URL)
    ref = _ref({"id": "10001", "issue_key": "K-1", "source": ISSUE_URL, "chunk_id": 1})
    assert (ref["name"], ref["url"]) == ("K-1", ISSUE_URL)


def test_a_jira_issue_without_a_usable_search_link_has_none():
    for info in (None, "x", [ISSUE_URL], {}, {"url": None}, {"url": "javascript:alert(1)"}):
        ref = _ref(_issue(source_info=info))
        assert (ref["name"], ref["url"]) == ("K-1", None)


def test_an_unusable_issue_key_keeps_the_old_name_and_gives_no_search_link():
    for key in (None, "", "   ", 7, ["K-1"]):
        ref = _ref(_issue(issue_key=key))
        assert (ref["name"], ref["url"]) == ("tmpab12.md", None)


def test_the_search_link_of_other_sources_is_not_used():
    assert _ref({"name": "a.pdf", "source_info": {"url": "https://x.test/a.pdf"}})["url"] is None


def test_dedupe_keeps_two_pages_with_one_title_apart():
    hits = [(SearchHit("a", _page(), 0.9), "one"),
            (SearchHit("b", _page(id="456", source="https://x.test/wiki/spaces/L/pages/456/Access+review"), 0.8), "one"),
            (SearchHit("a", _page(), 0.7), "two")]
    assert [e.text for e in dedupe_hits(hits)] == ["a", "b"]


def test_dedupe_keeps_the_text_comments_and_attachments_of_one_issue_apart():
    hits = [(SearchHit("issue", _issue(), 0.9), "one"),
            (SearchHit("comment", _issue(id="20001", type="comment"), 0.8), "one"),
            (SearchHit("file", _issue(id="attach_30001", type="attachment"), 0.7), "one"),
            (SearchHit("issue", _issue(source="/work/tmpcd34.md"), 0.6), "two")]
    assert [e.text for e in dedupe_hits(hits)] == ["issue", "comment", "file"]


def test_a_jira_issue_shows_the_listed_key_and_title():
    names = {"7": {"K-1": "K-1: Zugriffsprüfung CI/CD"}}
    hit = SearchHit("text", _issue(), 0.8)
    ref = reference_from_hit(hit, 1, "Tracker", names, "7").reference()
    assert (ref["name"], ref["url"]) == ("K-1: Zugriffsprüfung CI/CD", ISSUE_URL)
    assert [e.name for e in dedupe_hits([(hit, "Tracker", "7")], names)] == ["K-1: Zugriffsprüfung CI/CD"]


def test_a_listed_issue_name_applies_only_to_a_chunk_of_that_issue_without_a_file_name():
    names = {"7": {"K-1": "K-1: Access review"}}
    metas = [_issue(issue_key="K-2"), _issue(file_name="log.txt"), _page(), {"name": "a.pdf"}]
    shown = [reference_from_hit(SearchHit("text", meta, 0.8), 1, None, names, "7").name for meta in metas]
    assert shown == ["K-2", "log.txt", "Access review", "a.pdf"]


def test_a_jira_hit_takes_only_the_title_listed_by_its_own_source():
    names = {"7": {"K-1": "K-1: Access review"}, "8": {"K-1": "K-1: Payroll"}}
    other_site = {"url": "https://y.test/browse/K-1"}
    hits = [(SearchHit("a", _issue(), 0.9), "Tracker", "7"),
            (SearchHit("b", _issue(source_info=other_site), 0.8), "Tracker", "8"),
            (SearchHit("c", _issue(chunk_id=2), 0.7), "Tracker", "9"),
            (SearchHit("d", _issue(chunk_id=3), 0.6), "Tracker")]
    assert [e.name for e in dedupe_hits(hits, names)] == ["K-1: Access review", "K-1: Payroll", "K-1", "K-1"]


def _jira_source(session, name, items, project_id=1):
    source = Source(project_id=project_id, name=name, type="jira", scope={}, status="ok", toolkit_id=1,
                    last_sync_at=utcnow())
    session.add(source)
    session.flush()
    source.index_name = f"qsrc{source.id}"
    for key, listed_name, removed_at in items:
        session.add(CatalogItem(project_id=project_id, source_id=source.id, item_key=key, kind="issue",
                                name=listed_name, removed_at=removed_at, metadata_={}))
    return source


def _answer_reference_name(session_factory, run_sources, hit_from=None):
    """Run the answering stage over a search hit of the issue K-1 and return the name the answer refers to."""
    return _answer_references(session_factory, run_sources, hit_from)[0]["name"]


def _answer_references(session_factory, run_sources, hit_from=None):
    """Run the answering stage over a search hit of the issue K-1 and return the references of the answer.

    Every index returns the hit, or only the index of the run source at position ``hit_from``."""
    srv = services()
    srv.platform.create_toolkit(1, toolkit_type="jira", name="questionnaire-src-1", settings={})
    srv.platform.search_results = [SearchHit("text", _issue(), 0.9)]
    with session_factory() as s:
        sources = run_sources(s)
        run = Run(project_id=1, name="jira", status=lifecycle.QUEUED, source_ids=[x.id for x in sources],
                  worker_credential=b"fake", language="en",
                  sources_snapshot={str(x.id): {"name": x.name, "toolkit_id": 1, "index_name": x.index_name}
                                    for x in sources})
        if hit_from is not None:
            found, hit_index = srv.platform.search_results, sources[hit_from].index_name
            srv.platform.search_index = lambda project_id, *, index_name, **kwargs: (
                found if index_name == hit_index else [])
        s.add(run)
        s.flush()
        s.add(RunQuestion(project_id=1, run_id=run.id, ordinal=1, client_number="1", text_original="reviews?",
                          location={}))
        s.commit()
        run_id = run.id
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    ctx = RunContext(run_id=run_id, project_id=1, session_factory=session_factory, lease=LeaseHandle("w1"),
                     services=srv)
    AnsweringStage().execute(ctx)
    with session_factory() as s:
        return s.query(RunAnswer).filter_by(run_id=run_id).one().references


def test_an_answer_reference_takes_the_issue_title_from_the_synced_list_of_the_run(session_factory):
    def sources(s):
        _jira_source(s, "Unused", [("K-1", "K-1: not a source of this run", None)])
        return [_jira_source(s, "Tracker", [("K-1", "K-1: Access review", None)])]

    assert _answer_reference_name(session_factory, sources) == "K-1: Access review"


def test_an_issue_removed_from_the_list_is_not_cited(session_factory):
    def sources(s):
        return [_jira_source(s, "Tracker", [("K-1", "K-1: removed", utcnow())])]

    assert _answer_references(session_factory, sources) == []


def test_a_list_entry_of_another_project_names_no_reference(session_factory):
    def sources(s):
        source = _jira_source(s, "Tracker", [])
        s.add(CatalogItem(project_id=2, source_id=source.id, item_key="K-1", kind="issue",
                          name="K-1: other project", metadata_={}))
        return [source]

    assert _answer_reference_name(session_factory, sources) == "K-1"


@pytest.mark.parametrize(("second_title", "hit_from", "shown"), [
    ("K-1: Payroll", 0, "K-1: Access review"),
    ("K-1: Payroll", 1, "K-1: Payroll"),
    (None, 1, "K-1"),
], ids=["first-source", "second-source", "not-listed-by-its-source"])
def test_an_answer_reference_takes_the_title_of_the_source_that_found_it(session_factory, second_title, hit_from,
                                                                         shown):
    def sources(s):
        second = [("K-1", second_title, None)] if second_title else []
        return [_jira_source(s, "Tracker", [("K-1", "K-1: Access review", None)]),
                _jira_source(s, "Tracker", second)]

    assert _answer_reference_name(session_factory, sources, hit_from) == shown


def test_library_field_values_are_bounded_text():
    ref = _ref({"name": "a.pdf", "owner": "o" * 500, "document_id": 12, "approver": {"x": 1}, "category": []})
    assert len(ref["owner"]) == MAX_DOCUMENT_FIELD_CHARS
    assert not {"document_id", "approver", "category"} & set(ref)
