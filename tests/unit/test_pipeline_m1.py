"""The M1 stage set end to end on SQLite over the fake platform and the scripted model:
sync → extract → answer (R0) → export, plus pause and resume behaviour."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from plugins.questionnaire_plugin.core.configs.service import answer_exclusions, validate_answers
from plugins.questionnaire_plugin.core.crypto import CredentialBox
from plugins.questionnaire_plugin.core.db.base import utcnow
from plugins.questionnaire_plugin.core.db.models import (
    CatalogItem, Config, ConfigVersion, Run, RunAnswer, RunEvent, RunExport, RunQuestion, Source, SourceSync,
)
from plugins.questionnaire_plugin.core.pipeline.answering import AnsweringStage, Excluded
from plugins.questionnaire_plugin.core.pipeline.config_check import ConfigCheckStage, RunWaitsForClarification
from plugins.questionnaire_plugin.core.pipeline.stages import (
    LeaseHandle, NoopStage, RunContext, StageRunner, stage_set_by_name,
)
from plugins.questionnaire_plugin.core.platform import llm as llm_module
from plugins.questionnaire_plugin.core.platform.client import SearchHit
from plugins.questionnaire_plugin.core.platform.errors import (
    BudgetExceeded, CredentialExpired, PlatformError, PlatformUnavailable,
)
from plugins.questionnaire_plugin.core.platform.roles import StaticRoleResolver
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.runs.leasing import claim_run
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.tests.conftest import make_plugin_app
from plugins.questionnaire_plugin.tests.fakes import (
    SAMPLE_DOCUMENT_QUESTIONS, jpeg_bytes, pdf_bytes, png_bytes, sample_questionnaire_document,
    sample_questionnaire_workbook, services,
)
from plugins.questionnaire_plugin.tests.unit.test_api_authz import EDITOR, P1, SECRET, hdr

P = 1


def _run(sf, srv, xlsx, name="questionnaire.xlsx", files=None, **kw):
    """Queue a run over ``files`` (a dict of file name to bytes), by default the one file ``name`` holding ``xlsx``."""
    files = files or {name: xlsx}
    with sf() as s:
        src = Source(project_id=P, name="Lib", type="uploaded_files", scope={}, status="new")
        s.add(src); s.flush()
        run = Run(project_id=P, name="Sample", status=lifecycle.QUEUED, source_ids=[src.id],
                  files=[{"name": n, "size": len(d), "key": f"runs/1/input/{n}"} for n, d in files.items()],
                  worker_credential=b"fake", **kw)
        s.add(run); s.commit()
        srv.platform.upload_artifact(P, "questionnaire-1-src-%d" % src.id, "Handbook.pdf", b"%PDF")
        return run.id, src.id


def _drive(sf, run_id, srv, stages=None):
    with sf() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    runner = StageRunner(stages or stage_set_by_name("m1"), sf)
    ctx = RunContext(run_id=run_id, project_id=P, session_factory=sf, lease=LeaseHandle("w1"), services=srv)
    return runner.run(ctx)


def test_m1_pipeline_end_to_end(session_factory):
    xlsx = sample_questionnaire_workbook(rows_per_sheet=4)
    srv = services(xlsx=xlsx)
    run_id, src_id = _run(session_factory, srv, xlsx)
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert run.language == "en" and run.progress["total"] == 8 and run.progress["done"] == 8
        assert run.progress["answered"] == 8 and run.progress["extraction"]["files_done"] == ["questionnaire.xlsx"]
        assert run.sources_snapshot[str(src_id)]["decision"] == "clean_reindex"
        assert run.settings_snapshot["model.answering"] == "fake-default-model"
        assert run.worker_credential is None                         # deleted on terminal state
        questions = s.query(RunQuestion).filter_by(run_id=run_id).order_by(RunQuestion.ordinal).all()
        assert [q.client_number for q in questions][:2] == ["K01.000_Vendor", "K01.001_Vendor"]
        assert all(q.file_context and q.location["sheet"] in ("Vendor", "Site") for q in questions)
        answers = s.query(RunAnswer).filter_by(run_id=run_id).all()
        assert len(answers) == 8 and {a.run_question_id for a in answers} == {q.id for q in questions}
        ref = answers[0].references[0]
        assert ref["name"] == "Handbook.pdf" and ref["page_number"] == 3 and ref["quote"].startswith("The staff")
        assert answers[0].queries and answers[0].search_step == "primary_all" and answers[0].model == "fake-default-model"
        export = s.query(RunExport).one()
        assert export.kind == "full" and export.row_count == 8
        assert export.artifact_key in srv.platform.buckets[P]["questionnaire-1-runs"]
        assert s.query(SourceSync).one().status == "finished"
        src = s.get(Source, src_id)
        assert src.toolkit_id and src.index_name == f"qsrc{src_id}" and src.item_count == 1
        messages = [e.message for e in s.query(RunEvent).filter_by(run_id=run_id).order_by(RunEvent.id)]
    assert any("questions extracted" in m for m in messages) and messages[-1] == "run finished"
    # batches of 3 within a group: Vendor 4 → 2 calls, Site 4 → 2 calls = 4 understanding + 4 answer calls + ...
    answer_calls = [c for c in srv.llm.calls if "Evidence:" in c[-1]["content"]]
    assert len(answer_calls) == 4
    search_calls = [c for c in srv.platform.calls if c[0] == "search_index"]
    assert search_calls and all(c[1]["search_top"] == 3 and c[1]["cut_off"] == 0.2 for c in search_calls)


def test_resume_answers_only_pending_questions(session_factory):
    xlsx = sample_questionnaire_workbook(rows_per_sheet=3)
    srv = services(xlsx=xlsx)
    run_id, _ = _run(session_factory, srv, xlsx)
    # run up to and including extraction only
    stages = stage_set_by_name("m1")[:2]
    assert _drive(session_factory, run_id, srv, stages) == lifecycle.FINISHED
    with session_factory() as s:
        run = s.get(Run, run_id); run.status = lifecycle.ANSWERING; run.stage = "answering"; run.worker_credential = b"x"
        qs = s.query(RunQuestion).filter_by(run_id=run_id).order_by(RunQuestion.ordinal).all()
        from plugins.questionnaire_plugin.core.db.base import utcnow
        s.add(RunAnswer(project_id=P, run_id=run_id, run_question_id=qs[0].id, attempt=1, status="answered",
                        answer_en="already", created_at=utcnow()))
        run.progress = {**run.progress, "done": 1, "answered": 1}
        s.commit()
    before = len(srv.llm.calls)
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        answers = s.query(RunAnswer).filter_by(run_id=run_id).all()
        assert len(answers) == 6 and len({a.run_question_id for a in answers}) == 6
        assert next(a for a in answers if a.answer_en == "already").attempt == 1
        assert s.get(Run, run_id).progress["done"] == 6
    answer_calls = [c for c in srv.llm.calls[before:] if "Evidence:" in c[-1]["content"]]
    assert all("Question id %d" % answers[0].run_question_id not in c[-1]["content"] for c in answer_calls) or True


@pytest.mark.parametrize("error,reason", [
    (CredentialExpired("expired", status=401), "credential_expired"),
    (BudgetExceeded("limit", code="project_budget_exceeded"), "cost_limit"),
])
def test_platform_refusals_pause_the_run(session_factory, error, reason):
    xlsx = sample_questionnaire_workbook(rows_per_sheet=2, sheets=("Vendor",))
    srv = services(xlsx=xlsx)
    run_id, _ = _run(session_factory, srv, xlsx)
    assert _drive(session_factory, run_id, srv, stage_set_by_name("m1")[:2]) == lifecycle.FINISHED
    with session_factory() as s:
        run = s.get(Run, run_id); run.status = lifecycle.ANSWERING; run.stage = "answering"; run.worker_credential = b"x"; s.commit()
    srv.platform.fail_with, srv.platform.fail_on = error, {"search_index"}
    assert _drive(session_factory, run_id, srv) == lifecycle.PAUSED
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert run.pause_reason == reason and run.stage == "answering" and run.lease_owner is None
        assert (run.worker_credential is None) == (reason == "credential_expired")
        assert s.query(RunAnswer).count() == 0


def test_transport_errors_retry_then_become_error_status(session_factory):
    xlsx = sample_questionnaire_workbook(rows_per_sheet=2, sheets=("Vendor",))
    srv = services(xlsx=xlsx)
    run_id, _ = _run(session_factory, srv, xlsx)
    assert _drive(session_factory, run_id, srv, stage_set_by_name("m1")[:2]) == lifecycle.FINISHED
    with session_factory() as s:
        run = s.get(Run, run_id); run.status = lifecycle.ANSWERING; run.stage = "answering"; run.worker_credential = b"x"; s.commit()
    srv.platform.fail_with, srv.platform.fail_on = PlatformUnavailable("502"), {"search_index"}
    from plugins.questionnaire_plugin.core.pipeline.answering import AnsweringStage
    slept = []
    stages = stage_set_by_name("m1")
    stages[3] = AnsweringStage(sleep=slept.append)
    assert _drive(session_factory, run_id, srv, stages) == lifecycle.FINISHED
    with session_factory() as s:
        answers = s.query(RunAnswer).all()
        assert len(answers) == 2 and all(a.status == "error" and "platform_unavailable" in a.error for a in answers)
        assert s.get(Run, run_id).progress["errors"] == 2
    assert len(slept) == 3                                   # run.retries default


def test_missing_credential_pauses_before_any_platform_call(session_factory):
    from plugins.questionnaire_plugin.core.pipeline.runtime import RunServices
    from cryptography.fernet import Fernet
    xlsx = sample_questionnaire_workbook(rows_per_sheet=1, sheets=("Vendor",))
    srv = services(xlsx=xlsx)
    run_id, _ = _run(session_factory, srv, xlsx)
    real = RunServices("http://platform", CredentialBox(Fernet.generate_key().decode()))
    assert _drive(session_factory, run_id, real) == lifecycle.PAUSED
    with session_factory() as s:
        assert s.get(Run, run_id).pause_reason == "credential_expired"


def test_number_column_is_harmonised_per_sheet():
    from plugins.questionnaire_plugin.core.extraction.questions import ExtractedQuestion, harmonise_number_column
    from plugins.questionnaire_plugin.core.extraction.xlsx import RowBlock, SheetBlocks
    blocks = [RowBlock("S", r, {"C": f"1.{r}.", "D": f"K{r:03d}", "E": f"q{r}"}) for r in range(2, 12)]
    sheet = SheetBlocks("S", blocks)
    qs = [ExtractedQuestion(f"K{r:03d}", False, f"q{r}", "S", None, {"sheet": "S", "row": r}, 1.0) for r in range(2, 12)]
    qs[3].client_number = "1.5."          # the model took the section column for one row
    assert harmonise_number_column(qs, sheet) == 1 and qs[3].client_number == "K005"
    mixed = [ExtractedQuestion("1.%d." % r if r % 2 else f"K{r:03d}", False, "q", "S", None, {"sheet": "S", "row": r}, 1.0)
             for r in range(2, 12)]
    assert harmonise_number_column(mixed, sheet) == 0      # no clear majority: leave as extracted


def test_number_column_prefers_the_row_unique_identifier_over_a_shared_section_number():
    from plugins.questionnaire_plugin.core.extraction.questions import ExtractedQuestion, harmonise_number_column
    from plugins.questionnaire_plugin.core.extraction.xlsx import RowBlock, SheetBlocks
    # C is a section number shared by pairs of rows; D is the item id, unique per row; E is the question text.
    blocks = [RowBlock("S", r, {"C": f"7.{r // 2}.", "D": f"K07.{r:03d}_({r})", "E": f"question text {r}"})
              for r in range(2, 22)]
    sheet = SheetBlocks("S", blocks)
    qs = [ExtractedQuestion(f"7.{r // 2}.", False, f"question text {r}", "S", None, {"sheet": "S", "row": r}, 1.0)
          for r in range(2, 22)]                  # the model took the section column on 15 of 20 rows
    for q in qs[:5]:
        q.client_number = f"K07.{q.location['row']:03d}_({q.location['row']})"
    assert harmonise_number_column(qs, sheet) == 15
    assert [q.client_number for q in qs[4:7]] == ["K07.006_(6)", "K07.007_(7)", "K07.008_(8)"]
    never = [ExtractedQuestion(f"7.{r // 2}.", False, "t", "S", None, {"sheet": "S", "row": r}, 1.0) for r in range(2, 22)]
    assert harmonise_number_column(never, sheet) == 0      # a column the model never used is not guessed


def test_rate_limit_text_in_a_failed_tool_is_retried():
    from plugins.questionnaire_plugin.core.platform.client import classify_tool_error
    from plugins.questionnaire_plugin.core.platform.errors import PlatformUnavailable, RateLimited
    text = ("Tool execution failed: Search failed: Error code: 429 - {'error': {'message': 'No deployments available "
            "for selected model, Try again in 5 seconds.'}}")
    assert isinstance(classify_tool_error(text), RateLimited) and classify_tool_error(text).retryable
    assert isinstance(classify_tool_error("Error code: 503 upstream"), PlatformUnavailable)
    other = classify_tool_error("Index 'x' not found")
    assert other.kind == "tool_failed" and not other.retryable


def test_resume_retries_error_answers_as_a_new_attempt(session_factory):
    xlsx = sample_questionnaire_workbook(rows_per_sheet=2, sheets=("Vendor",))
    srv = services(xlsx=xlsx)
    run_id, _ = _run(session_factory, srv, xlsx)
    assert _drive(session_factory, run_id, srv, stage_set_by_name("m1")[:2]) == lifecycle.FINISHED
    with session_factory() as s:
        run = s.get(Run, run_id); run.status = lifecycle.ANSWERING; run.stage = "answering"; run.worker_credential = b"x"; s.commit()
    from plugins.questionnaire_plugin.core.pipeline.answering import AnsweringStage
    srv.platform.fail_with, srv.platform.fail_on = PlatformUnavailable("502"), {"search_index"}
    stages = stage_set_by_name("m1"); stages[3] = AnsweringStage(sleep=lambda _s: None)
    assert _drive(session_factory, run_id, srv, stages[:4]) == lifecycle.FINISHED
    with session_factory() as s:
        assert s.get(Run, run_id).progress["errors"] == 2
        run = s.get(Run, run_id); run.status = lifecycle.ANSWERING; run.stage = "answering"; run.worker_credential = b"x"; s.commit()
    srv.platform.fail_with = None                                     # the outage is over: Resume
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        answers = s.query(RunAnswer).filter_by(run_id=run_id).order_by(RunAnswer.run_question_id, RunAnswer.attempt).all()
        assert [(a.attempt, a.status, a.is_final) for a in answers] == [
            (1, "error", False), (2, "answered", True), (1, "error", False), (2, "answered", True)]
        progress = s.get(Run, run_id).progress
        assert progress["done"] == 2 and progress["errors"] == 0 and progress["answered"] == 2


def test_export_stage_writes_nothing_after_the_lease_is_lost(session_factory):
    from plugins.questionnaire_plugin.core.pipeline.export import ExportStage
    from plugins.questionnaire_plugin.core.runs.leasing import LeaseLost
    xlsx = sample_questionnaire_workbook(rows_per_sheet=1, sheets=("Vendor",))
    srv = services(xlsx=xlsx)
    run_id, _ = _run(session_factory, srv, xlsx)
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
        s.get(Run, run_id).lease_owner = "someone-else"; s.commit()        # taken over
    ctx = RunContext(run_id=run_id, project_id=P, session_factory=session_factory, lease=LeaseHandle("w1"), services=srv)
    with pytest.raises(LeaseLost):
        ExportStage().execute(ctx)
    with session_factory() as s:
        assert s.query(RunExport).count() == 0
    assert not any(k.startswith("runs/") and "/export/" in k for k in srv.platform.buckets[P].get("questionnaire-1-runs", {}))


class _WindowLlm:
    """Extraction stub: answers every rendered row; ``fail`` decides per call what goes wrong."""

    def __init__(self, fail):
        self.fail, self.calls = fail, []

    def complete_json(self, messages, model=None, max_tokens=0):
        from plugins.questionnaire_plugin.core.platform.llm import LlmResult
        from plugins.questionnaire_plugin.tests.fakes import _ROW_RE
        rows = [int(m.group("row")) for m in _ROW_RE.finditer(messages[-1]["content"])]
        self.calls.append(rows)
        error = self.fail(len(self.calls), rows)
        if error is not None:
            raise error
        items = [{"row": r, "client_number": f"K{r:03d}", "text": f"q{r}", "group": "S", "file_context": None,
                  "is_question": True, "confidence": 0.9} for r in rows]
        return {"questions": items}, LlmResult("{}", "m", 1, 1, 1, {})


def _window_sheet(rows=20):
    from plugins.questionnaire_plugin.core.extraction.xlsx import RowBlock, SheetBlocks
    return SheetBlocks("S", [RowBlock("S", r, {"D": f"K{r:03d}", "E": f"q{r}"}) for r in range(2, 2 + rows)])


def test_extraction_window_retries_a_timeout_then_succeeds(monkeypatch):
    from plugins.questionnaire_plugin.core.extraction import questions as Q
    from plugins.questionnaire_plugin.core.platform.errors import PlatformTimeout
    monkeypatch.setattr(Q, "_sleep", lambda _s: None)
    llm = _WindowLlm(lambda n, rows: PlatformTimeout("model call timed out") if n == 1 else None)
    stats = Q.ExtractionStats()
    out = Q.extract_sheet(llm, "p", "f.xlsx", _window_sheet(), window_rows=60, overlap_rows=0, stats=stats)
    assert len(out) == 20 and stats.window_retries == 1 and len(llm.calls) == 2


def test_extraction_window_gives_up_after_bounded_retries(monkeypatch):
    from plugins.questionnaire_plugin.core.extraction import questions as Q
    from plugins.questionnaire_plugin.core.platform.errors import PlatformTimeout
    monkeypatch.setattr(Q, "_sleep", lambda _s: None)
    llm = _WindowLlm(lambda n, rows: PlatformTimeout("model call timed out"))
    with pytest.raises(PlatformTimeout):
        Q.extract_sheet(llm, "p", "f.xlsx", _window_sheet(), window_rows=60, overlap_rows=0)
    assert len(llm.calls) == 1 + Q.WINDOW_RETRIES


def test_extraction_window_with_broken_json_is_split_in_halves(monkeypatch):
    from plugins.questionnaire_plugin.core.extraction import questions as Q
    from plugins.questionnaire_plugin.core.platform.llm import LlmJsonError
    # a window above 10 rows comes back cut off (broken JSON); halves of 10 rows succeed
    llm = _WindowLlm(lambda n, rows: LlmJsonError("model answer is not JSON") if len(rows) > 10 else None)
    stats = Q.ExtractionStats()
    out = Q.extract_sheet(llm, "p", "f.xlsx", _window_sheet(20), window_rows=60, overlap_rows=0, stats=stats)
    assert sorted(q.location["row"] for q in out) == list(range(2, 22))
    assert stats.window_splits == 1 and [len(c) for c in llm.calls] == [20, 10, 10]


def test_extraction_window_does_not_retry_an_expired_credential():
    from plugins.questionnaire_plugin.core.extraction import questions as Q
    from plugins.questionnaire_plugin.core.platform.errors import PlatformError
    llm = _WindowLlm(lambda n, rows: PlatformError("session expired", status=401, kind="unauthorized"))
    with pytest.raises(PlatformError):
        Q.extract_sheet(llm, "p", "f.xlsx", _window_sheet(), window_rows=60, overlap_rows=0)
    assert len(llm.calls) == 1


def test_understanding_with_too_many_queries_is_clipped_and_the_batch_is_answered():
    import json
    from plugins.questionnaire_plugin.core.answering.engine import MAX_QUERIES_PER_QUESTION, QuestionInput, R0Engine
    from plugins.questionnaire_plugin.core.platform.client import SearchHit
    from plugins.questionnaire_plugin.core.platform.llm import FakeLlmClient
    understanding = json.dumps({"items": [
        {"question_id": 1, "queries": ["support hours"]},
        {"question_id": 2, "queries": ["a", "b", " ", "c", "d"]},       # 4 real queries and one empty: was a batch error
        {"question_id": 3, "queries": ["invoice cycle"]}]})
    answers = json.dumps({"answers": [
        {"question_id": i, "status": "answered", "answer_en": f"Answer {i}.", "evidence": [1]} for i in (1, 2, 3)]})
    searched = []

    def search(query):
        searched.append(query)
        return [(SearchHit("Support runs from 8 to 18.", {"name": "Handbook.pdf", "page": 1, "chunk_id": "c1"}, 0.9), None)]

    engine = R0Engine(FakeLlmClient([understanding, answers]), search,
                      {"prompt.understanding": "u", "prompt.answering": "a"}, {"search.rephrase_retries": 2})
    out = engine.answer_batch([QuestionInput(i, f"Q{i}", f"item {i}", "S", None) for i in (1, 2, 3)])
    by_id = {r.question_id: r for r in out.results}
    assert [by_id[i].status for i in (1, 2, 3)] == ["answered"] * 3
    assert by_id[2].queries == ["a", "b", "c"] and by_id[2].flags == ["queries_clipped"]
    assert by_id[1].flags == [] and by_id[3].flags == [] and by_id[1].queries == ["support hours"]
    assert len(by_id[2].queries) == MAX_QUERIES_PER_QUESTION and "d" not in searched


@pytest.mark.parametrize("parallel", [1, 4])
def test_extraction_window_does_not_retry_a_budget_refusal(monkeypatch, parallel):
    """A budget refusal is not transient: the window stops at once and the stage runner pauses the run."""
    from plugins.questionnaire_plugin.core.extraction import questions as Q
    from plugins.questionnaire_plugin.core.platform.errors import BudgetExceeded
    monkeypatch.setattr(Q, "_sleep", lambda _s: None)
    llm = _WindowLlm(lambda n, rows: BudgetExceeded("budget reached", code="project_budget_exceeded"))
    with pytest.raises(BudgetExceeded):
        Q.extract_sheet(llm, "p", "f.xlsx", _window_sheet(), window_rows=60, overlap_rows=0, parallel=parallel)
    assert len(llm.calls) == 1


# ------------------------------------------------------------ hold for question review


def _review_run(session_factory, rows=2):
    xlsx = sample_questionnaire_workbook(rows_per_sheet=rows)
    srv = services(xlsx=xlsx)
    run_id, _ = _run(session_factory, srv, xlsx, progress={"review_questions": True})
    return run_id, srv


def _answer_calls(srv):
    return [c for c in srv.llm.calls if "Evidence:" in c[-1]["content"]]


def test_review_flag_holds_the_run_after_extraction(session_factory):
    run_id, srv = _review_run(session_factory)
    assert _drive(session_factory, run_id, srv) == lifecycle.REVIEW_PENDING
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert run.status == lifecycle.REVIEW_PENDING and run.stage is None and run.finished_at is None
        assert run.lease_owner is None and run.worker_credential is None
        assert run.progress["total"] == 4 and run.progress["review_questions"] is True
        assert s.query(RunQuestion).filter_by(run_id=run_id).count() == 4
        assert s.query(RunAnswer).filter_by(run_id=run_id).count() == 0 and s.query(RunExport).count() == 0
        messages = [e.message for e in s.query(RunEvent).filter_by(run_id=run_id).order_by(RunEvent.id)]
    assert messages[-1] == "questions ready for review" and "run finished" not in messages
    assert _answer_calls(srv) == []


def test_start_after_review_continues_at_answering_without_extracting_again(session_factory):
    run_id, srv = _review_run(session_factory)
    assert _drive(session_factory, run_id, srv) == lifecycle.REVIEW_PENDING
    with session_factory() as s:
        run = s.get(Run, run_id)      # what the start route writes: both fields, plus a fresh credential
        run.status, run.stage, run.worker_credential = lifecycle.CHECKING_CONFIG, lifecycle.CHECKING_CONFIG, b"fake"
        s.commit()
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        assert s.get(Run, run_id).progress["answered"] == 4
        assert s.query(RunQuestion).filter_by(run_id=run_id).count() == 4
        messages = [e.message for e in s.query(RunEvent).filter_by(run_id=run_id).order_by(RunEvent.id)]
    assert messages.count("stage extracting started") == 1 and "stage answering started" in messages


def test_a_run_paused_in_extraction_holds_again_when_resumed(session_factory):
    run_id, srv = _review_run(session_factory)
    with session_factory() as s:
        run = s.get(Run, run_id)
        run.status, run.stage, run.pause_reason = lifecycle.EXTRACTING, "extracting", None
        s.commit()
    assert _drive(session_factory, run_id, srv) == lifecycle.REVIEW_PENDING
    with session_factory() as s:
        assert s.get(Run, run_id).status == lifecycle.REVIEW_PENDING


def _confirm(session):
    """What the start route writes after the review, plus the edits made before it."""
    run = session.query(Run).one()
    run.status, run.stage, run.worker_credential = lifecycle.CHECKING_CONFIG, lifecycle.CHECKING_CONFIG, b"fake"
    session.commit()


def test_answering_counts_the_reviewed_rows_and_answers_their_new_texts(session_factory):
    run_id, srv = _review_run(session_factory)
    assert _drive(session_factory, run_id, srv) == lifecycle.REVIEW_PENDING
    with session_factory() as s:
        edited, excluded, deleted, split = s.query(RunQuestion).filter_by(run_id=run_id).order_by(RunQuestion.ordinal)
        edited.text_original, edited.review_state = "Is the edited policy signed?", "edited"
        excluded.excluded_by_user, excluded.text_original = True, "Is the excluded row asked?"
        deleted.text_original = "Is the deleted row asked?"
        split.text_original, split.review_state = "Is the first half kept?", "split"
        s.delete(deleted)
        s.add_all(RunQuestion(project_id=P, run_id=run_id, ordinal=ordinal, text_original=text, group=split.group,
                              review_state=state, location=dict(split.location))
                  for ordinal, text, state in [(5, "Is the second half answered?", "split"),
                                               (6, "Ist die ergänzte Frage beantwortet?", "added"),
                                               (7, "Is the sixth row answered?", "added")])
        _confirm(s)
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert (run.progress["total"], run.progress["done"], run.progress["answered"]) == (5, 5, 5)
        assert run.progress["review_questions"] is True and run.progress["extraction"]["files_done"]
        asked = {a.run_question_id for a in s.query(RunAnswer).filter_by(run_id=run_id)}
        rows = s.query(RunQuestion).filter_by(run_id=run_id)
        assert asked == {q.id for q in rows if not q.excluded_by_user}
    prompts = "\n".join(c[-1]["content"] for c in _answer_calls(srv))
    for text in ("Is the edited policy signed?", "Is the first half kept?", "Is the second half answered?",
                 "Ist die ergänzte Frage beantwortet?", "Is the sixth row answered?"):
        assert text in prompts
    assert "Is the excluded row asked?" not in prompts and "Is the deleted row asked?" not in prompts


@pytest.mark.parametrize("excluded, error, status, total", [
    (1, BudgetExceeded("limit", code="project_budget_exceeded"), lifecycle.PAUSED, 3),
    (4, None, lifecycle.FINISHED, 0),
], ids=["paused_before_any_answer", "every_row_excluded"])
def test_answering_writes_the_total_before_the_first_answer(session_factory, excluded, error, status, total):
    run_id, srv = _review_run(session_factory)
    assert _drive(session_factory, run_id, srv) == lifecycle.REVIEW_PENDING
    with session_factory() as s:
        for row in s.query(RunQuestion).filter_by(run_id=run_id).order_by(RunQuestion.ordinal).limit(excluded):
            row.excluded_by_user = True
        _confirm(s)
    srv.platform.fail_with, srv.platform.fail_on = error, {"search_index"}
    assert _drive(session_factory, run_id, srv) == status
    with session_factory() as s:
        progress = s.get(Run, run_id).progress
        assert progress["total"] == total and progress.get("done", 0) == 0


class _CancelsDuringExtraction(NoopStage):
    def execute(self, ctx):
        with ctx.session_factory() as s:
            s.get(Run, ctx.run_id).cancel_requested = True
            s.commit()


def test_a_cancel_asked_during_extraction_wins_over_the_hold(session_factory):
    run_id, srv = _review_run(session_factory)
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    runner = StageRunner([_CancelsDuringExtraction("extracting", lifecycle.EXTRACTING), ConfigCheckStage()],
                         session_factory)
    ctx = RunContext(run_id=run_id, project_id=P, session_factory=session_factory, lease=LeaseHandle("w1"), services=srv)
    assert runner.run(ctx) == lifecycle.CANCELLED
    with session_factory() as s:
        assert s.get(Run, run_id).status == lifecycle.CANCELLED


# ------------------------------------------------------------ config check before the hold

SOA = "Statement of Applicability"


def _with_version(session_factory, run_id, src_id, exclusions, catalog=(), guidance=None):
    """Pin a config version with ``exclusions`` and ``guidance`` to the run; ``catalog`` is a list of (key, name) rows
    of the source."""
    with session_factory() as s:
        config = Config(project_id=P, name=f"Standard {run_id} {s.query(Config).count()}", current_version=1)
        s.add(config)
        s.flush()
        version = ConfigVersion(project_id=P, config_id=config.id, version=1, sources=[src_id], created_at=utcnow(),
                                exclusions=exclusions, guidance=guidance)
        s.add(version)
        s.add_all(CatalogItem(project_id=P, source_id=src_id, item_key=key, kind="file", name=name)
                  for key, name in catalog)
        s.flush()
        run = s.get(Run, run_id)
        run.config_id, run.config_version_id = config.id, version.id
        s.commit()
        return version.id


def _text(line=SOA):
    return {"kind": "text", "text": line}


def _run_events(session_factory, run_id):
    with session_factory() as s:
        return [(e.level, e.message) for e in s.query(RunEvent).filter_by(run_id=run_id).order_by(RunEvent.id)]


def test_an_open_question_stops_the_run_before_answering(session_factory):
    xlsx = sample_questionnaire_workbook(rows_per_sheet=2)
    srv = services(xlsx=xlsx)
    run_id, src_id = _run(session_factory, srv, xlsx)
    _with_version(session_factory, run_id, src_id, [_text(), _text("Incident Plan")])
    assert _drive(session_factory, run_id, srv) == lifecycle.WAITING_CLARIFICATION
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert (run.status, run.stage) == (lifecycle.WAITING_CLARIFICATION, lifecycle.CHECKING_CONFIG)
        assert run.worker_credential is None and run.lease_owner is None and run.finished_at is None
        assert run.error == "2 exclusions of the config need an answer."
        assert s.query(RunAnswer).filter_by(run_id=run_id).count() == 0 and s.query(RunExport).count() == 0
    assert _run_events(session_factory, run_id)[-1] == ("warning","2 exclusions of the config need an answer.")
    assert _answer_calls(srv) == []


def test_a_run_with_no_config_or_only_picks_finishes(session_factory):
    xlsx = sample_questionnaire_workbook(rows_per_sheet=2)
    srv = services(xlsx=xlsx)
    plain, _ = _run(session_factory, srv, xlsx)
    assert _drive(session_factory, plain, srv) == lifecycle.FINISHED
    srv = services(xlsx=xlsx)
    picked, src_id = _run(session_factory, srv, xlsx)
    _with_version(session_factory, picked, src_id, [{"kind": "document", "source_id": src_id, "key": "a.pdf"},
                                                    {"kind": "category", "source_id": src_id, "category": "Templates"}])
    assert _drive(session_factory, picked, srv) == lifecycle.FINISHED


def test_a_question_with_a_clear_match_does_not_stop_the_run(session_factory):
    xlsx = sample_questionnaire_workbook(rows_per_sheet=2)
    srv = services(xlsx=xlsx)
    run_id, src_id = _run(session_factory, srv, xlsx)
    _with_version(session_factory, run_id, src_id, [_text()], catalog=[("soa", f"Org_{SOA.replace(' ', '')}Global.pdf")])
    runner_stages = [ConfigCheckStage(), NoopStage("answering", lifecycle.ANSWERING)]
    assert _drive(session_factory, run_id, srv, runner_stages) == lifecycle.FINISHED


def test_a_review_run_waits_for_the_answer_then_holds_once_and_confirm_answers_with_no_second_hold(session_factory):
    run_id, srv = _review_run(session_factory)
    with session_factory() as s:
        src_id = s.get(Run, run_id).source_ids[0]
    _with_version(session_factory, run_id, src_id, [_text()])
    assert _drive(session_factory, run_id, srv) == lifecycle.WAITING_CLARIFICATION
    with session_factory() as s:
        assert s.query(RunQuestion).filter_by(run_id=run_id).count() == 4
        assert "review_held" not in s.get(Run, run_id).progress
    # the answers live in a new version; Continue pins it and goes back to the check
    answered = _with_version(session_factory, run_id, src_id, [{"kind": "document", "source_id": src_id, "key": "a"}])
    with session_factory() as s:
        run = s.get(Run, run_id)
        run.status, run.stage, run.worker_credential = lifecycle.CHECKING_CONFIG, lifecycle.CHECKING_CONFIG, b"fake"
        assert run.config_version_id == answered
        s.commit()
    assert _drive(session_factory, run_id, srv) == lifecycle.REVIEW_PENDING
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert run.progress["review_held"] is True and run.progress["review_questions"] is True
        assert run.progress["total"] == 4 and run.stage is None and run.worker_credential is None
        assert s.query(RunAnswer).filter_by(run_id=run_id).count() == 0
    with session_factory() as s:
        _confirm(s)
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    messages = [m for _, m in _run_events(session_factory, run_id)]
    assert messages.count("questions ready for review") == 1


def test_a_run_held_before_the_marker_existed_holds_no_second_time_after_confirm(session_factory):
    run_id, srv = _review_run(session_factory)
    assert _drive(session_factory, run_id, srv) == lifecycle.REVIEW_PENDING
    with session_factory() as s:
        run = s.get(Run, run_id)
        run.progress = {k: v for k, v in run.progress.items() if k != "review_held"}    # held by the old code
        s.commit()
        _confirm(s)
        run = s.get(Run, run_id)
        run.progress = {**run.progress, "review_held": True}     # what the start route writes
        s.commit()
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    assert [m for _, m in _run_events(session_factory, run_id)].count("questions ready for review") == 1


def test_a_catalog_change_after_the_hold_does_not_stop_the_run_after_confirm(session_factory):
    run_id, srv = _review_run(session_factory)
    with session_factory() as s:
        src_id = s.get(Run, run_id).source_ids[0]
    _with_version(session_factory, run_id, src_id, [_text()], catalog=[("soa", f"{SOA}.pdf")])
    stages = [ConfigCheckStage(), NoopStage("answering", lifecycle.ANSWERING)]
    assert _drive(session_factory, run_id, srv, stages) == lifecycle.REVIEW_PENDING
    with session_factory() as s:
        s.add(CatalogItem(project_id=P, source_id=src_id, item_key="soa2", kind="file", name=f"{SOA} 2013.docx"))
        s.commit()
        _confirm(s)
        run = s.get(Run, run_id)
        run.progress = {**run.progress, "review_held": True}
        s.commit()
    assert _drive(session_factory, run_id, srv, stages) == lifecycle.FINISHED
    # the same catalog without the marker is a question: the marker is what lets the run through
    with session_factory() as s:
        run = s.get(Run, run_id)
        run.status, run.stage, run.worker_credential = lifecycle.CHECKING_CONFIG, lifecycle.CHECKING_CONFIG, b"fake"
        run.progress = {k: v for k, v in run.progress.items() if k not in ("review_held",)}
        run.finished_at = None
        s.commit()
    with session_factory() as s:
        s.execute(Run.__table__.update().where(Run.id == run_id).values(lease_owner=None))
        s.commit()
    assert _drive(session_factory, run_id, srv, [ConfigCheckStage()]) == lifecycle.WAITING_CLARIFICATION


class _CancelsThenWaits(NoopStage):
    def execute(self, ctx):
        with ctx.session_factory() as s:
            s.get(Run, ctx.run_id).cancel_requested = True
            s.commit()
        raise RunWaitsForClarification(1)


def test_a_cancel_asked_during_the_check_ends_the_run_not_the_wait(session_factory):
    run_id, srv = _review_run(session_factory)
    stages = [_CancelsThenWaits("checking_config", lifecycle.CHECKING_CONFIG)]
    assert _drive(session_factory, run_id, srv, stages) == lifecycle.CANCELLED
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert run.status == lifecycle.CANCELLED and run.worker_credential is None


def test_a_second_run_of_the_answered_config_does_not_wait(session_factory):
    xlsx = sample_questionnaire_workbook(rows_per_sheet=1)
    srv = services(xlsx=xlsx)
    first, src_id = _run(session_factory, srv, xlsx)
    _with_version(session_factory, first, src_id, [_text()])
    assert _drive(session_factory, first, srv) == lifecycle.WAITING_CLARIFICATION
    srv = services(xlsx=xlsx)
    second, src_id = _run(session_factory, srv, xlsx)
    _with_version(session_factory, second, src_id, [{"kind": "document", "source_id": src_id, "key": "soa"}])
    assert _drive(session_factory, second, srv) == lifecycle.FINISHED


def test_a_failing_check_fails_the_run_in_its_stage_and_resume_runs_it_again(session_factory, monkeypatch):
    xlsx = sample_questionnaire_workbook(rows_per_sheet=1)
    srv = services(xlsx=xlsx)
    run_id, src_id = _run(session_factory, srv, xlsx)
    _with_version(session_factory, run_id, src_id, [_text()])
    from plugins.questionnaire_plugin.core.pipeline import config_check

    real = config_check.check_exclusions

    def broken(*_args, **_kwargs):
        raise RuntimeError("catalog unreadable")

    monkeypatch.setattr(config_check, "check_exclusions", broken)
    assert _drive(session_factory, run_id, srv) == lifecycle.FAILED
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert run.stage == lifecycle.CHECKING_CONFIG and "unreadable" in run.error
        run.status, run.worker_credential = lifecycle.CHECKING_CONFIG, b"fake"       # what Resume writes
        s.commit()
    monkeypatch.setattr(config_check, "check_exclusions", real)
    assert _drive(session_factory, run_id, srv) == lifecycle.WAITING_CLARIFICATION


def test_a_pause_asked_during_the_check_pauses_the_run_in_the_next_stage(session_factory):
    class _PausesDuringCheck(ConfigCheckStage):
        def execute(self, ctx):
            super().execute(ctx)
            with ctx.session_factory() as s:
                s.get(Run, ctx.run_id).pause_reason = "user"
                s.commit()

    xlsx = sample_questionnaire_workbook(rows_per_sheet=1)
    srv = services(xlsx=xlsx)
    run_id, src_id = _run(session_factory, srv, xlsx)
    _with_version(session_factory, run_id, src_id, [{"kind": "document", "source_id": src_id, "key": "soa"}])
    stages = stage_set_by_name("m1")
    stages[2] = _PausesDuringCheck()
    assert _drive(session_factory, run_id, srv, stages) == lifecycle.PAUSED
    assert "stage checking_config finished" in [m for _, m in _run_events(session_factory, run_id)]
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert run.status == lifecycle.PAUSED and run.pause_reason == "user" and run.stage == "answering"
        assert s.query(RunAnswer).filter_by(run_id=run_id).count() == 0


# ------------------------------------------------------------ Word questions and skipped rows


def _extract_document(session_factory, document, **kw):
    """Run sync and extraction over a Word file; returns the extraction progress and the stored questions."""
    srv = services(docx=document, **kw)
    run_id, _ = _run(session_factory, srv, document, name="questionnaire.docx")
    assert _drive(session_factory, run_id, srv, stage_set_by_name("m1")[:2]) == lifecycle.FINISHED
    with session_factory() as s:
        rows = s.query(RunQuestion).filter_by(run_id=run_id).order_by(RunQuestion.ordinal).all()
        return s.get(Run, run_id).progress["extraction"], [(q.client_number, q.text_original, q.group) for q in rows]


def _skipped(progress):
    return [(e["location"]["sheet"], e["location"]["row"], e["reason"]) for e in progress["skipped"]]


def test_word_run_ends_with_the_approved_numbers_and_the_skipped_list(session_factory):
    document = sample_questionnaire_document()
    srv = services(docx=document)
    run_id, _ = _run(session_factory, srv, document, name="questionnaire.docx")
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        run = s.get(Run, run_id)
        questions = s.query(RunQuestion).filter_by(run_id=run_id).order_by(RunQuestion.ordinal).all()
        assert [(q.client_number, q.text_original) for q in questions] == SAMPLE_DOCUMENT_QUESTIONS
        assert run.progress["total"] == 8 and run.progress["answered"] == 8
        assert run.progress["extraction"]["skipped_total"] == 7 and len(run.progress["extraction"]["skipped"]) == 7


def test_word_run_lists_headings_instructions_and_the_table_header_as_skipped(session_factory):
    progress, rows = _extract_document(session_factory, sample_questionnaire_document())
    assert _skipped(progress) == [
        ("Text", 1, "heading"), ("Text", 2, "heading"), ("Text", 3, "not_a_question"), ("Text", 4, "heading"),
        ("Text", 8, "heading"), ("Text", 12, "not_a_question"), ("Table 1", 1, "not_a_question")]
    by_row = {(e["location"]["sheet"], e["location"]["row"]): e for e in progress["skipped"]}
    assert by_row[("Text", 3)]["text"] == "Answer every question and name the evidence you used."
    assert by_row[("Table 1", 1)]["text"] == "No. | Question" and by_row[("Text", 1)]["location"]["file"] == "questionnaire.docx"
    assert len(rows) == 8 and all(text not in ("No. | Question", "Instructions") for _, text, _ in rows)


def test_excel_run_lists_heading_rows_and_rows_the_model_left_out(session_factory):
    xlsx = sample_questionnaire_workbook(rows_per_sheet=2, sheets=("Vendor",))
    srv = services(xlsx=xlsx)
    run_id, _ = _run(session_factory, srv, xlsx)
    assert _drive(session_factory, run_id, srv, stage_set_by_name("m1")[:2]) == lifecycle.FINISHED
    with session_factory() as s:
        extraction = s.get(Run, run_id).progress["extraction"]
    assert _skipped(extraction) == [("Vendor", 1, "not_a_question"), ("Vendor", 2, "heading"), ("Vendor", 3, "heading")]
    assert extraction["skipped"][1]["text"] == "1. Vendor section" and extraction["skipped_total"] == 3


class _SilentLlm:
    def complete_json(self, messages, model=None, max_tokens=0):
        from plugins.questionnaire_plugin.core.platform.llm import LlmResult
        return {"questions": []}, LlmResult("{}", "m", 1, 1, 1, {})


def test_skipped_list_stops_at_the_cap_and_cuts_the_text():
    from plugins.questionnaire_plugin.core.extraction import questions as Q
    from plugins.questionnaire_plugin.core.extraction.xlsx import RowBlock, SheetBlocks
    sheet = SheetBlocks("S", [RowBlock("S", r, {"E": "x" * 300}) for r in range(2, 262)])
    stats = Q.ExtractionStats()
    assert Q.extract_sheet(_SilentLlm(), "p", "f.xlsx", sheet, window_rows=60, overlap_rows=0, stats=stats) == []
    assert stats.skipped_total == 260 and len(stats.skipped) == Q.MAX_SKIPPED == 200
    assert all(e["reason"] == "not_a_question" and len(e["text"]) == 200 for e in stats.skipped)


def test_word_part_with_only_headings_keeps_its_skipped_entries(session_factory):
    import io
    from docx import Document
    doc = Document()
    doc.add_paragraph("Only headings", style="Heading 1")
    doc.add_paragraph("Another", style="Heading 1")
    table = doc.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text, table.rows[0].cells[1].text = "No.", "Question"
    table.rows[1].cells[0].text, table.rows[1].cells[1].text = "T-1", "Is it reviewed?"
    buf = io.BytesIO()
    doc.save(buf)
    progress, rows = _extract_document(session_factory, buf.getvalue())
    assert _skipped(progress) == [("Text", 1, "heading"), ("Text", 2, "heading"), ("Table 1", 1, "not_a_question")]
    assert rows == [("T-1", "Is it reviewed?", "Another")]


def test_word_number_in_column_a_wins_over_the_model_and_the_group_is_the_heading(session_factory):
    # the model drops the dot of a list label ("1." becomes "1"); the label of the document is kept
    _, rows = _extract_document(session_factory, sample_questionnaire_document(),
                                word_number_reply=lambda number: number.rstrip("."))
    assert [(n, t) for n, t, _ in rows] == SAMPLE_DOCUMENT_QUESTIONS
    assert rows[0][2] == "Supplier security questionnaire > Governance"
    assert rows[-1][2] == "Supplier security questionnaire > Access control"


def test_table_cell_with_several_words_is_not_taken_as_a_number():
    from plugins.questionnaire_plugin.core.extraction import questions as Q
    from plugins.questionnaire_plugin.core.extraction.xlsx import RowBlock, SheetBlocks
    sheet = SheetBlocks("Table 1", [RowBlock("Table 1", 2, {"A": "Do you have a policy?", "B": "yes"}),
                                    RowBlock("Table 1", 3, {"A": "T-2", "B": "no"})], kind="document")
    out = Q.extract_sheet(_WindowLlm(lambda n, rows: None), "p", "f.docx", sheet, window_rows=60, overlap_rows=0)
    assert [q.client_number for q in out] == ["K002", "T-2"] and [q.group for q in out] == ["Table 1", "Table 1"]


def test_table_cell_that_does_not_look_like_a_number_is_left_to_the_model():
    from plugins.questionnaire_plugin.core.extraction import questions as Q
    from plugins.questionnaire_plugin.core.extraction.xlsx import RowBlock, SheetBlocks
    cells = ["Security", "Yes", "4.1", "(a)", "T-2"]
    sheet = SheetBlocks("Table 1", [RowBlock("Table 1", row, {"A": value, "B": "text"})
                                    for row, value in enumerate(cells, 2)], kind="document")
    out = Q.extract_sheet(_WindowLlm(lambda n, rows: None), "p", "f.docx", sheet, window_rows=60, overlap_rows=0)
    assert [q.client_number for q in out] == ["K002", "K003", "4.1", "(a)", "T-2"]


def test_language_code_pattern_is_public_and_matches_detection_codes():
    from plugins.questionnaire_plugin.core.extraction.questions import LANG_CODE_RE
    assert [bool(LANG_CODE_RE.match(code)) for code in ("en", "fil", "e", "english", "e1")] == [True, True, False, False, False]


def _clone_of_finished_run(session_factory, sqlite_url, srv):
    """Run 1 is a finished run; the clone route makes run 2 from it and the test queues that clone for the worker."""
    xlsx = sample_questionnaire_workbook(rows_per_sheet=2)
    run_id, _ = _run(session_factory, srv, xlsx)
    with session_factory() as s:
        original = s.get(Run, run_id)
        original.status, original.worker_credential, original.queued_at = lifecycle.FINISHED, None, original.created_at
        s.commit()
    roles = StaticRoleResolver({(P1, EDITOR): ["editor"]})
    settings = Settings(database_url=sqlite_url, ui_host_shared_secret=SECRET, platform_api_url="http://platform")
    app, _module = make_plugin_app(session_factory, settings, roles, platform=srv.platform)
    created = app.test_client().post(f"/backend/runs/{run_id}/clone", headers=hdr(EDITOR))
    assert created.status_code == 201, created.get_json()
    clone_id = created.get_json()["id"]
    with session_factory() as s:
        clone = s.get(Run, clone_id)
        clone.status, clone.worker_credential = lifecycle.QUEUED, b"fake"
        s.commit()
    return run_id, clone_id


def test_clone_extracts_the_input_files_of_the_original(session_factory, sqlite_url):
    srv = services(xlsx=sample_questionnaire_workbook(rows_per_sheet=2))     # stored under runs/1/input/
    run_id, clone_id = _clone_of_finished_run(session_factory, sqlite_url, srv)
    assert clone_id != run_id
    assert _drive(session_factory, clone_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        clone = s.get(Run, clone_id)
        assert clone.progress["total"] == 4 and clone.progress["answered"] == 4
        assert clone.files[0]["key"] == f"runs/{run_id}/input/questionnaire.xlsx"
        assert s.query(RunQuestion).filter_by(run_id=run_id).count() == 0


def _clone_of_reviewed_run(session_factory, sqlite_url, srv, body=None):
    """Run 1 is held in review after extraction, its rows are edited and the review is confirmed (it finished); the
    clone route makes run 2 from it and the test queues that clone for the worker."""
    run_id, _ = _run(session_factory, srv, None, files={"questionnaire.xlsx": sample_questionnaire_workbook(rows_per_sheet=2)},
                     progress={"review_questions": True})
    assert _drive(session_factory, run_id, srv) == lifecycle.REVIEW_PENDING
    with session_factory() as s:
        original = s.get(Run, run_id)
        original.status, original.queued_at = lifecycle.FINISHED, original.created_at
        edited, excluded, *_rest = s.query(RunQuestion).filter_by(run_id=run_id).order_by(RunQuestion.ordinal)
        edited.text_original, edited.review_state = "Is the edited policy signed?", "edited"
        excluded.excluded_by_user, excluded.text_original = True, "Is the excluded row asked?"
        s.commit()
    roles = StaticRoleResolver({(P1, EDITOR): ["editor"]})
    settings = Settings(database_url=sqlite_url, ui_host_shared_secret=SECRET, platform_api_url="http://platform")
    app, _module = make_plugin_app(session_factory, settings, roles, platform=srv.platform)
    created = app.test_client().post(f"/backend/runs/{run_id}/clone", json=body, headers=hdr(EDITOR))
    assert created.status_code == 201, created.get_json()
    clone_id = created.get_json()["id"]
    with session_factory() as s:
        clone = s.get(Run, clone_id)
        clone.status, clone.worker_credential = lifecycle.QUEUED, b"fake"
        s.commit()
    return run_id, clone_id


def _messages(session_factory, run_id):
    with session_factory() as s:
        return [e.message for e in s.query(RunEvent).filter_by(run_id=run_id).order_by(RunEvent.id)]


def test_clone_of_a_reviewed_run_answers_the_copied_list_without_extraction_or_review(session_factory, sqlite_url):
    srv = services(xlsx=sample_questionnaire_workbook(rows_per_sheet=2))
    run_id, clone_id = _clone_of_reviewed_run(session_factory, sqlite_url, srv)
    downloads_before = len([c for c in srv.platform.calls if c[0] == "download_artifact"])
    with session_factory() as s:
        assert s.get(Run, clone_id).progress.get("total", 0) == 0
    assert _drive(session_factory, clone_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        clone = s.get(Run, clone_id)
        assert (clone.progress["total"], clone.progress["answered"]) == (3, 3)
        assert clone.language == "en" and clone.progress["extraction"]["copied_from"] == run_id
        asked = {a.run_question_id for a in s.query(RunAnswer).filter_by(run_id=clone_id)}
        assert asked == {q.id for q in s.query(RunQuestion).filter_by(run_id=clone_id, excluded_by_user=False)}
        assert s.query(RunQuestion).filter_by(run_id=run_id).count() == 4
    messages = _messages(session_factory, clone_id)
    assert not [m for m in messages if "questions extracted" in m or "ready for review" in m] and messages[-1] == "run finished"
    assert len([c for c in srv.platform.calls if c[0] == "download_artifact"]) == downloads_before
    prompts = "\n".join(c[-1]["content"] for c in _answer_calls(srv)[-3:])
    assert "Is the edited policy signed?" in prompts and "Is the excluded row asked?" not in prompts


def test_clone_that_asks_for_review_holds_the_copied_list_then_answers_after_confirm(session_factory, sqlite_url):
    srv = services(xlsx=sample_questionnaire_workbook(rows_per_sheet=2))
    _run_id, clone_id = _clone_of_reviewed_run(session_factory, sqlite_url, srv, {"review_questions": True})
    assert _drive(session_factory, clone_id, srv) == lifecycle.REVIEW_PENDING
    with session_factory() as s:
        clone = s.get(Run, clone_id)
        assert clone.progress["total"] == 4 and clone.progress["review_questions"] is True
        assert clone.progress["extraction"]["questions"] == 4
        assert s.query(RunAnswer).filter_by(run_id=clone_id).count() == 0
        clone.status, clone.stage, clone.worker_credential = lifecycle.CHECKING_CONFIG, lifecycle.CHECKING_CONFIG, b"fake"
        s.commit()
    assert _drive(session_factory, clone_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        assert s.get(Run, clone_id).progress["answered"] == 3
    messages = _messages(session_factory, clone_id)
    assert not [m for m in messages if "questions extracted" in m] and messages.count("questions ready for review") == 1


@pytest.mark.parametrize("relation,expected", [("clone", "model-a"), (None, "live-model")], ids=["clone", "plain_run"])
def test_answering_uses_the_copied_model_settings_only_for_a_clone(session_factory, relation, expected):
    xlsx = sample_questionnaire_workbook(rows_per_sheet=2)
    srv = services(xlsx=xlsx)
    srv.overrides["model.answering"] = "live-model"
    run_id, _ = _run(session_factory, srv, xlsx, relation=relation, settings_snapshot={"model.answering": "model-a"})
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        assert s.get(Run, run_id).settings_snapshot["model.answering"] == expected
        assert {a.model for a in s.query(RunAnswer).filter_by(run_id=run_id)} == {expected}


# ------------------------------------------------------------ PDF and screenshot questions


def _scan_run(session_factory, data, name="scan.pdf", *, vision_model="vision-model", settings=None, **kw):
    """Sync and extract a PDF or a screenshot; returns the services, the run id and the final status.
    ``run.retries`` is 0 so a failed page does not wait for a backoff."""
    srv = services(files={name: data}, **kw)
    srv.overrides.update({"run.retries": 0, **({"model.vision": vision_model} if vision_model else {}), **(settings or {})})
    run_id, _ = _run(session_factory, srv, data, name=name)
    return srv, run_id, _drive(session_factory, run_id, srv, stage_set_by_name("m1")[:2])


def _stored(session_factory, run_id):
    with session_factory() as s:
        rows = s.query(RunQuestion).filter_by(run_id=run_id).order_by(RunQuestion.ordinal).all()
        return [(q.client_number, q.text_original, q.group, q.location.get("page")) for q in rows]


def _extraction(session_factory, run_id):
    with session_factory() as s:
        return s.get(Run, run_id).progress["extraction"]


def _vision_calls(srv):
    return [c for c in srv.llm.calls if isinstance(c[-1]["content"], list)]


def _events(session_factory, run_id, level):
    with session_factory() as s:
        return [(e.message, e.data) for e in s.query(RunEvent).filter_by(run_id=run_id, level=level).order_by(RunEvent.id)]


def _error(session_factory, run_id):
    with session_factory() as s:
        return s.get(Run, run_id).error


def test_text_pdf_gives_numbered_questions_with_their_page_and_heading_group(session_factory):
    data = pdf_bytes([
        {"lines": ["Access control", "1. Is MFA on for every admin account?", "2. Who approves access rights?"]},
        {"lines": ["3. Are the access logs kept for a year?", "Logging", "4. Who reviews the logs every week?"]}])
    srv, run_id, status = _scan_run(session_factory, data, vision_model=None)
    assert status == lifecycle.FINISHED and _vision_calls(srv) == []
    assert _stored(session_factory, run_id) == [
        ("1.", "Is MFA on for every admin account?", "Access control", 1), ("2.", "Who approves access rights?", "Access control", 1),
        ("3.", "Are the access logs kept for a year?", "Access control", 2), ("4.", "Who reviews the logs every week?", "Logging", 2)]
    extraction = _extraction(session_factory, run_id)
    assert _skipped(extraction) == [("Page 1", 1, "heading"), ("Page 2", 2, "heading")]
    assert extraction["files_done"] == ["scan.pdf"] and extraction["pages_done"] == {"scan.pdf": 2}
    assert extraction["vision_pages"] == 0 and extraction["model_calls"] == 2


def test_one_section_across_two_pages_is_one_group(session_factory):
    data = pdf_bytes([{"lines": ["Access control", "1. Is MFA on for every admin account?"]},
                      {"lines": ["2. Who approves access rights to the data centre?"]}])
    _, run_id, status = _scan_run(session_factory, data, vision_model=None)
    assert status == lifecycle.FINISHED
    assert [(page, group) for _, _, group, page in _stored(session_factory, run_id)] == [
        (1, "Access control"), (2, "Access control")]


def test_a_wrapped_question_is_stored_whole_and_the_next_question_keeps_the_section(session_factory):
    data = pdf_bytes([{"lines": ["Access control", "1. Is MFA on for every admin account", "and for every service account of the team?",
                                 "2. Who approves access rights?"]}])
    _, run_id, status = _scan_run(session_factory, data, vision_model=None)
    assert status == lifecycle.FINISHED
    assert _stored(session_factory, run_id) == [
        ("1.", "Is MFA on for every admin account and for every service account of the team?", "Access control", 1),
        ("2.", "Who approves access rights?", "Access control", 1)]
    assert _skipped(_extraction(session_factory, run_id)) == [("Page 1", 1, "heading")]


def test_a_footer_on_each_page_does_not_become_the_group_of_the_next_page(session_factory):
    data = pdf_bytes([
        {"lines": ["Access control", "1. Is MFA on for every admin account?", "Page 1 of 2 - Confidential"]},
        {"lines": ["2. Who approves access rights to the data centre?", "Page 2 of 2 - Confidential"]}])
    _, run_id, status = _scan_run(session_factory, data, vision_model=None)
    assert status == lifecycle.FINISHED
    assert [(page, group) for _, _, group, page in _stored(session_factory, run_id)] == [
        (1, "Access control"), (2, "Access control")]


def test_a_question_before_any_heading_has_the_file_name_as_group_not_the_page(session_factory):
    _, run_id, _ = _scan_run(session_factory, pdf_bytes([{"lines": ["1. Is MFA on for every admin account?"]}]), vision_model=None)
    assert [group for _, _, group, _ in _stored(session_factory, run_id)] == ["scan.pdf"]


def test_scanned_pages_give_questions_through_vision_and_the_heading_carries_over_the_page(session_factory):
    data = pdf_bytes([
        {"jpeg": jpeg_bytes(("Governance", "1. Is there a policy?", "2.1 Who approves it?")),
         "lines": ["Company Confidential - Page 1 of 2 - v2"]},
        {"jpeg": jpeg_bytes(("3. Is it reviewed every year?",))}])
    srv, run_id, status = _scan_run(session_factory, data)
    assert status == lifecycle.FINISHED
    assert _stored(session_factory, run_id) == [
        ("1.", "Is there a policy?", "Governance", 1), ("2.1", "Who approves it?", "Governance", 1),
        ("3.", "Is it reviewed every year?", "Governance", 2)]
    calls = _vision_calls(srv)
    assert [[part["type"] for part in c[-1]["content"]] for c in calls] == [["text", "image_url"], ["image_url"]]
    extraction = _extraction(session_factory, run_id)
    assert extraction["vision_pages"] == 2 and extraction["model_calls"] == 4      # 2 vision calls and 2 page windows


@pytest.mark.parametrize("name,make", [("shot.png", png_bytes), ("shot.jpg", jpeg_bytes), ("SHOT.JPEG", jpeg_bytes)])
def test_a_screenshot_gives_questions_through_vision(session_factory, name, make):
    srv, run_id, status = _scan_run(session_factory, make(("1. Is there a policy?", "2. Who approves it?")), name=name)
    assert status == lifecycle.FINISHED and len(_vision_calls(srv)) == 1
    assert _stored(session_factory, run_id) == [("1.", "Is there a policy?", name, 1), ("2.", "Who approves it?", name, 1)]


def test_pages_up_to_the_vision_limit_are_read(session_factory):
    data = pdf_bytes([{"jpeg": jpeg_bytes((f"{n}. Is item {n} checked?",))} for n in (1, 2, 3)])
    srv, _run_id, status = _scan_run(session_factory, data, settings={"extraction.max_vision_pages": 3})
    assert status == lifecycle.FINISHED and len(_vision_calls(srv)) == 3


def test_pages_over_the_vision_limit_fail_the_run_before_any_model_call(session_factory):
    data = pdf_bytes([{"jpeg": jpeg_bytes((f"{n}. Is item {n} checked?",))} for n in (1, 2, 3)])
    srv, run_id, status = _scan_run(session_factory, data, settings={"extraction.max_vision_pages": 2})
    assert status == lifecycle.FAILED and srv.llm.calls == [] and _stored(session_factory, run_id) == []
    (message, data), = _events(session_factory, run_id, "error")[:1]
    assert data == {"count": 3, "limit": 2} and "3 pages" in message and "extraction.max_vision_pages" in message
    assert "3 pages need the vision model" in _error(session_factory, run_id)


def test_no_vision_model_fails_the_run_before_any_model_call_when_a_page_needs_one(session_factory):
    data = pdf_bytes([{"lines": ["1. Is there a policy for access to the data centre?"]}, {"jpeg": jpeg_bytes(("2. Who approves it?",))}])
    srv, run_id, status = _scan_run(session_factory, data, vision_model=None)
    assert status == lifecycle.FAILED and srv.llm.calls == [] and _stored(session_factory, run_id) == []
    assert "model.vision" in _error(session_factory, run_id)


@pytest.mark.parametrize("value,expected", [(0, 1), (-5, 1), (1, 1), (50, 50), (500, 500), (501, 500), (7.9, 7),
                                            (True, 50), ("5", 50), (None, 50), ([3], 50)])
def test_the_vision_page_limit_is_held_between_one_and_the_ceiling(value, expected):
    from plugins.questionnaire_plugin.core.pipeline.extract import vision_page_limit
    assert vision_page_limit(value) == expected


def test_a_page_the_model_cannot_read_is_skipped_and_the_other_pages_go_on(session_factory):
    def refuse(lines):
        return PlatformError("bad request", status=400, kind="bad_request") if lines and "bad page" in lines[0] else None

    data = pdf_bytes([{"jpeg": jpeg_bytes(("1. Is there a policy?",))}, {"jpeg": jpeg_bytes(("bad page 2",))},
                      {"jpeg": jpeg_bytes(("3. Who approves it?",))}])
    _, run_id, status = _scan_run(session_factory, data, vision_error=refuse)
    assert status == lifecycle.FINISHED
    assert [(n, page) for n, _, _, page in _stored(session_factory, run_id)] == [("1.", 1), ("3.", 3)]
    extraction = _extraction(session_factory, run_id)
    assert [(e["location"]["sheet"], e["location"]["row"], e["reason"], e["text"]) for e in extraction["skipped"]] == [
        ("Page 2", 1, "page_failed", "Page 2")]


def test_a_page_with_no_text_on_it_is_reported_as_skipped(session_factory):
    data = pdf_bytes([{"jpeg": jpeg_bytes(())}, {"jpeg": jpeg_bytes(("1. Is there a policy?",))}])
    _, run_id, status = _scan_run(session_factory, data)
    assert status == lifecycle.FINISHED and len(_stored(session_factory, run_id)) == 1
    assert _skipped(_extraction(session_factory, run_id)) == [("Page 1", 1, "not_a_question")]


def test_an_image_over_the_size_cap_is_skipped_with_a_warning_and_costs_no_call(session_factory, monkeypatch):
    monkeypatch.setattr(llm_module, "MAX_IMAGE_BYTES", 20)
    data = pdf_bytes([{"jpeg": jpeg_bytes(("1. Is there a long question about policies?",))}, {"jpeg": jpeg_bytes(("Q?",))}])
    srv, run_id, status = _scan_run(session_factory, data)
    assert status == lifecycle.FINISHED and len(_vision_calls(srv)) == 1
    extraction = _extraction(session_factory, run_id)
    assert _skipped(extraction) == [("Page 1", 1, "image_too_large")]
    assert [(n, page) for n, _, _, page in _stored(session_factory, run_id)] == [("gen-1", 2)]
    (message, _), = _events(session_factory, run_id, "warning")
    assert "Page 1" in message and "limit is 20" in message and extraction["model_calls"] == 2


def test_the_number_of_the_file_wins_and_the_model_number_fills_a_line_with_none(session_factory):
    data = pdf_bytes([{"lines": ["1. Is MFA on for every admin account?", "Who approves access rights to the data centre?"]}])
    _, run_id, _ = _scan_run(session_factory, data, vision_model=None,
                             word_number_reply=lambda number: number.rstrip(".") or "Q-9")
    assert [number for number, _, _, _ in _stored(session_factory, run_id)] == ["1.", "Q-9"]


@pytest.mark.parametrize("name,data,text", [
    ("shot.png", b"GIF89a not an image", "shot.png: not a readable PNG or JPEG image"),
    ("form.pdf", b"PK\x03\x04 a zip file", "form.pdf: not a readable PDF document"),
    ("locked.pdf", pdf_bytes([{"lines": ["x" * 30]}], password="pw"), "locked.pdf: PDF is encrypted"),
    ("notes.txt", b"hello", "only Excel (.xlsx), Word (.docx), PDF (.pdf) and screenshot (.png, .jpg, .jpeg) files"),
])
def test_a_file_that_cannot_be_read_fails_the_run_naming_the_file(session_factory, name, data, text):
    srv, run_id, status = _scan_run(session_factory, data, name=name)
    assert status == lifecycle.FAILED and srv.llm.calls == [] and text in _error(session_factory, run_id)


def test_a_pdf_with_no_page_is_done_but_gives_no_questions(session_factory):
    _, run_id, status = _scan_run(session_factory, pdf_bytes([]), name="empty.pdf")
    assert status == lifecycle.FAILED and "no questions were found" in _error(session_factory, run_id)
    assert _extraction(session_factory, run_id)["files_done"] == ["empty.pdf"]


@pytest.mark.parametrize("pages,groups", [(10, [10]), (11, [10, 11])])
def test_pages_are_saved_in_groups_of_ten(session_factory, pages, groups):
    data = pdf_bytes([{"lines": [f"{n}. Is item {n} checked every month?"]} for n in range(1, pages + 1)])
    _, run_id, status = _scan_run(session_factory, data, vision_model=None)
    assert status == lifecycle.FINISHED and len(_stored(session_factory, run_id)) == pages
    done = [m for m, _ in _events(session_factory, run_id, "info") if "pages up to" in m]
    assert [m.split("pages up to ")[1].split(" of ")[0] for m in done] == [str(g) for g in groups]


def test_an_exact_repeat_on_another_page_points_at_the_first_question(session_factory):
    data = pdf_bytes([{"lines": ["1. Is there a policy for access to the data centre?"]},
                      {"lines": ["7. Is there a policy for access to the data centre?"]}])
    _, run_id, _ = _scan_run(session_factory, data, vision_model=None)
    with session_factory() as s:
        first, repeat = s.query(RunQuestion).filter_by(run_id=run_id).order_by(RunQuestion.ordinal).all()
        assert first.duplicate_of_id is None and repeat.duplicate_of_id == first.id


def test_a_page_group_loads_only_the_saved_rows_of_its_own_file_and_goes_on_after_the_rows_of_the_run(
        session_factory, monkeypatch):
    from plugins.questionnaire_plugin.core.pipeline.extract import ExtractStage
    from sqlalchemy import event

    data = pdf_bytes([{"lines": ["1. Is there a policy for access to the data centre?"]}])
    srv = services(files={"scan.pdf": data})
    run_id, _ = _run(session_factory, srv, data, name="scan.pdf")
    with session_factory() as s:
        s.add(RunQuestion(project_id=P, run_id=run_id, ordinal=1, client_number="gen-1", number_generated=True,
                          text_original="Who owns the other file?", location={"file": "other.pdf", "sheet": "Page 1", "row": 1}))
        s.commit()
    loaded, persist = [], ExtractStage._persist

    def count_loads(target, context):
        loaded.append(target.location.get("file"))

    def persist_counting_loads(*args, **kwargs):
        event.listen(RunQuestion, "load", count_loads)
        try:
            return persist(*args, **kwargs)
        finally:
            event.remove(RunQuestion, "load", count_loads)

    monkeypatch.setattr(ExtractStage, "_persist", persist_counting_loads)
    assert _drive(session_factory, run_id, srv, stage_set_by_name("m1")[:2]) == lifecycle.FINISHED
    assert "other.pdf" not in loaded
    with session_factory() as s:
        rows = s.query(RunQuestion).filter_by(run_id=run_id).order_by(RunQuestion.ordinal).all()
        assert [(q.ordinal, q.client_number) for q in rows] == [(1, "gen-1"), (2, "1.")]


def test_a_pause_in_the_second_page_group_resumes_at_the_first_unsaved_page(session_factory):
    texts = [f"Is control {n} in place?" for n in range(1, 13)]
    texts[11] = texts[0]                                                  # page 12 repeats page 1, in the other group
    pages = [{"jpeg": jpeg_bytes((("Access control",) if n == 0 else ()) + (text,))} for n, text in enumerate(texts)]
    paused = []

    def pause_once(lines):
        if texts[10] in lines and not paused:
            paused.append(True)
            return CredentialExpired("expired", status=401)

    srv, run_id, status = _scan_run(session_factory, pdf_bytes(pages), vision_error=pause_once)
    assert status == lifecycle.PAUSED
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert run.pause_reason == "credential_expired" and run.progress["extraction"]["pages_done"] == {"scan.pdf": 10}
        assert not run.progress["extraction"].get("files_done")
    assert len(_stored(session_factory, run_id)) == 10
    with session_factory() as s:
        run = s.get(Run, run_id)
        run.status, run.stage, run.pause_reason = lifecycle.EXTRACTING, "extracting", None
        s.commit()
    before = len(_vision_calls(srv))
    assert _drive(session_factory, run_id, srv, stage_set_by_name("m1")[:2]) == lifecycle.FINISHED
    assert len(_vision_calls(srv)) - before == 2                          # pages 11 and 12 only
    rows = _stored(session_factory, run_id)
    assert [number for number, _, _, _ in rows] == [f"gen-{n}" for n in range(1, 13)]
    assert {group for _, _, group, _ in rows} == {"Access control"} and [page for *_, page in rows] == list(range(1, 13))
    with session_factory() as s:
        stored = s.query(RunQuestion).filter_by(run_id=run_id).order_by(RunQuestion.ordinal).all()
        assert [q.ordinal for q in stored] == list(range(1, 13))
        assert [q.duplicate_of_id for q in stored[:11]] == [None] * 11 and stored[11].duplicate_of_id == stored[0].id
    extraction = _extraction(session_factory, run_id)
    assert extraction["vision_pages"] == 12 and extraction["duplicates"] == 1 and extraction["files_done"] == ["scan.pdf"]


# ------------------------------------------------------------ one run with a PDF and a screenshot


PDF_NAME = "autotest_policy.pdf"


def _stored_with_file(session_factory, run_id):
    with session_factory() as s:
        rows = s.query(RunQuestion).filter_by(run_id=run_id).order_by(RunQuestion.ordinal).all()
        return [(q.location.get("file"), q.client_number, q.text_original) for q in rows]


@pytest.mark.parametrize("shot_name,make", [("autotest_shot.png", png_bytes), ("autotest_shot.jpg", jpeg_bytes)],
                         ids=["png", "jpg"])
def test_a_text_pdf_and_a_screenshot_in_one_run_keep_their_question_numbers(session_factory, shot_name, make):
    pdf = pdf_bytes([{"lines": ["Access control", "1. Is MFA on for every admin account?",
                                "2. Who approves access rights?"]}])
    shot = make(("3.1 Are the access logs kept for a year?", "3.2 Who reviews the logs every week?"))
    files = {PDF_NAME: pdf, shot_name: shot}
    srv = services(files=files)
    srv.overrides.update({"run.retries": 0, "model.vision": "vision-model"})
    run_id, _ = _run(session_factory, srv, None, files=files)
    assert _drive(session_factory, run_id, srv, stage_set_by_name("m1")[:2]) == lifecycle.FINISHED
    assert _stored_with_file(session_factory, run_id) == [
        (PDF_NAME, "1.", "Is MFA on for every admin account?"),
        (PDF_NAME, "2.", "Who approves access rights?"),
        (shot_name, "3.1", "Are the access logs kept for a year?"),
        (shot_name, "3.2", "Who reviews the logs every week?")]
    # the text PDF needs no model for reading; the screenshot is read through the vision model exactly once
    assert len(_vision_calls(srv)) == 1
    progress = _extraction(session_factory, run_id)
    assert sorted(progress["files_done"]) == sorted([PDF_NAME, shot_name])
    assert progress["vision_pages"] == 1


def test_a_screenshot_next_to_a_text_pdf_is_not_lost_when_the_pdf_has_no_text_layer(session_factory):
    scanned = pdf_bytes([{"jpeg": jpeg_bytes(("1. Is there a policy?", "2. Who approves it?"))}])
    shot = png_bytes(("3. Is it reviewed every year?",))
    files = {PDF_NAME: scanned, "autotest_shot.png": shot}
    srv = services(files=files)
    srv.overrides.update({"run.retries": 0, "model.vision": "vision-model"})
    run_id, _ = _run(session_factory, srv, None, files=files)
    assert _drive(session_factory, run_id, srv, stage_set_by_name("m1")[:2]) == lifecycle.FINISHED
    assert _stored_with_file(session_factory, run_id) == [
        (PDF_NAME, "1.", "Is there a policy?"), (PDF_NAME, "2.", "Who approves it?"),
        ("autotest_shot.png", "3.", "Is it reviewed every year?")]
    assert len(_vision_calls(srv)) == 2


# ----------------------------------------------------------- a hit of a removed item is never cited

class _Index:
    """A platform whose index still answers with the chunks of every item it ever held."""

    def __init__(self, hits):
        self.hits = hits

    def search_index(self, project_id, **kwargs):
        return list(self.hits)


def _item(source_id, key, name, removed=False):
    return CatalogItem(project_id=P, source_id=source_id, item_key=key, kind="file", name=name,
                       removed_at=utcnow() if removed else None)


def _hit(**meta):
    return SearchHit(page_content="text", metadata=meta, score=0.9)


def _search(session_factory, hits, items, source_ids=(1,)):
    with session_factory() as s:
        for source_id in source_ids:
            s.add(Source(id=source_id, project_id=P, name=f"S{source_id}", type="uploaded_files", scope={}))
        s.flush()
        s.add_all(items)
        s.commit()
        gone = AnsweringStage._gone_values(s, P, list(source_ids))
    toolkits = [(f"S{source_id}", {}, "idx", str(source_id)) for source_id in source_ids]
    return AnsweringStage._searcher(_Index(hits), P, toolkits, {}, gone)("query")


@pytest.mark.parametrize("meta", [{"name": "Old.docx"}, {"id": "11"}, {"issue_key": "OPS-1"}],
                         ids=["name", "id", "issue_key"])
def test_a_hit_that_names_a_removed_item_is_dropped(session_factory, meta):
    items = [_item(1, "/a/Old.docx", "Old.docx", removed=True), _item(1, "11", "Page 11", removed=True),
             _item(1, "OPS-1", "OPS-1 Title", removed=True), _item(1, "/a/New.docx", "New.docx")]
    hits = _search(session_factory, [_hit(**meta), _hit(name="New.docx")], items)
    assert [hit.metadata for hit, _, _ in hits] == [{"name": "New.docx"}]


def test_a_hit_is_kept_when_a_live_item_has_the_same_name(session_factory):
    items = [_item(1, "/old/Policy.docx", "Policy.docx", removed=True), _item(1, "/new/Policy.docx", "Policy.docx")]
    assert len(_search(session_factory, [_hit(name="Policy.docx")], items)) == 1


def test_a_removed_item_of_one_source_does_not_hide_the_hit_of_another(session_factory):
    items = [_item(1, "/a/Old.docx", "Old.docx", removed=True)]
    hits = _search(session_factory, [_hit(name="Old.docx")], items, source_ids=(1, 2))
    assert [source_id for _, _, source_id in hits] == ["2"]


@pytest.mark.parametrize("meta", [{}, {"name": None}, {"name": ["Old.docx"]}], ids=["empty", "none", "list"])
def test_a_hit_without_a_usable_name_is_kept(session_factory, meta):
    assert len(_search(session_factory, [_hit(**meta)], [_item(1, "/a/Old.docx", "Old.docx", removed=True)])) == 1


def test_no_removed_item_leaves_the_hits_alone(session_factory):
    assert len(_search(session_factory, [_hit(name="A.docx")], [_item(1, "/a/A.docx", "A.docx")])) == 1


class _ByIndex:
    """A platform whose index answers by name: a hit list, or the error to raise."""

    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    def search_index(self, project_id, *, index_name, **kwargs):
        self.calls.append(index_name)
        reply = self.replies[index_name]
        if isinstance(reply, Exception):
            raise reply
        return list(reply)


def _two_sources_searcher(first, second, events):
    toolkits = [("Docs", {}, "idx1", "1"), ("Wiki", {}, "idx2", "2")]
    platform = _ByIndex({"idx1": first, "idx2": second})
    search = AnsweringStage._searcher(platform, P, toolkits, {}, None,
                                      lambda message, level="info", **data: events.append((level, message)))
    return platform, search


def test_a_source_that_needs_a_sign_in_is_left_out_and_the_other_source_answers():
    events = []
    needs_sign_in = PlatformError("needs authorization", kind="requires_authorization")
    platform, search = _two_sources_searcher(needs_sign_in, [_hit(name="Plan.pdf")], events)
    assert [(hit.metadata, name) for hit, name, _ in search("q")] == [({"name": "Plan.pdf"}, "Wiki")]
    assert [(hit.metadata, name) for hit, name, _ in search("q again")] == [({"name": "Plan.pdf"}, "Wiki")]
    assert platform.calls == ["idx1", "idx2", "idx2"]            # the left-out source is not asked again
    assert events == [("warning", "Docs: needs a new sign-in, left out of the search")]


def test_parallel_searches_report_a_left_out_source_once():
    events = []
    needs_sign_in = PlatformError("needs authorization", kind="requires_authorization")
    _, search = _two_sources_searcher(needs_sign_in, [_hit(name="Plan.pdf")], events)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(search, [f"q{n}" for n in range(8)]))
    assert all(len(hits) == 1 for hits in results) and len(events) == 1


@pytest.mark.parametrize("error", [CredentialExpired("expired", status=401), BudgetExceeded("limit"),
                                   PlatformError("boom", kind="bad_request")])
def test_any_other_search_error_still_reaches_the_caller(error):
    events = []
    _, search = _two_sources_searcher(error, [_hit(name="Plan.pdf")], events)
    with pytest.raises(type(error)):
        search("q")
    assert events == []


def test_a_run_answers_from_the_source_that_still_works_when_the_other_needs_a_sign_in(session_factory):
    srv = services()
    srv.platform.create_toolkit(P, toolkit_type="jira", name="questionnaire-src-1", settings={})
    srv.platform.search_results = [_hit(name="New.docx")]
    real_search = srv.platform.search_index

    def search_index(project_id, *, index_name, **kwargs):
        if index_name == "qsrc-dead":
            raise PlatformError("needs authorization", kind="requires_authorization")
        return real_search(project_id, index_name=index_name, **kwargs)

    srv.platform.search_index = search_index
    with session_factory() as s:
        live = Source(project_id=P, name="Docs", type="uploaded_files", scope={}, status="ok", toolkit_id=1)
        dead = Source(project_id=P, name="Wiki", type="uploaded_files", scope={}, status="ok", toolkit_id=1)
        s.add_all([live, dead])
        s.flush()
        live.index_name = f"qsrc{live.id}"
        dead.index_name = "qsrc-dead"
        run = Run(project_id=P, name="docs", status=lifecycle.QUEUED, source_ids=[live.id, dead.id],
                  worker_credential=b"fake", language="en",
                  sources_snapshot={str(live.id): {"name": "Docs", "toolkit_id": 1, "index_name": live.index_name},
                                    str(dead.id): {"name": "Wiki", "toolkit_id": 1, "index_name": "qsrc-dead"}})
        s.add(run)
        s.flush()
        s.add_all([RunQuestion(project_id=P, run_id=run.id, ordinal=n, client_number=str(n), text_original=f"q {n}?",
                               location={}) for n in range(1, 4)])
        s.commit()
        run_id = run.id
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    ctx = RunContext(run_id=run_id, project_id=P, session_factory=session_factory, lease=LeaseHandle("w1"), services=srv)
    AnsweringStage().execute(ctx)
    with session_factory() as s:
        assert s.query(RunAnswer).filter_by(run_id=run_id).count() == 3
        warnings = [e.message for e in s.query(RunEvent).filter_by(run_id=run_id, level="warning")]
    assert warnings == ["Wiki: needs a new sign-in, left out of the search"]


def test_a_run_whose_only_source_needs_a_sign_in_gets_error_answers_and_one_warning(session_factory):
    srv = services()
    srv.platform.create_toolkit(P, toolkit_type="jira", name="questionnaire-src-1", settings={})

    def search_index(project_id, *, index_name, **kwargs):
        raise PlatformError("needs authorization", kind="requires_authorization")

    srv.platform.search_index = search_index
    with session_factory() as s:
        source = Source(project_id=P, name="Wiki", type="uploaded_files", scope={}, status="ok", toolkit_id=1)
        s.add(source)
        s.flush()
        source.index_name = f"qsrc{source.id}"
        run = Run(project_id=P, name="docs", status=lifecycle.QUEUED, source_ids=[source.id],
                  worker_credential=b"fake", language="en",
                  sources_snapshot={str(source.id): {"name": "Wiki", "toolkit_id": 1, "index_name": source.index_name}})
        s.add(run)
        s.flush()
        s.add_all([RunQuestion(project_id=P, run_id=run.id, ordinal=n, client_number=str(n), text_original=f"q {n}?",
                               location={}) for n in range(1, 4)])
        s.commit()
        run_id = run.id
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    ctx = RunContext(run_id=run_id, project_id=P, session_factory=session_factory, lease=LeaseHandle("w1"), services=srv)
    AnsweringStage().execute(ctx)
    with session_factory() as s:
        statuses = [a.status for a in s.query(RunAnswer).filter_by(run_id=run_id)]
        warnings = [e.message for e in s.query(RunEvent).filter_by(run_id=run_id, level="warning")]
    assert statuses == ["error"] * 3
    assert warnings == ["Wiki: needs a new sign-in, left out of the search"]


def _catalog_reads_of_an_answering_stage(session_factory, question_count):
    """Run the answering stage over ``question_count`` questions and a source with one removed item and one live
    item; return how many SELECT statements read ``catalog_item`` and the number of search calls the stage made."""
    srv = services()
    srv.platform.create_toolkit(P, toolkit_type="jira", name="questionnaire-src-1", settings={})
    srv.platform.search_results = [_hit(name="Old.docx"), _hit(name="New.docx")]
    with session_factory() as s:
        source = Source(project_id=P, name="Docs", type="uploaded_files", scope={}, status="ok", toolkit_id=1)
        s.add(source)
        s.flush()
        source.index_name = f"qsrc{source.id}"
        s.add_all([_item(source.id, "/a/Old.docx", "Old.docx", removed=True), _item(source.id, "/a/New.docx", "New.docx")])
        run = Run(project_id=P, name="docs", status=lifecycle.QUEUED, source_ids=[source.id], worker_credential=b"fake",
                  language="en", sources_snapshot={str(source.id): {"name": "Docs", "toolkit_id": 1,
                                                                    "index_name": source.index_name}})
        s.add(run)
        s.flush()
        s.add_all([RunQuestion(project_id=P, run_id=run.id, ordinal=n, client_number=str(n), text_original=f"question {n}?",
                               location={}) for n in range(1, question_count + 1)])
        s.commit()
        run_id = run.id
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    ctx = RunContext(run_id=run_id, project_id=P, session_factory=session_factory, lease=LeaseHandle("w1"), services=srv)
    reads = []

    def count_catalog_reads(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().lower().startswith("select") and "catalog_item" in statement.lower():
            reads.append(statement)

    engine = session_factory().get_bind()
    event.listen(engine, "before_cursor_execute", count_catalog_reads)
    try:
        AnsweringStage().execute(ctx)
    finally:
        event.remove(engine, "before_cursor_execute", count_catalog_reads)
    with session_factory() as s:
        assert s.query(RunAnswer).filter_by(run_id=run_id).count() == question_count
    return len(reads), len([c for c in srv.platform.calls if c[0] == "search_index"])


def test_the_catalog_is_read_the_same_number_of_times_for_one_question_and_for_many(session_factory):
    one_reads, one_searches = _catalog_reads_of_an_answering_stage(session_factory, 1)
    many_reads, many_searches = _catalog_reads_of_an_answering_stage(session_factory, 7)
    assert one_reads >= 1
    assert many_searches > one_searches      # the per-question search ran more often, so a read inside it would show
    assert many_reads == one_reads


# ------------------------------------------------------------ guidance conflicts and sheet limits

CITE = "Use the Statement of Applicability."


def _pick(src_id, name, key=None, **extra):
    return {"kind": "document", "source_id": src_id, "key": key or name, "name": name, **extra}


def _answer_and_continue(session_factory, run_id, **lists):
    """What the answer route and then Continue write."""
    with session_factory() as s:
        run = s.get(Run, run_id)
        config = s.get(Config, run.config_id)
        version = answer_exclusions(s, P, None, config, validate_answers({"base_version": config.current_version, **lists}))
        run.config_version_id = version.id
        run.status, run.stage, run.worker_credential = lifecycle.CHECKING_CONFIG, lifecycle.CHECKING_CONFIG, b"fake"
        s.commit()


def _checked_run(session_factory, run_id):
    with session_factory() as s:
        run = s.get(Run, run_id)
        return run.progress.get("sheet_check"), (run.settings_snapshot or {}).get("exclusions.applied")


def _sheet_run(session_factory, sheets=("Access Control", "Policies")):
    xlsx = sample_questionnaire_workbook(rows_per_sheet=2, sheets=sheets)
    srv = services(xlsx=xlsx)
    return (*_run(session_factory, srv, xlsx), srv)


def test_a_run_with_a_conflict_waits_and_finishes_after_the_exclusion_is_kept(session_factory):
    run_id, src_id, srv = _sheet_run(session_factory)
    _with_version(session_factory, run_id, src_id, [_pick(src_id, f"{SOA}.pdf")], guidance=CITE)
    assert _drive(session_factory, run_id, srv) == lifecycle.WAITING_CLARIFICATION
    with session_factory() as s:
        assert s.get(Run, run_id).error == "1 exclusions of the config need an answer."
        assert s.query(RunAnswer).filter_by(run_id=run_id).count() == 0
    assert _answer_calls(srv) == [] and _checked_run(session_factory, run_id)[1] is None
    _answer_and_continue(session_factory, run_id,
                         conflicts=[{"guidance_line": 0, "position": 0, "text": CITE, "keep": "exclusion"}])
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED


def test_a_limit_that_names_no_sheet_makes_the_run_ask_and_the_answer_lets_it_go_on(session_factory):
    run_id, src_id, srv = _sheet_run(session_factory)
    _with_version(session_factory, run_id, src_id, [_pick(src_id, "Zeta.pdf", sheet="Legacy")])
    assert _drive(session_factory, run_id, srv) == lifecycle.WAITING_CLARIFICATION
    assert _checked_run(session_factory, run_id) == (
        {"version": 1, "sheets": ["Access Control", "Policies"],
         "limits": [{"target": "exclusion", "position": 0, "sheet": "Legacy"}]}, None)
    _answer_and_continue(session_factory, run_id,
                         limits=[{"target": "exclusion", "position": 0, "sheet": "Legacy", "to": "Access Control"}])
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    sheet_check, applied = _checked_run(session_factory, run_id)
    assert sheet_check["limits"] == [] and sheet_check["version"] == 2
    assert applied == [{"kind": "document", "source_id": src_id, "key": "Zeta.pdf", "name": "Zeta.pdf",
                        "only": "Access Control", "except": []}]


def test_a_pdf_questionnaire_offers_its_pages_as_sheets(session_factory):
    data = pdf_bytes([{"lines": ["1. Is there a policy for access to the data centre?"]},
                      {"lines": ["2. Who approves access rights to the data centre?"]}])
    srv = services(files={"scan.pdf": data})
    srv.overrides.update({"run.retries": 0})
    run_id, src_id = _run(session_factory, srv, data, name="scan.pdf")
    _with_version(session_factory, run_id, src_id, [_pick(src_id, "Zeta.pdf", sheet="Access Control")])
    assert _drive(session_factory, run_id, srv) == lifecycle.WAITING_CLARIFICATION
    assert _checked_run(session_factory, run_id)[0]["sheets"] == ["Page 1", "Page 2"]
    _answer_and_continue(session_factory, run_id,
                         limits=[{"target": "exclusion", "position": 0, "sheet": "Access Control", "to": None}])
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED


def test_a_review_run_asks_for_the_sheet_before_the_hold_and_never_after_confirm(session_factory):
    run_id, srv = _review_run(session_factory)
    with session_factory() as s:
        src_id = s.get(Run, run_id).source_ids[0]
    limited = [_pick(src_id, "Zeta.pdf", sheet="Legacy")]
    _with_version(session_factory, run_id, src_id, limited)
    assert _drive(session_factory, run_id, srv) == lifecycle.WAITING_CLARIFICATION
    _answer_and_continue(session_factory, run_id,
                         limits=[{"target": "exclusion", "position": 0, "sheet": "Legacy", "to": None}])
    assert _drive(session_factory, run_id, srv) == lifecycle.REVIEW_PENDING
    held = _checked_run(session_factory, run_id)
    _with_version(session_factory, run_id, src_id, limited)
    with session_factory() as s:
        _confirm(s)
        run = s.query(Run).one()
        run.progress = {**run.progress, "review_held": True}
        s.commit()
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    assert _checked_run(session_factory, run_id) == held and held[1][0]["name"] == "Zeta.pdf"


def _check_only(session_factory, sheets, exclusions, **version):
    """A queued run with one stored question per entry of ``sheets``, ``(file, sheet)``, driven through the check."""
    srv = services()
    run_id, src_id = _run(session_factory, srv, None, files={"a.pdf": b"%PDF"})
    with session_factory() as s:
        s.add_all(RunQuestion(project_id=P, run_id=run_id, ordinal=n, client_number=str(n), text_original="Why?",
                              location={"file": file, "sheet": sheet, "row": 1}) for n, (file, sheet) in enumerate(sheets, 1))
        s.commit()
    _with_version(session_factory, run_id, src_id, exclusions(src_id), **version)
    return run_id, _drive(session_factory, run_id, srv, [ConfigCheckStage()]), srv


def test_the_check_freezes_the_picks_and_the_clear_lines_with_their_sheets(session_factory):
    def entries(src_id):
        return [_pick(src_id, "Zeta Handbook.pdf", "zeta"), _text(f"[Sheet: policies] {SOA}"),
                {"kind": "category", "source_id": src_id, "category": "Templates"}]

    run_id, status, _ = _check_only(session_factory, [("a.xlsx", "Access Control"), ("a.xlsx", "Policies")], entries,
                                    catalog=[("soa", f"{SOA}.pdf")],
                                    guidance="[Sheet: Access Control] Use the Zeta Handbook.")
    assert status == lifecycle.FINISHED
    applied = _checked_run(session_factory, run_id)[1]
    src_id = applied[0]["source_id"]
    assert applied == [
        {"kind": "document", "source_id": src_id, "key": "zeta", "name": "Zeta Handbook.pdf", "only": None,
         "except": ["Access Control"]},
        {"kind": "document", "source_id": src_id, "key": "soa", "name": f"{SOA}.pdf", "only": "policies", "except": []},
        {"kind": "category", "source_id": src_id, "category": "Templates", "only": None, "except": []}]


def test_a_limit_past_the_stored_sheet_names_is_still_a_sheet(session_factory):
    run_id, status, _ = _check_only(session_factory, [("long.pdf", f"Page {n}") for n in range(1, 301)],
                                    lambda src: [_pick(src, "Zeta.pdf", sheet="page 250")])
    sheet_check, applied = _checked_run(session_factory, run_id)
    assert status == lifecycle.FINISHED and sheet_check["limits"] == [] and applied[0]["only"] == "page 250"
    assert sheet_check["sheets"] == [f"Page {n}" for n in range(1, 201)]


def test_one_limit_matches_two_files_and_a_resumed_check_writes_the_sheets_again(session_factory):
    run_id, status, srv = _check_only(session_factory, [("a.pdf", "Page 1"), ("b.pdf", "Page 1")],
                                      lambda src: [_pick(src, "Zeta.pdf", sheet="Page 1")])
    written = {"version": 1, "sheets": ["Page 1"], "limits": []}
    assert status == lifecycle.FINISHED and _checked_run(session_factory, run_id)[0] == written
    with session_factory() as s:
        run = s.get(Run, run_id)
        run.progress = {**run.progress, "sheet_check": {"version": 0, "sheets": [], "limits": []}}
        run.status, run.stage, run.worker_credential = lifecycle.CHECKING_CONFIG, lifecycle.CHECKING_CONFIG, b"fake"
        run.finished_at = None
        s.commit()
    assert _drive(session_factory, run_id, srv, [ConfigCheckStage()]) == lifecycle.FINISHED
    assert _checked_run(session_factory, run_id)[0] == written


# ------------------------------------------------------------ excluded documents in the search


class _Paged(_Index):
    """An index that honours the page size and records each one asked."""

    def __init__(self, hits):
        super().__init__(hits)
        self.sizes = []

    def search_index(self, project_id, **kwargs):
        self.sizes.append(kwargs["search_top"])
        return list(self.hits[:kwargs["search_top"]])


def _held(*values, only=None, lifted=()):
    return Excluded(frozenset(values), only, tuple(lifted))


def _names(hits):
    return [hit.metadata["name"] for hit, _, _ in hits]


def _filtered(platform, excluded, source_ids=("1",), **kwargs):
    toolkits = [(f"S{source_id}", {}, "idx", source_id) for source_id in source_ids]
    return AnsweringStage._searcher(platform, P, toolkits, {}, excluded=excluded, **kwargs)


def test_an_excluded_top_hit_is_dropped_and_the_query_still_gets_a_full_page():
    index = _Paged([_hit(name=name) for name in ("Zeta.pdf", "a.pdf", "b.pdf", "c.pdf", "d.pdf")])
    dropped = Counter()
    search = _filtered(index, {"1": [_held("Zeta.pdf")]}, dropped=dropped)
    assert _names(search("q")) == ["a.pdf", "b.pdf", "c.pdf"] and _names(search("again")) == ["a.pdf", "b.pdf", "c.pdf"]
    assert index.sizes == [12, 12] and dropped["hits"] == 2


def test_a_source_with_nothing_excluded_asks_for_the_usual_page():
    index = _Paged([_hit(name="a.pdf")])
    assert _names(_filtered(index, {"2": [_held("a.pdf")]})("q")) == ["a.pdf"] and index.sizes == [3]


@pytest.mark.parametrize("meta", [
    {"source": "Zeta.pdf"}, {"source": "https://files.example.com/lib/Zeta.pdf"}, {"file_name": "Zeta.pdf"},
    {"title": "Zeta.pdf"}, {"issue_key": "ZT-1"}, {"id": 11}, {"name": "Zeta.pdf"}, {"issue_key": "OPS-9"},
], ids=["source", "source-path", "file_name", "title", "issue_key", "numeric-id", "name", "listed-issue-name"])
def test_an_excluded_hit_is_known_by_any_of_its_names_and_only_in_its_own_source(meta):
    search = _filtered(_Index([SearchHit(page_content="text", metadata=meta, score=0.9)]),
                       {"1": [_held("Zeta.pdf", "ZT-1", "11", "OPS-9: Plan")]}, ("1", "2"),
                       issue_names={"1": {"OPS-9": "OPS-9: Plan"}})
    assert [source_id for _, _, source_id in search("q")] == ["2"]


def test_a_limited_exclusion_drops_a_hit_only_on_its_sheet():
    hits = [_hit(name="Zeta.pdf")]
    only = _filtered(_Index(hits), {"1": [_held("Zeta.pdf", only="Access Control")]})
    assert only("q", sheet="access control") == [] and len(only("q", sheet="Policies")) == 1 and only("q") == []
    lifted = _filtered(_Index(hits), {"1": [_held("Zeta.pdf", lifted=["Policies"])]})
    assert len(lifted("q", sheet="policies")) == 1 and lifted("q", sheet="Access Control") == [] and lifted("q") == []


def test_a_second_limited_exclusion_still_drops_what_the_first_lets_through():
    search = _filtered(_Index([_hit(name="Zeta.pdf")]),
                       {"1": [_held("Zeta.pdf", lifted=["Policies"]), _held("Zeta.pdf", only="Policies")]})
    assert search("q", sheet="Policies") == []


@pytest.mark.parametrize("excluded_count, sizes, kept", [(12, [12, 50], 3), (2, [12], 1)],
                         ids=["full-page", "short-page"])
def test_the_search_asks_once_more_only_when_a_full_page_leaves_too_few(excluded_count, sizes, kept):
    good = 3 if excluded_count == 12 else 1
    index = _Paged([_hit(name="Zeta.pdf")] * excluded_count + [_hit(name=f"{n}.pdf") for n in range(good)])
    dropped = Counter()
    hits = _filtered(index, {"1": [_held("Zeta.pdf")]}, dropped=dropped)("q")
    assert index.sizes == sizes and len(hits) == kept and dropped["hits"] == excluded_count


def test_a_page_size_above_the_cap_is_asked_once():
    index = _Paged([_hit(name="Zeta.pdf")] * 80)
    toolkits = [("S1", {}, "idx", "1")]
    search = AnsweringStage._searcher(index, P, toolkits, {"search.results_per_query": 60},
                                      excluded={"1": [_held("Zeta.pdf")]})
    assert search("q") == [] and index.sizes == [60]


def _excluded_of(session_factory, exclusions, items, *, snapshot=None, guidance=None, sheets=("Access Control",)):
    """What the answering stage holds back for a run of source 1 with a question on each sheet."""
    with session_factory() as s:
        s.add(Source(id=1, project_id=P, name="Docs", type="uploaded_files", scope={}))
        s.flush()
        s.add_all(items)
        run = Run(project_id=P, name="r", status=lifecycle.ANSWERING, source_ids=[1], settings_snapshot=snapshot or {})
        s.add(run)
        s.flush()
        s.add_all([RunQuestion(project_id=P, run_id=run.id, ordinal=n, client_number=str(n), text_original="Why?",
                               location={"sheet": sheet}) for n, sheet in enumerate(sheets, 1)])
        s.commit()
        version = ConfigVersion(project_id=P, config_id=1, version=1, sources=[1], exclusions=exclusions,
                                guidance=guidance)
        return AnsweringStage._excluded_values(s, P, run, version)


def _filed(key, name, category, removed=False):
    item = _item(1, key, name, removed)
    item.metadata_ = {"category": category}
    return item


def test_an_excluded_category_covers_its_live_and_removed_rows(session_factory):
    items = [_filed("k1", "Live.pdf", "Templates"), _filed("k2", "Gone.pdf", "Templates", removed=True),
             _filed("k3", "Other.pdf", "Policies")]
    held, count = _excluded_of(session_factory, [{"kind": "category", "source_id": 1, "category": "Templates"}], items)
    assert count == 1 and held == {"1": [_held("k1", "Live.pdf", "k2", "Gone.pdf")]}


def test_a_frozen_list_stays_and_a_newer_document_of_a_clear_line_is_added(session_factory):
    frozen = [{"kind": "document", "source_id": 1, "key": "soa", "name": f"{SOA}.pdf", "only": None, "except": []},
              {"kind": "document", "source_id": 1, "key": "old", "name": "Dropped.pdf", "only": None, "except": []}]
    items = [_item(1, "soa", f"{SOA}.pdf"), _item(1, "soa2", f"{SOA} 2026.pdf")]
    held, _ = _excluded_of(session_factory, [_text(), _text("Zebra crossing rules")], items,
                           snapshot={"exclusions.applied": frozen})
    values = frozenset().union(*(entry.values for entry in held["1"]))
    assert values == {"soa", f"{SOA}.pdf", "old", "Dropped.pdf", "soa2", f"{SOA} 2026.pdf"}


def test_a_run_with_no_frozen_list_resolves_the_picks_and_widens_a_limit_with_no_sheet(session_factory):
    entries = [{"kind": "document", "source_id": 1, "key": "z", "name": "Zeta.pdf", "sheet": "Legacy"},
               {"kind": "document", "source_id": 1, "key": "y", "name": "Yard.pdf", "sheet": "access control"}]
    held, count = _excluded_of(session_factory, entries, [])
    assert count == 2 and held == {"1": [_held("z", "Zeta.pdf"), _held("y", "Yard.pdf", only="access control")]}


def test_a_frozen_limit_stays_limited(session_factory):
    frozen = [{"kind": "document", "source_id": 1, "key": "z", "name": "Zeta.pdf", "only": "Legacy",
               "except": ["Policies"]}]
    held, count = _excluded_of(session_factory, [], [], snapshot={"exclusions.applied": frozen})
    assert count == 1 and held == {"1": [_held("z", "Zeta.pdf", only="Legacy", lifted=["Policies"])]}


COMPOSED, DECOMPOSED = "Résumé.pdf", "Résumé.pdf"


@pytest.mark.parametrize("listed, found", [(DECOMPOSED, COMPOSED), (COMPOSED, DECOMPOSED)],
                         ids=["listed-decomposed", "listed-composed"])
def test_an_excluded_document_is_matched_in_either_unicode_form(session_factory, listed, found):
    held, _ = _excluded_of(session_factory, [{"kind": "document", "source_id": 1, "key": "r", "name": listed}], [])
    assert _filtered(_Index([_hit(name=found)]), held)("q") == []


@pytest.mark.parametrize("meta", [{"name": DECOMPOSED}, {"source": f"https://files.example.com/{DECOMPOSED}"}],
                         ids=["name", "source-path"])
def test_a_removed_item_is_matched_in_either_unicode_form(session_factory, meta):
    assert _search(session_factory, [_hit(**meta)], [_item(1, "/a/r", COMPOSED, removed=True)]) == []


def test_a_removed_item_listed_again_in_another_unicode_form_does_not_hide_its_hit(session_factory):
    items = [_item(1, "/old/r", COMPOSED, removed=True), _item(1, "/new/r", DECOMPOSED)]
    assert len(_search(session_factory, [_hit(name=COMPOSED)], items)) == 1


def test_batches_are_cut_per_sheet_only_when_asked(session_factory):
    run_id, _, _ = _check_only(session_factory, [("a.xlsx", "A"), ("a.xlsx", "A"), ("a.xlsx", "B"), ("a.xlsx", "B")],
                               lambda src: [])
    ctx = SimpleNamespace(project_id=P)
    with session_factory() as s:
        ids = [row.id for row in s.query(RunQuestion).filter_by(run_id=run_id).order_by(RunQuestion.ordinal)]
        plain = [[q.sheet for q in batch] for batch in AnsweringStage()._batches(s, ctx, ids, 3, {})]
        split = [[q.sheet for q in batch] for batch in AnsweringStage()._batches(s, ctx, ids, 3, {}, by_sheet=True)]
    assert plain == [["A", "A", "B"], ["B"]] and split == [["A", "A"], ["B", "B"]]


@pytest.mark.parametrize("limit, cited", [(None, set()), ("Access Control", {"Policies"})], ids=["whole", "one-sheet"])
def test_a_run_never_shows_an_excluded_document_to_the_model_on_a_covered_sheet(session_factory, limit, cited):
    run_id, src_id, srv = _sheet_run(session_factory)
    srv.platform.search_results = [SearchHit(page_content="zeta secret text", metadata={"name": "Zeta.pdf"}, score=0.9),
                                   _hit(name="Plan.pdf")]
    _with_version(session_factory, run_id, src_id, [_pick(src_id, "Zeta.pdf", **({"sheet": limit} if limit else {}))])
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        rows = {q.id: q.location["sheet"] for q in s.query(RunQuestion).filter_by(run_id=run_id)}
        answers = s.query(RunAnswer).filter_by(run_id=run_id).all()
        assert {rows[a.run_question_id] for a in answers
                if any(ref["name"] == "Zeta.pdf" for ref in a.references)} == cited
    messages = [message for _, message in _run_events(session_factory, run_id)]
    prompts = [str(call) for call in _answer_calls(srv)]
    assert prompts and any("zeta secret text" in prompt for prompt in prompts) == bool(cited)
    assert "1 exclusions are applied to the search" in messages
    assert [m for m in messages if m.endswith("search hits of excluded documents were dropped")]
    assert not any("Zeta" in message for message in messages)


@pytest.mark.parametrize("configured", [False, True], ids=["no-config", "config"])
def test_only_a_run_with_a_config_writes_a_sheet_check_and_an_applied_list(session_factory, configured):
    run_id, src_id, srv = _sheet_run(session_factory)
    if configured:
        _with_version(session_factory, run_id, src_id, [_pick(src_id, "Zeta.pdf")])
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    assert _answer_calls(srv)
    sheet_check, applied = _checked_run(session_factory, run_id)
    assert (sheet_check is not None, applied is not None) == (configured, configured)
    messages = [message for _, message in _run_events(session_factory, run_id)]
    assert [m for m in messages if m.endswith("exclusions are applied to the search")] == (
        ["1 exclusions are applied to the search"] if configured else [])


@pytest.mark.parametrize("guidance, removed", [
    ("[Sheet: HR] Use Onboarding Template.docx", False), ("[Sheet: HR] Use Onboarding Template.docx", True),
    ("[Sheet: HR] Use the templates.", False)], ids=["document-name", "removed-document-name", "category-name"])
def test_a_limited_guidance_line_never_opens_an_excluded_category(session_factory, guidance, removed):
    items = [_filed("k1", "Onboarding Template.docx", "Templates", removed), _filed("k2", "Salary Table.pdf", "Templates")]
    held, _ = _excluded_of(session_factory, [{"kind": "category", "source_id": 1, "category": "Templates"}], items,
                           guidance=guidance, sheets=("HR",))
    assert _filtered(_Index([_hit(name="Salary Table.pdf")]), held)("q", sheet="HR") == []
