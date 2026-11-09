import datetime as dt
import io
import os
from types import SimpleNamespace

import openpyxl
import pytest

from plugins.questionnaire_plugin.core.db.models import (
    Evaluation, GoldQuestion, GoldSet, Run, RunAnswer, RunQuestion,
)
from plugins.questionnaire_plugin.core.evaluation.gold import (
    GoldError, GoldRow, compare_gold_files, load_gold_set, parse_gold_workbook, parse_locations,
)
from plugins.questionnaire_plugin.core.evaluation.scorer import evaluate, render_report, score_references
from plugins.questionnaire_plugin.core.platform.llm import FakeLlmClient
from plugins.questionnaire_plugin.core.platform.roles import StaticRoleResolver
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.tests.conftest import make_plugin_app

SECRET = "proxy-secret-proxy-secret"
ADMIN, EDITOR, VIEWER, STRANGER = 10, 11, 12, 13
P1, P2 = 1, 2
NOW = dt.datetime(2026, 11, 9, tzinfo=dt.timezone.utc)
REAL_0704 = ("/private/tmp/claude-501/-Users-romanmitusov-Documents-Work--claude/2fdd80b2-0eb8-4a5b-8c69-a6cd6d6461e4/"
             "scratchpad/corpus/main/repo/policy_qa/Brind_processed_FINAL_20260704_185844.xlsx")

HEADER = [None, None, "7/2024", "1/2025", "Question", "Evaluation", "Comment", "Evidence", "Where"]


def gold_workbook(extra_rows=()) -> bytes:
    wb = openpyxl.Workbook()
    wb.active.title = "Instructions"
    wb.active.append(["how to fill this in"])
    vendor = wb.create_sheet("Vendor")
    vendor.append(HEADER)
    vendor.append(["1. Service Management"])                        # section row: no question
    vendor.append(["req", "Basic", "1.1.", "K01.001_P[1]", "Is the handbook reviewed?", "Completed",
                 "Yes, annually.", "Doc_A.pdf ;; Doc_B.pdf", "page 3-5, 23-24 ;; Section 4.5.2"])
    vendor.append(["req", "Basic", "1.2.", "K01.002_P[1]", "Is there a weekend helpdesk?", "Not found", "no_info_found",
                 None, None])
    vendor.append(["req", "Basic", "1.3.", "K01.003_P[1]", "Are invoices sent monthly?", "Completed", "Yes, on the first working day.",
                 "Billing.pdf", "Appendix D.2"])
    for row in extra_rows:
        vendor.append(row)
    site = wb.create_sheet("Site")
    site.append(HEADER)
    site.append(["req", "Alap", "1.1.", "K01.001_P[1]", "Kérdés?", "Megvalósult", None, None, None])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ----------------------------------------------------------------------------- gold


def test_parse_locations():
    assert parse_locations("page 3-5, 23-24") == ([3, 4, 5, 23, 24], [])
    assert parse_locations("Section 4.5.2") == ([], ["4.5.2"])
    assert parse_locations("Appendix D.2") == ([], ["Appendix D.2"])
    assert parse_locations("p. 7; Section 2") == ([7], ["2"])
    assert parse_locations("Sections 4, 5") == ([], ["4", "5"])
    assert parse_locations("12") == ([12], [])
    assert parse_locations("") == ([], [])


def test_parse_gold_workbook():
    rows = parse_gold_workbook(gold_workbook())
    assert [(r.group, r.client_number) for r in rows] == [
        ("Vendor", "K01.001_P[1]"), ("Vendor", "K01.002_P[1]"), ("Vendor", "K01.003_P[1]"), ("Site", "K01.001_P[1]")]
    first, no_info, appendix, site = rows
    assert first.text == "Is the handbook reviewed?" and first.approved_answer == "Yes, annually."
    assert first.acceptable_references == [
        {"name": "Doc_A.pdf", "pages": [3, 4, 5, 23, 24], "sections": []},
        {"name": "Doc_B.pdf", "pages": [], "sections": ["4.5.2"]},
    ]
    assert no_info.is_no_info and no_info.approved_answer == "no_info_found" and no_info.acceptable_references == []
    assert appendix.acceptable_references[0]["sections"] == ["Appendix D.2"] and not appendix.is_no_info
    assert site.approved_answer is None and not site.is_no_info


