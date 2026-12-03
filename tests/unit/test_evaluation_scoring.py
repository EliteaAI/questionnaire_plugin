"""The scores of an evaluation: grades, reference rule, gaps, groups, worst questions, review sample, compare."""

import datetime as dt
import json
import re
from types import SimpleNamespace

import pytest
from plugins.questionnaire_plugin.core.db.models import (
    Evaluation,
    GoldQuestion,
    GoldSet,
    Run,
    RunAnswer,
    RunQuestion,
)
from plugins.questionnaire_plugin.core.defaults import default_for
from plugins.questionnaire_plugin.core.evaluation import scorer
from plugins.questionnaire_plugin.core.evaluation.compare import (
    CompareError,
    compare_evaluations,
)
from plugins.questionnaire_plugin.core.evaluation.scorer import (
    evaluate,
    evaluate_run,
    render_report,
    score_references,
)
from plugins.questionnaire_plugin.core.platform.llm import FakeLlmClient

P1 = 1


def _gold(num, answer, refs=(), group="Vendor", text="q"):
    return SimpleNamespace(client_number=num, text=text, approved_answer=answer,
                           acceptable_references=[{**r, "group": group} for r in refs] or [{"name": None, "group": group}])


def _pair(num, status, *, refs=(), flags=(), text="the answer", group="Vendor"):
    question = SimpleNamespace(client_number=num, group=group)
    if status is None:
        return question, None
    return question, SimpleNamespace(status=status, answer_en=text, references=list(refs), flags=list(flags))


class ByQuestion:
    """A judge that grades by the question text of the user message, so each answer has its own grade."""

    model = "fake-model"

    def __init__(self, grades):
        self.grades = grades
        self.calls = []

    def complete_json(self, messages, model=None, **_kwargs):
        self.calls.append(messages)
        question = messages[1]["content"].split("\n")[1]
        return {"score": self.grades[question], "reason": f"grade for {question}"}, SimpleNamespace()


HANDBOOK = {"name": "Handbook.pdf", "pages": [3, 4, 5], "sections": ["4.5.2"]}


# ------------------------------------------------------------------------------ grades


def test_three_judged_answers_give_a_count_and_a_share_per_grade_and_a_rubric_fingerprint():
    gold = [_gold(str(i), "A", text=f"Q{i}") for i in (1, 2, 3)]
    pairs = [_pair(str(i), "answered") for i in (1, 2, 3)]
    scores = evaluate(gold, pairs, judge=ByQuestion({"Q1": 2, "Q2": 1, "Q3": 0}), judge_model="m")
    c = scores["correctness"]
    assert (c["correct"], c["partly_correct"], c["wrong"]) == (1, 1, 1)
    assert c["correct_rate"] == c["partly_correct_rate"] == c["wrong_rate"] == pytest.approx(0.3333, abs=1e-4)
    assert re.fullmatch(r"[0-9a-f]{12}", c["rubric_sha"])
    assert c["correctness_mean"] == 0.5 and c["correctness_histogram"] == {"0": 1, "1": 1, "2": 1}


def test_a_judge_that_fails_every_call_gives_no_grade_share():
    scores = evaluate([_gold("1", "A")], [_pair("1", "answered")], judge=FakeLlmClient(fail_with=RuntimeError("down")))
    c = scores["correctness"]
    assert c["judged"] == 0 and c["judge_errors"] == 1
    assert c["correct_rate"] is None and c["wrong_rate"] is None and scores["sample"] == []


def test_the_judge_prompt_names_the_three_grades_and_keeps_the_output_format():
    prompt = default_for("prompt.judge")
    assert "Correct" in prompt and "Partly correct" in prompt and "Wrong" in prompt
    assert "Score correctness" in prompt and '{"score": <0|1|2>' in prompt


def test_a_gap_and_an_intended_not_found_are_never_sent_to_the_judge():
    gold = [_gold("1", "A", text="Q1"), _gold("2", None, text="Q2"), _gold("3", "no_info_found", text="Q3")]
    pairs = [_pair("1", "answered"), _pair("2", "answered"), _pair("3", "answered")]
    judge = ByQuestion({"Q1": 2})
    scores = evaluate(gold, pairs, judge=judge)
    assert scores["correctness"]["judged"] == 1 and len(judge.calls) == 1


