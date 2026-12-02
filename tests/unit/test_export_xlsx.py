import datetime as dt
import io

import openpyxl
import pytest

from plugins.questionnaire_plugin.core.db.models import Run, RunAnswer, RunQuestion
from plugins.questionnaire_plugin.core.export.xlsx import build_export, export_filename

NOW = dt.datetime(2026, 11, 9, 14, 5, tzinfo=dt.timezone.utc)
SOURCES = {"1": {"name": "Documents", "index_name": "pol", "item_count": 12, "decision": "accepted",
                 "synced_at": "2026-11-01", "role": "primary"}}


def _build(session_factory, partial=True):
    with session_factory() as s:
        run = Run(project_id=1, name="Acme RFP: Q4!", status="completed", language="hu",
                  settings_snapshot={"model": {"answering": "gpt-x"}, "search": {"cut_off": 0.4}},
                  cost={"amount": 1.5, "currency": "USD", "tokens_in": 10, "tokens_out": 5})
        s.add(run)
        s.flush()
        qs = [RunQuestion(project_id=1, run_id=run.id, ordinal=i, text_original=f"Question {i}", group="G",
                          location={"file": "a.xlsx", "row": i}, number_generated=(i == 4))
              for i in range(1, 5)]
        s.add_all(qs)
        s.flush()
        refs = [{"name": "Doc A", "page_number": 3, "section_number": "4.2", "section_title": "Access review",
                 "url": "https://x.test/a"},
                {"name": "Doc B", "page_number": 7, "section_number": "3.1"}]
        mk = lambda q, **kw: RunAnswer(project_id=1, run_id=run.id, run_question_id=q.id, created_at=NOW, **kw)
        answers = {
            qs[0].id: mk(qs[0], status="answered", answer_en="Yes", answer_local="Igen", references=refs),
            qs[1].id: mk(qs[1], status="not_found", not_found_reason="No evidence"),
            qs[2].id: mk(qs[2], status="error", error="boom", flags=["long_answer"]),
        }
        data = build_export(run, qs, answers, sources=SOURCES, exported_at=NOW, partial=partial)
        s.expunge_all()
        return run, data


def _rows(ws):
    return [[c.value for c in row] for row in ws.iter_rows()]


def test_workbook_layout(session_factory):
    run, data = _build(session_factory)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    assert wb.sheetnames == ["Answers", "Issues", "Summary", "Links"]
    answers = wb["Answers"]
    rows = _rows(answers)
    assert rows[0] == ["No.", "Group", "Question", "Context from file", "Answer (English)", "Answer (Hungarian)",
                       "References", "Status", "Flags", "Search step", "Location", "Note"]
    assert [r[7] for r in rows[1:]] == ["answered", "not_found", "error", "pending"]
    assert rows[1][6] == "Doc A · p. 3 · 4.2 Access review\nDoc B · p. 7 · 3.1"
    assert rows[1][5] == "Igen"
    assert rows[2][11] == "No evidence" and rows[3][11] == "boom" and rows[3][8] == "long_answer"
    assert rows[1][10] == "a.xlsx / 1"
    assert answers.freeze_panes == "A2" and answers.auto_filter.ref == "A1:L5"
    assert wb["Issues"].auto_filter.ref == "A1:G3"


def test_issues_summary_links(session_factory):
    run, data = _build(session_factory)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    issues = _rows(wb["Issues"])
    assert issues[0] == ["No.", "Group", "Question", "Status", "Flags", "Reason", "Search step"]
    assert [(r[0], r[3]) for r in issues[1:]] == [(2, "not_found"), (3, "error")]
    summary = dict(_rows(wb["Summary"])[1:])
    assert summary["Answered"] == 1 and summary["Not found"] == 1 and summary["Errors"] == 1
    assert summary["Pending"] == 1 and summary["Questions total"] == 4 and summary["Partial"] == "yes"
    assert summary["References total"] == 2 and summary["Generated numbers"] == 1
    assert summary["Model"] == "gpt-x" and summary["Search cut-off"] == 0.4 and summary["Tokens in"] == 10
    assert summary["Source: Documents"] == "12 items, synced 2026-11-01, accepted"
    links = wb["Links"]
    assert _rows(links)[0] == ["No.", "Reference", "Page", "Section", "Link"]
    assert [r[1:4] for r in _rows(links)[1:]] == [["Doc A", 3, "4.2 Access review"], ["Doc B", 7, "3.1"]]
    assert links["E2"].hyperlink.target == "https://x.test/a"
    assert links["E3"].hyperlink is None and links["E3"].value is None
    assert wb["Answers"]["G2"].hyperlink is None


def test_no_fills_and_filename(session_factory):
    run, data = _build(session_factory)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    for ws in wb:
        assert ws.freeze_panes == "A2"
        for coord in ("A1", "B2", "C2"):
            assert ws[coord].fill.fill_type is None
    assert wb["Answers"]["A1"].font.bold
    assert export_filename(run, NOW, True) == f"acme-rfp-q4-{run.id}-20261109-1405-partial.xlsx"
    assert export_filename(run, NOW, False).endswith("-20261109-1405.xlsx")


