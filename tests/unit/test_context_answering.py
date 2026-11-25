"""Contexts in the answering engine and stage: prompt text, the context-only suggestion, the frozen run snapshot."""

import json

import pytest

from plugins.questionnaire_plugin.core.answering.engine import (
    CONTEXT_ONLY_FLAG, CONTEXT_ONLY_REASON, QuestionInput, R0Engine,
)
from plugins.questionnaire_plugin.core.contexts import service
from plugins.questionnaire_plugin.core.db.models import (
    Config, ConfigVersion, Context, ContextVersion, Run, RunAnswer, RunEvent, RunQuestion,
)
from plugins.questionnaire_plugin.core.pipeline.answering import AnsweringStage
from plugins.questionnaire_plugin.core.pipeline.stages import LeaseHandle, RunContext, stage_set_by_name
from plugins.questionnaire_plugin.core.platform.client import SearchHit
from plugins.questionnaire_plugin.core.platform.llm import FakeLlmClient
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.runs.leasing import claim_run
from plugins.questionnaire_plugin.core.runs.settings_store import set_setting
from plugins.questionnaire_plugin.tests.fakes import sample_questionnaire_workbook, services
from plugins.questionnaire_plugin.tests.unit.test_pipeline_m1 import _drive, _run

UNDERSTANDING = json.dumps({"items": [{"question_id": 1, "queries": ["support hours"]}]})
PROMPTS = {"prompt.understanding": "u", "prompt.answering": "a"}
HIT = [(SearchHit("Support runs from 8 to 18.", {"name": "Handbook.pdf", "page": 1, "chunk_id": "c1"}, 0.9), None)]


def answer(evidence, status="answered", context_only=False):
    return json.dumps({"answers": [{"question_id": 1, "status": status, "answer_en": "Eight to six.", "evidence": evidence,
                                    "context_only": context_only}]})


def run_engine(responses, *, hits, context, retries=0):
    llm = FakeLlmClient(responses)
    engine = R0Engine(llm, lambda query: list(hits), PROMPTS, {"search.rephrase_retries": retries})
    out = engine.answer_batch([QuestionInput(1, "Q1", "When is support open?", "Vendor", "sheet note", context)])
    return out.results[0], llm


def test_context_reaches_both_prompts_as_background_not_evidence():
    result, llm = run_engine([UNDERSTANDING, answer([1])], hits=HIT, context="Overall context:\nAcme runs support.")
    understanding, answering = (call[-1]["content"] for call in llm.calls)
    assert "Acme runs support." in understanding and "Acme runs support." in answering
    assert "Run context" not in understanding and "context: " not in answering
    assert "not evidence" in llm.calls[1][0]["content"] and "never cite" in llm.calls[1][0]["content"]
    assert result.status == "answered" and result.flags == []


def test_answer_rules_let_a_background_fact_become_a_context_only_suggestion():
    _, llm = run_engine([UNDERSTANDING, answer([1])], hits=HIT, context="Acme is the company name.")
    system = llm.calls[1][0]["content"]
    assert "exception to any rule above that allows only evidence" in system
    assert '"suggested", "evidence": [] and "context_only": true' in system
    assert "Use \"not_found\" only when neither the evidence nor the background text answers" in system
    assert "not evidence" in system and "never cite" in system


@pytest.mark.parametrize("hits,context,evidence,context_only,status,flag", [
    (HIT, "background", [], True, "suggested", CONTEXT_ONLY_FLAG),
    (HIT, "background", [], False, "not_found", "no_reference"),
    (HIT, None, [], True, "not_found", "no_reference"),
    (HIT, "background", [1], True, "answered", None),
])
def test_context_only_answer_is_a_suggestion_without_a_reference(hits, context, evidence, context_only, status, flag):
    result, _ = run_engine([UNDERSTANDING, answer(evidence, context_only=context_only)], hits=hits, context=context)
    assert result.status == status
    assert (flag in result.flags) if flag else (CONTEXT_ONLY_FLAG not in result.flags)
    if status == "suggested":
        assert result.references == [] and result.not_found_reason == CONTEXT_ONLY_REASON


def test_no_hits_and_no_context_asks_the_model_nothing_to_answer():
    result, llm = run_engine([UNDERSTANDING], hits=[], context=None)
    assert result.status == "not_found" and len(llm.calls) == 1     # only the understanding call


def test_no_hits_with_context_makes_one_answer_call_on_the_last_try():
    understanding_calls = 2
    responses = [UNDERSTANDING] * understanding_calls + [answer([], status="suggested", context_only=True)]
    result, llm = run_engine(responses, hits=[], context="background", retries=1)
    answer_calls = [c for c in llm.calls if "Evidence: none" in c[-1]["content"]]
    assert len(answer_calls) == 1 and len(llm.calls) == 3
    assert result.status == "suggested" and CONTEXT_ONLY_FLAG in result.flags


def test_no_hits_last_try_asks_the_model_only_about_questions_with_context():
    understanding = json.dumps({"items": [{"question_id": 1, "queries": ["a"]}, {"question_id": 2, "queries": ["b"]}]})
    responses = [understanding, understanding, answer([], status="suggested", context_only=True)]
    llm = FakeLlmClient(responses)
    engine = R0Engine(llm, lambda query: [], PROMPTS, {"search.rephrase_retries": 1})
    out = engine.answer_batch([QuestionInput(1, "Q1", "Opening hours of support?", "Vendor", None, "background"),
                               QuestionInput(2, "Q2", "Name of the data centre?", "Vendor", None, None)])
    first, second = out.results
    answer_prompts = [c[-1]["content"] for c in llm.calls if "Evidence: none" in c[-1]["content"]]
    assert len(answer_prompts) == 1
    assert "Opening hours of support?" in answer_prompts[0] and "Name of the data centre?" not in answer_prompts[0]
    assert first.status == "suggested" and CONTEXT_ONLY_FLAG in first.flags
    assert second.status == "not_found" and second.not_found_reason == "no evidence found after rephrasing the search queries"