# ------------------------------------------------------------------------ references


def _ref(name, page=None, **extra):
    return {"name": name, "page_number": page, **extra}


def test_a_page_within_one_of_an_acceptable_page_is_a_hit_and_two_away_is_a_miss():
    acceptable = [HANDBOOK]
    assert score_references([_ref("Handbook.pdf", 2)], [{**HANDBOOK, "sections": []}])["ref_hits"] == 1
    assert score_references([_ref("Handbook.pdf", 6)], [{**HANDBOOK, "sections": []}])["ref_hits"] == 1
    assert score_references([_ref("Handbook.pdf", 1)], [{**HANDBOOK, "sections": []}])["ref_hits"] == 0
    assert score_references([_ref("Handbook.pdf", 7)], [{**HANDBOOK, "sections": []}])["ref_hits"] == 0
    # the answer-level page check stays exact
    assert score_references([_ref("Handbook.pdf", 6)], acceptable)["page_hit"] is False


def test_a_cited_section_equals_an_acceptable_section_after_the_word_section_and_edge_dots():
    acceptable = [{"name": "Policy.pdf", "pages": [], "sections": ["Section 4.5.2"]}, {"name": "Other.pdf", "pages": [9]}]
    by_number = lambda value: score_references([_ref("Policy.pdf", 99, section_number=value)], acceptable)["ref_hits"]
    assert by_number("4.5.2") == 1 and by_number("SECTION 4.5.2.") == 1 and by_number(" 4.5.2 ") == 1
    assert by_number("4.5") == 0 and by_number("4.5.2.1") == 0 and by_number(None) == 0
    by_title = score_references([_ref("Policy.pdf", None, section_title="Section 4.5.2")], acceptable)
    assert by_title["ref_hits"] == 1


def test_a_page_miss_with_a_section_hit_counts_and_another_document_with_the_right_page_does_not():
    assert score_references([_ref("Handbook.pdf", 40, section_number="4.5.2")], [HANDBOOK])["ref_hits"] == 1
    assert score_references([_ref("Other.pdf", 3)], [HANDBOOK]) == {
        "doc_hit": False, "page_hit": False, "n_refs": 1, "ref_hits": 0, "ref_total": 1}


def test_a_cited_reference_without_a_page_number_hits_only_when_the_entry_accepts_any_page():
    assert score_references([_ref("Handbook.pdf")], [HANDBOOK])["ref_hits"] == 0
    assert score_references([_ref("Handbook.pdf")], [{"name": "Handbook.pdf", "pages": [], "sections": []}])["ref_hits"] == 1
    assert score_references([_ref("Handbook.pdf", "x")], [HANDBOOK])["ref_hits"] == 0


def test_reference_accuracy_counts_each_cited_reference_not_each_answer():
    gold = [_gold("1", "A", [HANDBOOK])]
    refs = [_ref("Handbook.pdf", 4), _ref("Handbook.pdf", 40), _ref("Unknown.pdf", 1)]
    scores = evaluate(gold, [_pair("1", "answered", refs=refs)])
    # one of three cited references is acceptable: the page 40 reference and the unknown document both miss
    assert scores["reference_accuracy"] == pytest.approx(0.3333, abs=1e-4) and scores["references_cited"] == 3
    assert scores["reference_doc_accuracy"] == 1.0


def test_either_of_two_acceptable_documents_counts_and_a_wrong_grade_still_gives_no_correct_share():
    gold = [_gold("1", "A", [{"name": "Doc_A.pdf", "pages": [], "sections": []},
                              {"name": "Doc_B.pdf", "pages": [], "sections": []}], text="Q1")]
    pairs = [_pair("1", "answered", refs=[_ref("Doc_B.pdf", 7)])]
    scores = evaluate(gold, pairs, judge=ByQuestion({"Q1": 0}))
    assert scores["reference_accuracy"] == 1.0 and scores["correctness"]["correct_rate"] == 0.0
    assert scores["items"][0]["reference_hit"] is True and scores["items"][0]["outcome"] == "wrong"


# ----------------------------------------------------------------------------- gaps


