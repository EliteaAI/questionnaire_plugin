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


def scripted_llm(answer_delay: float = 0.0, not_found_every: int = 0) -> FakeLlmClient:
    calls = {"answer": 0}

    def respond(messages):
        system = messages[0]["content"]
        user = messages[-1]["content"]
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


def fake_platform(xlsx: bytes | None = None, run_id: int = 1, project_id: int = 1) -> FakePlatformClient:
    hits = [SearchHit("The staff handbook is reviewed annually by the operations lead.",
                      {"name": "Handbook.pdf", "page": 2, "chunk_id": "c1", "id": "h1"}, 0.81),
            SearchHit("Supplier reviews happen quarterly.", {"name": "Operations.pdf", "page": 6, "chunk_id": "c7"}, 0.55)]
    platform = FakePlatformClient(search_results=hits,
                                  index_states={1: [IndexMeta(state="completed", indexed=1, total=1, indexed_chunks=9)]})
    if xlsx is not None:
        platform.ensure_bucket(project_id, f"questionnaire-{project_id}-runs")
        platform.upload_artifact(project_id, f"questionnaire-{project_id}-runs", f"runs/{run_id}/input/questionnaire.xlsx", xlsx)
    return platform


def services(answer_delay: float = 0.0, xlsx: bytes | None = None, **kw) -> FakeRunServices:
    return FakeRunServices(platform=fake_platform(xlsx, **kw), llm=scripted_llm(answer_delay))


def services_from_env() -> FakeRunServices:
    """Used by the test-only worker launcher (tests/integration/fake_worker.py)."""
    import os
    srv = services(answer_delay=float(os.environ.get("FAKE_ANSWER_DELAY", "0.3")))
    # the run in that test references toolkit 1 / index qsrc1 without going through sync
    srv.platform.create_toolkit(1, toolkit_type="artifact", name="questionnaire-src-1",
                                settings={"bucket": "questionnaire-1-src-1", "embedding_model": "x"})
    return srv