def test_no_hits_with_context_and_a_not_found_reply_stays_not_found():
    responses = [UNDERSTANDING, UNDERSTANDING, json.dumps({"answers": [{"question_id": 1, "status": "not_found"}]})]
    result, _ = run_engine(responses, hits=[], context="background", retries=1)
    assert result.status == "not_found" and CONTEXT_ONLY_FLAG not in result.flags


# ------------------------------------------------------------------ the stage


def answering_run(session_factory, rows=2, extra_context="Run level text."):
    """A run whose questions are extracted and whose next stage is answering."""
    xlsx = sample_questionnaire_workbook(rows_per_sheet=rows, sheets=("Vendor",))
    srv = services(xlsx=xlsx)
    run_id, _ = _run(session_factory, srv, xlsx, extra_context=extra_context)
    assert _drive(session_factory, run_id, srv, stage_set_by_name("m1")[:2]) == lifecycle.FINISHED
    with session_factory() as s:
        run = s.get(Run, run_id)
        run.status, run.stage, run.worker_credential = lifecycle.ANSWERING, "answering", b"x"
        s.commit()
    return run_id, srv


def attach(session_factory, run_id, text, name="Glossary"):
    with session_factory() as s:
        context = service.create_context(s, 1, 7, {"name": name, "text": text})
        version_id = s.query(ContextVersion).filter_by(context_id=context.id).one().id
        for question in s.query(RunQuestion).filter_by(run_id=run_id):
            question.context_version_ids = [version_id]
        s.commit()
        return context.id


def test_stage_freezes_the_snapshot_and_sends_every_level_to_the_model(session_factory):
    run_id, srv = answering_run(session_factory)
    attach(session_factory, run_id, "Acme means Acme Corp.")
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        snapshot = s.get(Run, run_id).context_snapshot
        assert snapshot["run"] == "Run level text." and snapshot["limit"] == 30000
        assert [t["text"] for t in snapshot["texts"].values()] == ["Acme means Acme Corp."]
        assert s.query(RunAnswer).filter_by(run_id=run_id).count() == 2
    answer_calls = [c[-1]["content"] for c in srv.llm.calls if "Evidence:" in c[-1]["content"]]
    assert answer_calls and all("Acme means Acme Corp." in text and "Run level text." in text for text in answer_calls)


def test_resumed_run_keeps_the_texts_it_started_with(session_factory):
    run_id, srv = answering_run(session_factory)
    context_id = attach(session_factory, run_id, "First text.")
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    ctx = RunContext(run_id=run_id, project_id=1, session_factory=session_factory, lease=LeaseHandle("w1"), services=srv)
    first = AnsweringStage._context_snapshot(ctx, 30000)
    with session_factory() as s:
        service.update_context(s, 1, s.get(Context, context_id), {"text": "Edited later."})
        # A rebuild would now find no attachment and a different limit, so only the stored snapshot can give the old values.
        for question in s.query(RunQuestion).filter_by(run_id=run_id):
            question.context_version_ids = []
        s.commit()
    again = AnsweringStage._context_snapshot(ctx, 5000)
    assert first["limit"] == 30000 and [t["text"] for t in first["texts"].values()] == ["First text."]
    assert again == first and again["limit"] == 30000 and "Edited later." not in json.dumps(again)


def attach_overall(session_factory, run_id, text):
    """Name a new context in the overall level of the config version the run uses."""
    with session_factory() as s:
        context = service.create_context(s, 1, 7, {"name": "Overall", "text": text})
        version_id = s.query(ContextVersion).filter_by(context_id=context.id).one().id
        config = Config(project_id=1, name="Standard", current_version=1)
        s.add(config)
        s.flush()
        config_version = ConfigVersion(project_id=1, config_id=config.id, version=1, overall_context_version_ids=[version_id],
                                       group_contexts=[], created_at=service.utcnow())
        s.add(config_version)
        s.flush()
        s.get(Run, run_id).config_version_id = config_version.id
        s.commit()


def test_stage_warns_once_when_an_overall_context_is_shortened(session_factory):
    run_id, srv = answering_run(session_factory, rows=1)
    attach_overall(session_factory, run_id, "w" * 5000)
    with session_factory() as s:
        set_setting(s, 1, "context.max_chars_per_question", 2000, 7)
        s.commit()
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        warnings = [e.message for e in s.query(RunEvent).filter_by(run_id=run_id, level="warning")]
        snapshot = s.get(Run, run_id).context_snapshot
        question_id = s.query(RunQuestion).filter_by(run_id=run_id).one().id
    assert snapshot["limit"] == 2000 and "overall" in snapshot["questions"][str(question_id)]["cut"]
    assert len(warnings) == 1 and warnings[0].startswith("the context of 1 question was shortened")
    assert "sent whole" not in warnings[0]


def test_stage_warns_when_a_question_context_is_sent_whole_over_the_limit(session_factory):
    run_id, srv = answering_run(session_factory, rows=2, extra_context="r" * 2500)
    with session_factory() as s:
        set_setting(s, 1, "context.max_chars_per_question", 2000, 7)
        s.commit()
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        warnings = [e.message for e in s.query(RunEvent).filter_by(run_id=run_id, level="warning")]
    assert len(warnings) == 1
    assert "2 questions are sent whole although it passes the limit of 2000" in warnings[0] and "shortened" not in warnings[0]