def test_gaps_stay_out_of_coverage_and_the_not_found_rates_and_are_counted():
    gold = [_gold("1", None), _gold("2", ""), _gold("3", "A"), _gold("4", "no_info_found")]
    pairs = [_pair("1", "answered"), _pair("2", "not_found", text=None), _pair("3", "answered"),
             _pair("4", "not_found", text=None)]
    scores = evaluate(gold, pairs)
    assert scores["gold_gaps"] == 2 and scores["gaps_answered"] == 1
    assert scores["gold_with_answer"] == 1 and scores["coverage"] == 1.0
    assert scores["gold_no_info"] == 1 and scores["not_found_agreement"] == 1.0
    assert scores["false_not_found"] == 0 and scores["false_positive"] == 0


def test_an_intended_not_found_that_the_app_answers_is_a_false_positive_and_a_gap_that_it_answers_is_not():
    gold = [_gold("1", "no_info_found"), _gold("2", None)]
    scores = evaluate(gold, [_pair("1", "answered"), _pair("2", "answered")])
    assert scores["false_positive"] == 1 and scores["gaps_answered"] == 1
    outcomes = {i["client_number"]: i["outcome"] for i in scores["items"]}
    assert outcomes == {"1": "false_positive", "2": "gap"}
    assert [w["client_number"] for w in scores["worst"]] == ["1"]


def test_a_group_with_only_gap_rows_is_unscored_with_its_question_count():
    gold = [_gold("1", "A", group="Vendor"), _gold("2", None, group="Vendor"), _gold("1", None, group="Site"),
            _gold("2", None, group="Site"), _gold("3", "", group="Site")]
    scores = evaluate(gold, [])
    assert scores["unscored_groups"] == [{"group": "Site", "questions": 3}]
    assert scores["groups"] == {"Vendor": {"questions": 2, "scored": 1, "gaps": 1},
                                "Site": {"questions": 3, "scored": 0, "gaps": 3}}


def test_the_question_count_of_a_gold_set_with_no_questions_is_empty_not_an_error():
    scores = evaluate([], [])
    assert scores["groups"] == {} and scores["unscored_groups"] == [] and scores["worst"] == []
    assert scores["coverage"] is None and scores["reference_accuracy"] is None


# ----------------------------------------------------------------------- worst and items


def test_worst_lists_the_bad_outcomes_in_a_fixed_order_and_at_most_twenty():
    gold = [_gold("w", "A", text="Qw"), _gold("p", "no_info_found"), _gold("n", "A", text="Qn"),
            _gold("c", "A", text="Qc"), _gold("r", "A", [HANDBOOK], text="Qr"), _gold("o", "A", text="Qo")]
    pairs = [_pair("o", "answered"), _pair("r", "answered", refs=[_ref("Handbook.pdf", 90)]), _pair("c", "answered"),
             _pair("n", "not_found", text=None), _pair("p", "answered"), _pair("w", "answered")]
    judge = ByQuestion({"Qw": 0, "Qc": 1, "Qr": 2, "Qo": 2})
    scores = evaluate(gold, pairs, judge=judge)
    assert [(w["client_number"], w["outcome"]) for w in scores["worst"]] == [
        ("w", "wrong"), ("p", "false_positive"), ("n", "false_not_found"), ("c", "partly_correct"),
        ("r", "reference_miss")]
    assert next(i for i in scores["items"] if i["client_number"] == "o")["outcome"] == "ok"
    assert scores["worst"][0]["text"] == "Qw" and scores["worst"][0]["grade"] == "Wrong"

    many = [_gold(str(i), "A") for i in range(30)]
    scores = evaluate(many, [_pair(str(i), "not_found", text=None) for i in range(30)])
    assert len(scores["worst"]) == 20 and len(scores["items"]) == 30


def test_items_stop_at_the_cap_and_say_so(monkeypatch):
    monkeypatch.setattr(scorer, "MAX_DETAILS", 3)
    gold = [_gold(str(i), "A") for i in range(4)]
    scores = evaluate(gold, [_pair(str(i), "answered") for i in range(4)])
    assert len(scores["items"]) == 3 and scores["items_truncated"] is True
    assert evaluate(gold[:3], [_pair(str(i), "answered") for i in range(3)])["items_truncated"] is False


def test_an_unanswered_matched_question_has_no_result_and_is_not_bad():
    scores = evaluate([_gold("1", "A")], [_pair("1", None)])
    assert scores["items"][0]["outcome"] == "no_result" and scores["worst"] == []


# ---------------------------------------------------------------------------- sample


