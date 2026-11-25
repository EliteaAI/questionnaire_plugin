"""Scripted platform and model for pipeline tests (unit and real-PostgreSQL).

The fake LLM answers by looking at the system prompt: extraction windows get one
question per ``E=`` cell, understanding gets one query per question, answering cites
evidence 1 for every question, the language vote says ``en``. ``answer_delay`` slows the
answer call so a worker can be killed mid-batch.
"""

from __future__ import annotations

import io
import json
import re
import time
from typing import Callable

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn
from openpyxl import Workbook

from plugins.questionnaire_plugin.core.pipeline.runtime import FakeRunServices
from plugins.questionnaire_plugin.core.platform.client import IndexMeta, SearchHit
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.platform.llm import FakeLlmClient

_ROW_RE = re.compile(r"^\[(?P<sheet>[^!\]]+)!(?P<row>\d+)\] (?P<cells>.*)$", re.M)
_QID_RE = re.compile(r"Question id (\d+)")


def sample_questionnaire_workbook(rows_per_sheet: int = 5, sheets=("Vendor", "Site")) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    for sheet in sheets:
        ws = wb.create_sheet(sheet)
        ws.append([None, None, "7/2024 MK", "1/2025 SZTFH", "Elementary requirement", "Evaluation"])
        ws.append([f"1. {sheet} section"])
        ws.append(["Requirement text: the organisation shall ..."])
        ws.merge_cells(start_row=3, start_column=1, end_row=3 + rows_per_sheet, end_column=1)
        for i in range(rows_per_sheet):
            ws.append(["Basic", None, "1.1.", f"K01.00{i}_{sheet}", f"question {i} of {sheet}: is the handbook reviewed?", "Completed"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def add_numbering(document, num_id: int, levels: tuple[tuple[str, str], ...], style_id: str | None = None,
                  abstract_id: int | None = None, start_overrides: dict[int, int] | None = None) -> None:
    """Add one list definition to the numbering part of a Word document.

    ``numId`` and the abstract list id are both ``num_id`` unless ``abstract_id`` points the ``numId`` at
    another abstract list; an abstract list that exists already is reused, so two ``numId`` values can
    share one. ``levels`` holds (numFmt, lvlText) per level and ``style_id`` ties level 0 to a paragraph
    style (both ignored for an abstract list that exists). ``start_overrides`` maps a level to its
    ``startOverride`` on this ``numId``."""
    root = document.part.numbering_part.element
    abstract_id = num_id if abstract_id is None else abstract_id
    known = {a.get(qn("w:abstractNumId")) for a in root.findall(qn("w:abstractNum"))}
    if str(abstract_id) not in known:
        lvls = "".join(
            f'<w:lvl w:ilvl="{i}"><w:start w:val="1"/><w:numFmt w:val="{fmt}"/>'
            + (f'<w:pStyle w:val="{style_id}"/>' if style_id and i == 0 else "")
            + f'<w:lvlText w:val="{text}"/></w:lvl>'
            for i, (fmt, text) in enumerate(levels))
        abstract = parse_xml(f'<w:abstractNum {nsdecls("w")} w:abstractNumId="{abstract_id}">'
                             f'<w:multiLevelType w:val="multilevel"/>{lvls}</w:abstractNum>')
        first_num = root.find(qn("w:num"))
        if first_num is None:
            root.append(abstract)
        else:
            first_num.addprevious(abstract)          # the schema lists every abstractNum before the first num
    overrides = "".join(f'<w:lvlOverride w:ilvl="{ilvl}"><w:startOverride w:val="{value}"/></w:lvlOverride>'
                        for ilvl, value in (start_overrides or {}).items())
    root.append(parse_xml(f'<w:num {nsdecls("w")} w:numId="{num_id}"><w:abstractNumId w:val="{abstract_id}"/>'
                          f'{overrides}</w:num>'))


def number_paragraph(paragraph, num_id: int, ilvl: int = 0):
    num_pr = paragraph._p.get_or_add_pPr().get_or_add_numPr()
    num_pr.get_or_add_ilvl().val = ilvl
    num_pr.get_or_add_numId().val = num_id
    return paragraph


def set_vertical_merge(table, column: int, first_row: int, last_row: int) -> None:
    """Merge the cells of one table column over the rows ``first_row``..``last_row`` by writing ``w:vMerge``.

    Writes the marks directly: ``Table.cell().merge()`` resolves every cell by walking up the rows, which is too
    slow to build a table of thousands of rows. ``column`` is the index of the ``w:tc`` in each row, so it equals
    the grid column while no cell has a ``gridSpan``."""
    rows = table._tbl.tr_lst
    for row in range(first_row, last_row + 1):
        rows[row].tc_lst[column].get_or_add_tcPr().vMerge_val = "restart" if row == first_row else "continue"


# (number, text) of every question of sample_questionnaire_document(), in the order the loader returns them
SAMPLE_DOCUMENT_QUESTIONS = [
    ("1.", "Is there an information security policy?"),
    ("2.", "Who approves the policy?"),
    ("2.1.", "Is the approval recorded?"),
    ("A-04", "Is access reviewed every quarter?"),
    ("Q12)", "Are leavers removed within a day?"),
    ("1.2", "Is multi-factor authentication used?"),
    ("T-1", "Is data encrypted at rest?"),
    ("T-2", "Is data encrypted in transit?"),
]


def sample_questionnaire_document() -> bytes:
    """A .docx with a title, headings, an instruction paragraph, an automatic two-level list, three
    typed numbers, a bullet and one table with a number column (the rules of the Word loader, not the
    layout of a real client file)."""
    doc = Document()
    add_numbering(doc, 90, (("decimal", "%1."), ("decimal", "%1.%2.")))
    add_numbering(doc, 91, (("bullet", "-"),))
    doc.add_paragraph("Supplier security questionnaire", style="Title")
    doc.add_paragraph("Instructions", style="Heading 1")
    doc.add_paragraph("Answer every question and name the evidence you used.")
    doc.add_paragraph("Governance", style="Heading 1")
    for text, ilvl in ((SAMPLE_DOCUMENT_QUESTIONS[0][1], 0), (SAMPLE_DOCUMENT_QUESTIONS[1][1], 0),
                       (SAMPLE_DOCUMENT_QUESTIONS[2][1], 1)):
        number_paragraph(doc.add_paragraph(text), 90, ilvl)
    doc.add_paragraph("Access control", style="Heading 1")
    for number, text in SAMPLE_DOCUMENT_QUESTIONS[3:6]:
        doc.add_paragraph(f"{number} {text}")
    number_paragraph(doc.add_paragraph("Keep the evidence in one folder."), 91)
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text, table.rows[0].cells[1].text = "No.", "Question"
    for number, text in SAMPLE_DOCUMENT_QUESTIONS[6:]:
        cells = table.add_row().cells
        cells[0].text, cells[1].text = number, text
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def scripted_llm(answer_delay: float = 0.0, not_found_every: int = 0,
                 word_number_reply: Callable[[str], str] | None = None) -> FakeLlmClient:
    """``word_number_reply`` maps the number of a Word row (column A) to the ``client_number`` the model
    answers; the default echoes it."""
    calls = {"answer": 0}

    def respond(messages):
        system = messages[0]["content"]
        user = messages[-1]["content"]
        if "Word document" in system:                        # extraction window over a Word document
            items = []
            for m in _ROW_RE.finditer(user):
                cells = dict(part.split("=", 1) for part in m.group("cells").split(" | ") if "=" in part)
                if "A" in cells and "B" in cells:
                    header = m.group("sheet").startswith("Table") and int(m.group("row")) == 1
                    number = word_number_reply(cells["A"]) if word_number_reply else cells["A"]
                    items.append({"row": int(m.group("row")), "client_number": number, "text": cells["B"],
                                  "group": m.group("sheet"), "file_context": "section",
                                  "is_question": not header, "confidence": 0.9})
            return json.dumps({"questions": items})
        if "spreadsheet row" in system:                      # extraction window
            items = []
            for m in _ROW_RE.finditer(user):
                cells = dict(part.split("=", 1) for part in m.group("cells").split(" | ") if "=" in part)
                if "E" in cells and cells.get("D") and cells["D"] != "1/2025 SZTFH":
                    items.append({"row": int(m.group("row")), "client_number": cells["D"], "text": cells["E"],
                                  "group": m.group("sheet"), "file_context": "section", "is_question": True, "confidence": 0.9})
            return json.dumps({"questions": items})
        if "identify the language" in system:
            return json.dumps({"language": "en", "votes": {"en": 5}})
        if '{"items"' in system:                                  # understanding (engine appends the JSON shape)
            ids = [int(i) for i in _QID_RE.findall(user)]
            return json.dumps({"items": [{"question_id": i, "queries": [f"handbook review q{i}"]} for i in ids]})
        if "Evidence:" in user:                                  # answering
            calls["answer"] += 1
            if answer_delay:
                time.sleep(answer_delay)
            ids = [int(i) for i in _QID_RE.findall(user)]
            answers = []
            for i in ids:
                if not_found_every and i % not_found_every == 0:
                    answers.append({"question_id": i, "status": "not_found", "answer_en": None, "evidence": [],
                                    "not_found_reason": "nothing in the evidence"})
                else:
                    answers.append({"question_id": i, "status": "answered", "answer_en": f"Answer {i}: reviewed annually.",
                                    "evidence": [1], "not_found_reason": None})
            return json.dumps({"answers": answers})
        if "grading an answer" in system:
            return json.dumps({"score": 2, "reason": "same"})
        return "{}"

    return FakeLlmClient(respond)


def fake_platform(xlsx: bytes | None = None, run_id: int = 1, project_id: int = 1,
                  docx: bytes | None = None) -> FakePlatformClient:
    hits = [SearchHit("The staff handbook is reviewed annually by the operations lead.",
                      {"name": "Handbook.pdf", "page": 2, "chunk_id": "c1", "id": "h1"}, 0.81),
            SearchHit("Supplier reviews happen quarterly.", {"name": "Operations.pdf", "page": 6, "chunk_id": "c7"}, 0.55)]
    platform = FakePlatformClient(search_results=hits,
                                  index_states={1: [IndexMeta(state="completed", indexed=1, total=1, indexed_chunks=9)]})
    for data, extension in ((xlsx, "xlsx"), (docx, "docx")):
        if data is not None:
            platform.ensure_bucket(project_id, f"questionnaire-{project_id}-runs")
            platform.upload_artifact(project_id, f"questionnaire-{project_id}-runs",
                                     f"runs/{run_id}/input/questionnaire.{extension}", data)
    return platform


def services(answer_delay: float = 0.0, xlsx: bytes | None = None,
             word_number_reply: Callable[[str], str] | None = None, **kw) -> FakeRunServices:
    return FakeRunServices(platform=fake_platform(xlsx, **kw), llm=scripted_llm(answer_delay, word_number_reply=word_number_reply))


def services_from_env() -> FakeRunServices:
    """Used by the test-only worker launcher (tests/integration/fake_worker.py)."""
    import os
    srv = services(answer_delay=float(os.environ.get("FAKE_ANSWER_DELAY", "0.3")))
    # the run in that test references toolkit 1 / index qsrc1 without going through sync
    srv.platform.create_toolkit(1, toolkit_type="artifact", name="questionnaire-src-1",
                                settings={"bucket": "questionnaire-1-src-1", "embedding_model": "x"})
    return srv