def test_untrusted_text_never_becomes_a_formula(session_factory):
    """Questionnaire text and model output starting with = + - @ are stored as text (formula injection)."""
    import io
    from openpyxl import load_workbook
    from plugins.questionnaire_plugin.core.db.models import Run, RunAnswer, RunQuestion
    from plugins.questionnaire_plugin.core.export.xlsx import build_export
    import datetime as dt
    with session_factory() as s:
        run = Run(project_id=1, name="inj", status="finished"); s.add(run); s.flush()
        q = RunQuestion(project_id=1, run_id=run.id, ordinal=1, client_number="=1+1", text_original='=WEBSERVICE("http://x")',
                        group="G", location={}); s.add(q); s.flush()
        a = RunAnswer(project_id=1, run_id=run.id, run_question_id=q.id, attempt=1, status="answered",
                      answer_en="+cmd|' /C calc'!A0", references=[{"name": "-a.pdf", "page_number": 1}],
                      created_at=dt.datetime.now(dt.timezone.utc))
        s.add(a); s.commit()
        data = build_export(run, [q], {q.id: a}, sources={}, exported_at=dt.datetime.now(dt.timezone.utc), partial=False)
    ws = load_workbook(io.BytesIO(data))["Answers"]
    row = [c for c in ws[2]]
    assert all(c.data_type != "f" for c in row)
    texts = [c.value for c in row if isinstance(c.value, str)]
    assert "'=WEBSERVICE(\"http://x\")" in texts and "'=1+1" in texts and "'+cmd|' /C calc'!A0" in texts


def test_only_http_links_become_hyperlinks():
    from plugins.questionnaire_plugin.core.export.xlsx import safe_link
    assert safe_link("https://example.sharepoint.com/sites/docs/a.pdf") and safe_link("http://host/x")
    for bad in ("javascript:alert(1)", "file:///etc/passwd", "data:text/html,x", "/relative/path", "https://", "", None, 3):
        assert not safe_link(bad)


def _suggestion_rows(session_factory, snapshot, language="en"):
    """Answers and Issues rows of a run with one answered and one suggested question (the suggested one is flagged)."""
    with session_factory() as s:
        run = Run(project_id=1, name="sug", status="finished", language=language, settings_snapshot=snapshot)
        s.add(run)
        s.flush()
        qs = [RunQuestion(project_id=1, run_id=run.id, ordinal=i, text_original=f"Question {i}", group="G", location={})
              for i in (1, 2)]
        s.add_all(qs)
        s.flush()
        answers = {
            qs[0].id: RunAnswer(project_id=1, run_id=run.id, run_question_id=qs[0].id, created_at=NOW, status="answered",
                                answer_en="Yes"),
            qs[1].id: RunAnswer(project_id=1, run_id=run.id, run_question_id=qs[1].id, created_at=NOW, status="suggested",
                                answer_en="Maybe eight.", answer_local="Talan nyolc.", not_found_reason="Only background text",
                                flags=["context_only"]),
        }
        data = build_export(run, qs, answers, sources={}, exported_at=NOW, partial=False)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    return _rows(wb["Answers"])[1:], _rows(wb["Issues"])[1:]


def test_suggestions_off_moves_the_text_to_the_note_column(session_factory):
    answers, issues = _suggestion_rows(session_factory, {"run.show_suggestions": False}, language="hu")
    assert answers[0][4] == "Yes" and answers[0][11] is None          # an answered question keeps its answer cell
    assert answers[1][4] is None and answers[1][5] is None
    assert answers[1][11] == "Only background text\nMaybe eight.\nTalan nyolc."
    assert issues[0][5] == "Only background text"                      # the Issues reason is not the suggestion


@pytest.mark.parametrize("snapshot", [{"run.show_suggestions": True}, {}, {"run.show_suggestions": None}, {"run": {"show_suggestions": True}}],
                         ids=["on", "missing", "none", "nested-on"])
def test_suggestions_on_or_unknown_keep_the_answer_cell(session_factory, snapshot):
    answers, _ = _suggestion_rows(session_factory, snapshot, language="hu")
    assert answers[1][4] == "Maybe eight." and answers[1][5] == "Talan nyolc." and answers[1][11] == "Only background text"


def test_suggestions_off_in_a_nested_snapshot_also_hides_them(session_factory):
    answers, _ = _suggestion_rows(session_factory, {"run": {"show_suggestions": False}})
    assert answers[1][4] is None and answers[1][11] == "Only background text\nMaybe eight."


def test_reference_without_section_has_an_empty_section_cell(session_factory):
    from plugins.questionnaire_plugin.core.export.xlsx import section_label
    assert section_label({"section_number": "4.2", "section_title": "Access review"}) == "4.2 Access review"
    assert section_label({"section_title": "Overview"}) == "Overview"
    assert section_label({"section_number": None, "section_title": " "}) == ""