def test_no_info_is_case_insensitive():
    rows = parse_gold_workbook(gold_workbook([["r", "B", "1", "K9", "Q?", "x", "  No_Info_Found ", None, None]]))
    assert rows[3].approved_answer == "no_info_found" and rows[3].is_no_info


def test_unreadable_workbook_is_refused():
    with pytest.raises(GoldError):
        parse_gold_workbook(b"not a workbook")


def test_load_gold_set_is_project_scoped(session_factory):
    with session_factory() as s:
        gold = load_gold_set(s, P1, "Sample", gold_workbook(), "d")
        s.commit()
        questions = s.query(GoldQuestion).filter_by(gold_set_id=gold.id).order_by(GoldQuestion.id).all()
        assert gold.project_id == P1 and len(questions) == 4
        assert all(q.project_id == P1 for q in questions)
        assert questions[0].acceptable_references[0] == {
            "name": "Doc_A.pdf", "pages": [3, 4, 5, 23, 24], "sections": [], "group": "Vendor"}
        assert questions[1].acceptable_references[0]["group"] == "Vendor"       # group kept without evidence
        assert questions[1].approved_answer == "no_info_found"
        assert questions[3].approved_answer is None


def test_compare_gold_files():
    def row(num, answer, refs=None, group="Vendor"):
        return GoldRow(num, group, "q", answer, refs or [])
    a = [row("1", "Yes, annually.", [{"name": "A.pdf", "pages": [1], "sections": []}]), row("2", "no_info_found"),
         row("3", "Same"), row("4", "only a"), row("1", "other group", group="Office")]
    b = [row("1", "yes annually"), row("2", "Some answer"), row("3", "same"), row("5", "only b"),
         row("1", "other group", group="Office")]
    result = compare_gold_files(a, b)
    assert result["common"] == 4 and result["only_in_a"] == 1 and result["only_in_b"] == 1
    assert result["answers_differ"] == 2      # K1 punctuation differs, K2
    assert result["references_differ"] == 1   # K1 has refs only in a
    assert result["no_info_in_a_only"] == 1 and result["no_info_in_b_only"] == 0


# --------------------------------------------------------------------------- scorer


def test_score_references():
    acceptable = [{"name": "Handbook.pdf", "pages": [3, 4]}, {"name": "Other.pdf", "pages": []},
                  {"name": None, "pages": [], "group": "X"}]
    ref = lambda name, page=None: {"name": name, "page_number": page}
    assert score_references([ref("/docs/handbook.PDF", 3)], acceptable) == {"doc_hit": True, "page_hit": True, "n_refs": 1}
    assert score_references([ref("Handbook.pdf", 9)], acceptable) == {"doc_hit": True, "page_hit": False, "n_refs": 1}
    assert score_references([ref("Handbook.pdf", "4")], acceptable)["page_hit"] is True
    assert score_references([ref("Other.pdf", 99)], acceptable)["page_hit"] is True      # no pages: doc hit counts
    assert score_references([ref("Nope.pdf", 3)], acceptable) == {"doc_hit": False, "page_hit": False, "n_refs": 1}
    assert score_references([], acceptable) == {"doc_hit": False, "page_hit": False, "n_refs": 0}
    assert score_references([ref("Handbook.pdf", 3)], [{"name": None}])["doc_hit"] is False


def _gold(num, answer, refs=(), group="Vendor", text="q"):
    return SimpleNamespace(client_number=num, text=text, approved_answer=answer,
                           acceptable_references=[{**r, "group": group} for r in refs] or [{"name": None, "group": group}])


def _pair(num, status, *, refs=(), flags=(), text="the answer", group="Vendor"):
    question = SimpleNamespace(client_number=num, group=group)
    if status is None:
        return question, None
    return question, SimpleNamespace(status=status, answer_en=text, references=list(refs), flags=list(flags))


HANDBOOK = {"name": "Handbook.pdf", "pages": [3], "sections": []}


