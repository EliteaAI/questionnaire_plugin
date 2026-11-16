"""References are built from chunk metadata only: page and section (EL-7355)."""

from plugins.questionnaire_plugin.core.answering.engine import (
    MAX_DOCUMENT_FIELD_CHARS, MAX_SECTION_NUMBER_CHARS, MAX_SECTION_TITLE_CHARS, dedupe_hits, reference_from_hit)
from plugins.questionnaire_plugin.core.platform.client import SearchHit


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


def test_library_field_values_are_bounded_text():
    ref = _ref({"name": "a.pdf", "owner": "o" * 500, "document_id": 12, "approver": {"x": 1}, "category": []})
    assert len(ref["owner"]) == MAX_DOCUMENT_FIELD_CHARS
    assert not {"document_id", "approver", "category"} & set(ref)