def _judged_set(count):
    gold = [_gold(str(i), "answer", text=f"Q{i}") for i in range(count)]
    pairs = [_pair(str(i), "answered", text="x" * 900) for i in range(count)]
    return gold, pairs, ByQuestion({f"Q{i}": i % 3 for i in range(count)})


def test_sixty_judged_items_give_fifty_in_the_sample_the_same_on_a_second_call_and_cut_texts():
    gold, pairs, judge = _judged_set(60)
    first = evaluate(gold, pairs, judge=judge, sample_seed=7)["sample"]
    again = evaluate(gold, pairs, judge=judge, sample_seed=7)["sample"]
    other = evaluate(gold, pairs, judge=judge, sample_seed=8)["sample"]
    assert len(first) == 50 and first == again and first != other
    assert all(len(item["answer"]) == 500 for item in first)
    assert set(first[0]) == {"group", "client_number", "question", "approved_answer", "answer", "grade", "reason"}
    assert first[0]["grade"] in ("Correct", "Partly correct", "Wrong")


def test_a_sample_size_of_zero_gives_none_and_a_size_over_the_judged_count_gives_all_of_them():
    gold, pairs, judge = _judged_set(6)
    assert evaluate(gold, pairs, judge=judge, sample_size=0)["sample"] == []
    assert len(evaluate(gold, pairs, judge=judge, sample_size=200)["sample"]) == 6
    assert len(evaluate(gold, pairs, judge=judge, sample_size=500)["sample"]) == 6
    assert evaluate(gold, pairs, judge=judge, sample_size=-4)["sample"] == []
    assert evaluate(gold, pairs)["sample"] == []


def test_two_evaluations_that_judged_different_questions_share_their_picks():
    gold, pairs, judge = _judged_set(40)
    full = evaluate(gold, pairs, judge=judge, sample_seed=3, sample_size=10)["sample"]
    # the second evaluation judged only some of the questions: the picks that both judged are the same ones
    partial = evaluate(gold, pairs, judge=judge, sample_seed=3, sample_size=40, max_judge=25)["sample"]
    shared = [item["client_number"] for item in full if item["client_number"] in {p["client_number"] for p in partial}]
    order = [item["client_number"] for item in partial]
    assert shared and [n for n in order if n in shared][:len(shared)] == shared


def test_the_scores_are_json_text():
    gold, pairs, judge = _judged_set(3)
    json.dumps(evaluate(gold, pairs, judge=judge))


# --------------------------------------------------------------------------- compare


def _scores(grades, rubric="abc", version=2):
    gold = [_gold(str(i), "A", text=f"Q{i}") for i in range(len(grades))]
    pairs = [_pair(str(i), "answered") for i in range(len(grades))]
    scores = evaluate(gold, pairs, judge=ByQuestion({f"Q{i}": g for i, g in enumerate(grades)}))
    scores["correctness"]["rubric_sha"] = rubric
    scores["version"] = version
    return scores


def test_compare_gives_metric_rows_with_a_change_and_the_questions_that_got_better_or_worse():
    a, b = _scores([2, 1, 0, 2]), _scores([2, 2, 2, 0])
    result = compare_evaluations({"gold_set_id": 1, "scores": a}, {"gold_set_id": 1, "scores": b})
    rows = {row["key"]: row for row in result["metrics"]}
    assert rows["correct_rate"]["a"] == 0.5 and rows["correct_rate"]["b"] == 0.75 and rows["correct_rate"]["change"] == 0.25
    assert rows["gold_gaps"]["change"] == 0 and rows["not_found_agreement"]["change"] is None
    questions = result["questions"]
    assert (questions["better"], questions["worse"], questions["same"]) == (2, 1, 1)
    assert [(r["client_number"], r["change"]) for r in questions["rows"]] == [("1", "better"), ("2", "better"), ("3", "worse")]
    assert result["notes"] == []