def test_evaluate_metrics():
    gold = [_gold("1", "A", [HANDBOOK]), _gold("2", "B", [HANDBOOK]), _gold("3", "no_info_found"),
            _gold("4", "no_info_found"), _gold("5", "E"), _gold("9", "unmatched gold")]
    pairs = [
        _pair("1", "answered", refs=[{"name": "handbook.pdf", "page_number": 3}], flags=["long"]),
        _pair("2", "not_found", text=None),                   # false not found
        _pair("3", "not_found", text=None),                   # agreement
        _pair("4", "suggested", refs=[{"name": "x.pdf", "page_number": 1}]),   # false positive
        _pair("5", None),                                     # pending: matched, not covered
        _pair(" 77 ", "answered"),                            # unmatched run
    ]
    scores = evaluate(gold, pairs)
    assert scores["version"] == 1
    assert (scores["matched"], scores["unmatched_gold"], scores["unmatched_run"]) == (5, 1, 1)
    assert scores["coverage"] == pytest.approx(1 / 3, abs=1e-3)      # gold with answers: 1, 2, 5
    assert scores["not_found_agreement"] == 0.5
    assert scores["false_not_found"] == 1 and scores["false_positive"] == 1
    assert scores["reference_doc_accuracy"] == 1.0 and scores["reference_page_accuracy"] == 1.0
    assert scores["flag_rate"] == pytest.approx(1 / 5, abs=1e-3)      # five of six questions have an answer
    assert scores["status_histogram"] == {"answered": 2, "not_found": 2, "suggested": 1, "pending": 1}
    assert "correctness" not in scores


def test_evaluate_matches_on_group_when_numbers_repeat():
    gold = [_gold("1", "english", group="Office"), _gold("1", "hungarian", group="Site")]
    scores = evaluate(gold, [_pair("1", "answered", group="Site")])
    assert scores["matched"] == 1 and scores["unmatched_gold"] == 1
    assert evaluate(gold, [_pair("1", "answered", group="OTHER")])["matched"] == 0   # ambiguous: not guessed


def test_page_miss_lowers_page_accuracy_only():
    gold = [_gold("1", "A", [HANDBOOK])]
    scores = evaluate(gold, [_pair("1", "answered", refs=[{"name": "Handbook.pdf", "page_number": 8}])])
    assert scores["reference_doc_accuracy"] == 1.0 and scores["reference_page_accuracy"] == 0.0


def test_judge_scores_and_errors():
    gold = [_gold("1", "A", text="Q1"), _gold("2", "B", text="Q2"), _gold("3", "no_info_found")]
    pairs = [_pair("1", "answered"), _pair("2", "answered"), _pair("3", "not_found", text=None)]
    judge = FakeLlmClient(['{"score": 2, "reason": "same"}'])
    scores = evaluate(gold, pairs, judge=judge, judge_model="judge-x")
    c = scores["correctness"]
    assert c["judged"] == 2 and c["correctness_mean"] == 1.0 and c["correctness_histogram"] == {"0": 0, "1": 0, "2": 2}
    assert c["details"][0] == {"client_number": "1", "score": 2, "reason": "same"} and c["judge_model"] == "judge-x"
    system, user = judge.calls[0]
    assert system["role"] == "system" and "Score correctness" in system["content"]
    assert "Q1" in user["content"] and "Approved answer:\nA" in user["content"] and "the answer" in user["content"]
    assert len(evaluate(gold, pairs, judge=FakeLlmClient(['{"score": 1, "reason": "r"}']), max_judge=1)
              ["correctness"]["details"]) == 1

    bad = evaluate(gold, pairs, judge=FakeLlmClient(['{"score": 7}']))["correctness"]
    assert bad["judged"] == 0 and bad["judge_errors"] == 2 and bad["correctness_mean"] is None
    failing = evaluate(gold, pairs, judge=FakeLlmClient(fail_with=RuntimeError("down")))["correctness"]
    assert failing["judge_errors"] == 2 and failing["details"] == []


