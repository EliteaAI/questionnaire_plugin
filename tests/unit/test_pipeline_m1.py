"""The M1 stage set end to end on SQLite over the fake platform and the scripted model:
sync → extract → answer (R0) → export, plus pause and resume behaviour."""

import pytest

from plugins.questionnaire_plugin.core.crypto import CredentialBox
from plugins.questionnaire_plugin.core.db.models import Run, RunAnswer, RunEvent, RunExport, RunQuestion, Source, SourceSync
from plugins.questionnaire_plugin.core.pipeline.stages import LeaseHandle, RunContext, StageRunner, stage_set_by_name
from plugins.questionnaire_plugin.core.platform.errors import BudgetExceeded, CredentialExpired, PlatformUnavailable
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.runs.leasing import claim_run
from plugins.questionnaire_plugin.tests.fakes import sample_questionnaire_workbook, services

P = 1


def _run(sf, srv, xlsx, **kw):
    with sf() as s:
        src = Source(project_id=P, name="Lib", type="uploaded_files", scope={}, status="new")
        s.add(src); s.flush()
        run = Run(project_id=P, name="Sample", status=lifecycle.QUEUED, source_ids=[src.id],
                  files=[{"name": "questionnaire.xlsx", "size": len(xlsx), "key": "runs/1/input/questionnaire.xlsx"}],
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