def test_compare_notes_a_changed_rubric_and_reads_a_version_one_score_as_missing_values():
    a, b = _scores([2], rubric="aaa"), _scores([2], rubric="bbb")
    notes = compare_evaluations({"gold_set_id": 1, "scores": a}, {"gold_set_id": 1, "scores": b})["notes"]
    assert any("judge prompt differs" in note for note in notes)
    old = {"version": 1, "coverage": 0.5, "correctness": {"correctness_mean": 0.5}}
    result = compare_evaluations({"gold_set_id": 1, "scores": old}, {"gold_set_id": 1, "scores": b})
    rows = {row["key"]: row for row in result["metrics"]}
    assert rows["correct_rate"]["a"] is None and rows["correct_rate"]["change"] is None
    assert rows["coverage"]["a"] == 0.5 and rows["coverage"]["b"] == 1.0
    assert any("older evaluation" in note for note in result["notes"])
    assert result["questions"] == {"better": 0, "worse": 0, "same": 0, "only_a": 0, "only_b": 1, "rows": []}


def test_compare_refuses_two_gold_sets_and_accepts_empty_scores():
    with pytest.raises(CompareError):
        compare_evaluations({"gold_set_id": 1, "scores": {}}, {"gold_set_id": 2, "scores": {}})
    empty = compare_evaluations({"gold_set_id": 1, "scores": None}, {"gold_set_id": 1, "scores": {}})
    assert all(row["change"] is None for row in empty["metrics"])


# ---------------------------------------------------------------------- evaluate_run


def _finished_run(session, number="K1"):
    run = Run(project_id=P1, name="R", status="finished", settings_snapshot={})
    session.add(run)
    session.flush()
    question = RunQuestion(project_id=P1, run_id=run.id, ordinal=1, client_number=number, text_original="a", group="G")
    session.add(question)
    session.flush()
    session.add(RunAnswer(project_id=P1, run_id=run.id, run_question_id=question.id, status="answered", answer_en="Yes.",
                          is_final=True, created_at=dt.datetime(2026, 11, 9, tzinfo=dt.UTC)))
    session.flush()
    return run


def test_a_second_evaluation_of_one_gold_set_links_the_first_and_another_gold_set_does_not(session_factory):
    with session_factory() as s:
        gold = GoldSet(project_id=P1, name="g")
        other = GoldSet(project_id=P1, name="h")
        s.add_all([gold, other])
        s.flush()
        for gold_set in (gold, other):
            s.add(GoldQuestion(project_id=P1, gold_set_id=gold_set.id, client_number="K1", text="Q", approved_answer="A",
                               acceptable_references=[{"name": None, "pages": [], "sections": [], "group": "G"}]))
        s.flush()
        run = _finished_run(s)
        first, _ = evaluate_run(s, P1, gold.id, run)
        second, _ = evaluate_run(s, P1, gold.id, run)
        elsewhere, _ = evaluate_run(s, P1, other.id, run)
        s.commit()
        assert first.compared_to_evaluation_id is None
        assert second.compared_to_evaluation_id == first.id
        assert elsewhere.compared_to_evaluation_id is None
        assert s.get(Evaluation, second.id).scores["sample_seed"] == gold.id


# ----------------------------------------------------------------------------- report


def test_the_report_shows_grades_gaps_unscored_groups_worst_questions_sample_and_the_comparison():
    gold = [_gold("1", "A", [HANDBOOK], text="Q1"), _gold("2", None, group="Site"), _gold("3", "A", text="Q3 | pipe")]
    pairs = [_pair("1", "answered", refs=[_ref("Handbook.pdf", 4)]), _pair("2", "answered", group="Site"),
             _pair("3", "answered")]
    previous = _scores([0, 0])
    scores = evaluate(gold, pairs, judge=ByQuestion({"Q1": 2, "Q3 | pipe": 0}), judge_model="m", sample_seed=1)
    text = render_report(scores, run=SimpleNamespace(id=5, name="Run"), gold_set=SimpleNamespace(id=2, name="Gold"),
                         config={}, previous=previous)
    assert "| Gap (not scored) | 1 | 1 answered by the app |" in text
    assert "| Reference accuracy (cited references that are acceptable) | 100.0% | 1 cited |" in text
    assert "## Groups with no scored question" in text and "- Site: 1 questions" in text
    assert "## Worst questions" in text and "Q3 / pipe" in text
    assert "## Review sample (2 judged answers, seed 1)" in text
    assert "## Comparison with the previous evaluation" in text and "| Correct |" in text
    plain = render_report(scores, run=SimpleNamespace(id=5, name="Run"), gold_set=SimpleNamespace(id=2, name="Gold"), config={})
    assert "## Comparison" not in plain