def test_render_report():
    scores = evaluate([_gold("1", "A", [HANDBOOK])], [_pair("1", "answered")],
                      judge=FakeLlmClient(['{"score": 1, "reason": "r"}']), judge_model="m")
    text = render_report(scores, run=SimpleNamespace(id=5, name="Baseline"), gold_set=SimpleNamespace(id=2, name="Sample"),
                         config={"model": "answer-x", "prompt_versions": [1], "search": {"cut_off": 0.1}})
    assert "| Coverage" in text and "100.0%" in text and "Correctness" in text and "50.0%" in text
    assert '"model": "answer-x"' in text and '"cut_off": 0.1' in text and "Baseline" in text


# ------------------------------------------------------------------------------- API


@pytest.fixture
def api(session_factory, sqlite_url):
    settings = Settings(database_url=sqlite_url, ui_host_shared_secret=SECRET)
    roles = StaticRoleResolver({(P1, ADMIN): ["admin"], (P1, EDITOR): ["editor"], (P1, VIEWER): ["viewer"],
                                (P2, ADMIN): ["admin"]})
    app, module = make_plugin_app(session_factory, settings, roles)
    return app.test_client(), module


def hdr(user, project=P1):
    return {"X-User-Id": str(user), "X-Project-Id": str(project), "X-Questionnaire-Proxy-Secret": SECRET}


def upload(client, user=ADMIN, project=P1, name="Sample", data=None, filename="gold.xlsx"):
    return client.post("/backend/gold-sets", headers=hdr(user, project), content_type="multipart/form-data",
                       data={"file": (io.BytesIO(data if data is not None else gold_workbook()), filename), "name": name})


def make_run(session_factory):
    with session_factory() as s:
        run = Run(project_id=P1, name="Baseline", status="finished", settings_snapshot={"search": {"cut_off": 0.1}})
        s.add(run)
        s.flush()
        q1 = RunQuestion(project_id=P1, run_id=run.id, ordinal=1, client_number="K01.001_P[1]", text_original="a",
                         group="Vendor")
        q2 = RunQuestion(project_id=P1, run_id=run.id, ordinal=2, client_number="K01.002_P[1]", text_original="b",
                         group="Vendor")
        s.add_all([q1, q2])
        s.flush()
        s.add(RunAnswer(project_id=P1, run_id=run.id, run_question_id=q1.id, status="answered", answer_en="Yes.",
                        references=[{"name": "Doc_A.pdf", "page_number": 4}], model="m1", prompt_version=3,
                        created_at=NOW))
        s.add(RunAnswer(project_id=P1, run_id=run.id, run_question_id=q2.id, status="not_found", created_at=NOW))
        s.commit()
        return run.id


def test_gold_set_upload_and_authz(api):
    client, _module = api
    created = upload(client)
    assert created.status_code == 201
    body = created.get_json()
    assert body["name"] == "Sample" and body["question_count"] == 4
    for user in (EDITOR, VIEWER, STRANGER):
        assert upload(client, user=user).status_code == 403
        assert client.get("/backend/gold-sets", headers=hdr(user)).status_code == 403
        assert client.get(f"/backend/gold-sets/{body['id']}", headers=hdr(user)).status_code == 403
    assert client.get(f"/backend/gold-sets/{body['id']}", headers=hdr(ADMIN, P2)).status_code == 404
    assert client.get("/backend/gold-sets", headers=hdr(ADMIN, P2)).get_json() == {"items": []}
    listing = client.get("/backend/gold-sets", headers=hdr(ADMIN)).get_json()["items"]
    assert [(g["id"], g["question_count"]) for g in listing] == [(body["id"], 4)]
    detail = client.get(f"/backend/gold-sets/{body['id']}", headers=hdr(ADMIN)).get_json()
    assert detail["question_count"] == 4 and detail["questions"][0]["client_number"] == "K01.001_P[1]"
    assert detail["questions"][0]["acceptable_references"][0]["name"] == "Doc_A.pdf"


def test_gold_set_upload_validation(api):
    client, _module = api
    assert upload(client, name="").status_code == 400
    assert upload(client, name="x" * 256).status_code == 400
    assert upload(client, filename="gold.csv").status_code == 400
    assert upload(client, data=b"junk").status_code == 400
    no_file = client.post("/backend/gold-sets", headers=hdr(ADMIN), data={"name": "x"})
    assert no_file.status_code == 400


