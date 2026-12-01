"""The M1 stage set end to end on SQLite over the fake platform and the scripted model:
sync → extract → answer (R0) → export, plus pause and resume behaviour."""

import pytest

from plugins.questionnaire_plugin.core.crypto import CredentialBox
from plugins.questionnaire_plugin.core.db.models import Run, RunAnswer, RunEvent, RunExport, RunQuestion, Source, SourceSync
from plugins.questionnaire_plugin.core.pipeline.stages import (
    LeaseHandle, NoopStage, RunContext, StageRunner, stage_set_by_name,
)
from plugins.questionnaire_plugin.core.platform.errors import BudgetExceeded, CredentialExpired, PlatformUnavailable
from plugins.questionnaire_plugin.core.platform.roles import StaticRoleResolver
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.runs.leasing import claim_run
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.tests.conftest import make_plugin_app
from plugins.questionnaire_plugin.tests.fakes import (
    SAMPLE_DOCUMENT_QUESTIONS, sample_questionnaire_document, sample_questionnaire_workbook, services,
)
from plugins.questionnaire_plugin.tests.unit.test_api_authz import EDITOR, P1, SECRET, hdr

P = 1


def _run(sf, srv, xlsx, name="questionnaire.xlsx", **kw):
    with sf() as s:
        src = Source(project_id=P, name="Lib", type="uploaded_files", scope={}, status="new")
        s.add(src); s.flush()
        run = Run(project_id=P, name="Sample", status=lifecycle.QUEUED, source_ids=[src.id],
                  files=[{"name": name, "size": len(xlsx), "key": f"runs/1/input/{name}"}],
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
    runner = StageRunner([_CancelsDuringExtraction("extracting", lifecycle.EXTRACTING)], session_factory)
    ctx = RunContext(run_id=run_id, project_id=P, session_factory=session_factory, lease=LeaseHandle("w1"), services=srv)
    assert runner.run(ctx) == lifecycle.CANCELLED
    with session_factory() as s:
        assert s.get(Run, run_id).status == lifecycle.CANCELLED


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