def test_evaluation_api(api, session_factory):
    client, _module = api
    gold_id = upload(client).get_json()["id"]
    run_id = make_run(session_factory)
    post = lambda payload, user=ADMIN, project=P1: client.post("/backend/evaluations", json=payload,
                                                               headers=hdr(user, project))
    created = post({"gold_set_id": gold_id, "run_id": run_id})
    assert created.status_code == 201
    body = created.get_json()
    assert body["gold_set_id"] == gold_id and body["run_id"] == run_id
    scores = body["scores"]
    assert scores["matched"] == 2 and scores["coverage"] == 1.0 and scores["not_found_agreement"] == 1.0
    assert scores["reference_doc_accuracy"] == 1.0 and scores["reference_page_accuracy"] == 1.0
    assert scores["unmatched_gold"] == 2 and scores["status_histogram"] == {"answered": 1, "not_found": 1}

    assert client.get(f"/backend/evaluations/{body['id']}", headers=hdr(ADMIN)).get_json()["scores"] == scores
    assert len(client.get(f"/backend/evaluations?run_id={run_id}", headers=hdr(ADMIN)).get_json()["items"]) == 1
    assert client.get("/backend/evaluations?run_id=999", headers=hdr(ADMIN)).get_json() == {"items": []}
    assert client.get("/backend/evaluations?run_id=x", headers=hdr(ADMIN)).status_code == 400

    for user in (EDITOR, VIEWER, STRANGER):
        assert post({"gold_set_id": gold_id, "run_id": run_id}, user=user).status_code == 403
        assert client.get(f"/backend/evaluations/{body['id']}", headers=hdr(user)).status_code == 403
    assert post({"gold_set_id": gold_id, "run_id": run_id}, user=ADMIN, project=P2).status_code == 404
    assert client.get(f"/backend/evaluations/{body['id']}", headers=hdr(ADMIN, P2)).status_code == 404
    assert client.get("/backend/evaluations", headers=hdr(ADMIN, P2)).get_json() == {"items": []}
    assert post({"gold_set_id": gold_id + 50, "run_id": run_id}).status_code == 404
    assert post({"gold_set_id": gold_id, "run_id": run_id, "extra": 1}).status_code == 400
    assert post({"gold_set_id": "1", "run_id": run_id}).status_code == 400
    assert post({"gold_set_id": gold_id, "run_id": run_id, "judge": "yes"}).status_code == 400


def test_evaluation_with_judge_hook(api, session_factory):
    client, module = api
    gold_id = upload(client).get_json()["id"]
    run_id = make_run(session_factory)
    payload = {"gold_set_id": gold_id, "run_id": run_id, "judge": True}
    assert client.post("/backend/evaluations", json=payload, headers=hdr(ADMIN)).status_code == 400   # no hook
    module.llm_client = lambda project_id: FakeLlmClient(['{"score": 2, "reason": "same"}'])
    response = client.post("/backend/evaluations", json=payload, headers=hdr(ADMIN))
    assert response.status_code == 201
    correctness = response.get_json()["scores"]["correctness"]
    assert correctness["judged"] == 1 and correctness["correctness_mean"] == 1.0 and correctness["judge_model"] == "fake-model"


# ------------------------------------------------------------------------- real file


@pytest.mark.skipif(not os.path.exists(REAL_0704), reason="real gold file not available")
def test_real_gold_file_counts():
    with open(REAL_0704, "rb") as handle:
        rows = parse_gold_workbook(handle.read())
    by_group = {}
    for row in rows:
        by_group.setdefault(row.group, []).append(row)
    assert {g: len(r) for g, r in by_group.items()} == {"EPAM": 896, "AACS": 1252, "CCTV": 1252}
    assert sum(r.is_no_info for r in by_group["EPAM"]) == 104
    assert sum(r.is_no_info for r in by_group["AACS"]) == 177
    assert all(r.approved_answer is None for r in by_group["CCTV"])
