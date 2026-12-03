"""Evaluation routes and command line: gold upload through the bucket, preview, mapping, sample size, compare."""

import datetime as dt
import io
import json

import openpyxl
import pytest
from plugins.questionnaire_plugin.core.db.models import (
    Evaluation,
    GoldSet,
    Run,
    RunAnswer,
    RunQuestion,
)
from plugins.questionnaire_plugin.core.evaluation import cli
from plugins.questionnaire_plugin.core.platform.errors import PlatformError
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.platform.llm import FakeLlmClient
from plugins.questionnaire_plugin.core.platform.roles import StaticRoleResolver
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.routes import evaluation as evaluation_routes
from plugins.questionnaire_plugin.tests.conftest import make_plugin_app

SECRET = "proxy-secret-proxy-secret"
ADMIN, OTHER_ADMIN, EDITOR = 10, 14, 11
P1, P2 = 1, 2
BUCKET = "questionnaire-1-runs"
NOW = dt.datetime(2026, 11, 9, tzinfo=dt.UTC)
# a row of the default layout: number in D, question in E, answer in G, documents in H, locations in I
DEFAULT_ROWS = [
    [None, None, None, "K1", "Is the handbook reviewed?", "Completed", "Yes, annually.", "Doc_A.pdf", "page 4"],
    [None, None, None, "K2", "Is there a weekend helpdesk?", "Not found", "Not found", None, None],
]


def workbook(rows=DEFAULT_ROWS, header_rows=1, first_sheet="Instructions", sheet="Vendor") -> bytes:
    wb = openpyxl.Workbook()
    wb.active.title = first_sheet
    wb.active.append(["how to fill this in"])
    data = wb.create_sheet(sheet)
    for _ in range(header_rows):
        data.append(["header"])
    for row in rows:
        data.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture
def platform():
    return FakePlatformClient()


@pytest.fixture
def api(session_factory, sqlite_url, platform):
    settings = Settings(database_url=sqlite_url, ui_host_shared_secret=SECRET)
    roles = StaticRoleResolver({(P1, ADMIN): ["admin"], (P1, OTHER_ADMIN): ["admin"], (P1, EDITOR): ["editor"],
                                (P2, ADMIN): ["admin"]})
    app, module = make_plugin_app(session_factory, settings, roles, platform=platform)
    return app.test_client(), module


def hdr(user=ADMIN, project=P1):
    return {"X-User-Id": str(user), "X-Project-Id": str(project), "X-Questionnaire-Proxy-Secret": SECRET}


def put_file(platform, data, name="gold.xlsx", user=ADMIN):
    platform.ensure_bucket(P1, BUCKET)
    platform.upload_artifact(P1, BUCKET, f"gold/{user}/{name}", data)


def stored(platform):
    return sorted(platform.buckets[P1].get(BUCKET, {}))


def create(client, body, user=ADMIN, project=P1):
    return client.post("/backend/gold-sets", json=body, headers=hdr(user, project))


def make_run(session_factory, name="Baseline", answered=("K1", "K2")):
    with session_factory() as s:
        run = Run(project_id=P1, name=name, status="finished")
        s.add(run)
        s.flush()
        for ordinal, number in enumerate(answered, start=1):
            question = RunQuestion(project_id=P1, run_id=run.id, ordinal=ordinal, client_number=number,
                                   text_original="q", group="Vendor")
            s.add(question)
            s.flush()
            s.add(RunAnswer(project_id=P1, run_id=run.id, run_question_id=question.id, status="answered",
                            answer_en="Yes.", references=[{"name": "Doc_A.pdf", "page_number": 4}], created_at=NOW))
        s.commit()
        return run.id


def load_gold(client, platform, rows=DEFAULT_ROWS):
    put_file(platform, workbook(rows))
    return create(client, {"name": "Sample", "file": "gold.xlsx"}).get_json()["id"]


# ------------------------------------------------------------------------------ upload


def test_the_uploads_route_gives_the_bucket_descriptor_with_the_prefix_of_the_user_and_creates_the_bucket(api, platform):
    client, _module = api
    response = client.post("/backend/gold-sets/uploads", headers=hdr())
    assert response.status_code == 200
    assert response.get_json() == {"bucket": BUCKET, "path": f"/api/v2/artifacts/artifacts/default/{P1}/{BUCKET}",
                                   "prefix": f"gold/{ADMIN}/", "field": "file"}
    assert BUCKET in platform.buckets[P1]
    assert client.post("/backend/gold-sets/uploads", headers=hdr(OTHER_ADMIN)).get_json()["prefix"] == "gold/14/"


def test_the_uploads_route_answers_a_fixed_text_when_the_platform_fails(api, platform):
    client, _module = api
    platform.fail_with = PlatformError("internal detail", kind="unavailable")
    platform.fail_on = {"ensure_bucket"}
    response = client.post("/backend/gold-sets/uploads", headers=hdr())
    assert response.status_code == 502 and "internal detail" not in response.get_data(as_text=True)


# ---------------------------------------------------------------------------- JSON create


def test_a_gold_file_in_the_bucket_loads_and_is_deleted_afterwards(api, platform, session_factory):
    client, _module = api
    put_file(platform, workbook())
    response = create(client, {"name": "Sample", "file": "gold.xlsx", "description": "first"})
    assert response.status_code == 201
    assert response.get_json()["question_count"] == 2
    assert stored(platform) == []
    with session_factory() as s:
        assert s.query(GoldSet).one().description == "first"


def test_a_mapping_in_the_json_body_reads_another_layout(api, platform):
    client, _module = api
    rows = [["K1", "Question one", "Answer one", "Doc_A.pdf", "p. 2", "Team A"]]
    put_file(platform, workbook(rows, header_rows=2, first_sheet="Only"), name="other.xlsx")
    mapping = {"sheets": ["Vendor"], "header_row": 2, "number": "A", "question": "B", "answer": "C",
               "documents": "D", "locations": "E", "group": "F"}
    response = create(client, {"name": "Other", "file": "other.xlsx", "mapping": mapping})
    assert response.status_code == 201 and response.get_json()["question_count"] == 1


def test_a_refused_file_answers_400_with_the_text_of_the_loader_and_is_deleted_too(api, platform):
    client, _module = api
    put_file(platform, b"not a workbook")
    response = create(client, {"name": "Bad", "file": "gold.xlsx"})
    assert response.status_code == 400 and "readable" in response.get_json()["error"]
    assert stored(platform) == []


def test_a_bad_mapping_answers_400_with_a_fixed_text_and_the_file_is_deleted(api, platform):
    client, _module = api
    put_file(platform, workbook())
    response = create(client, {"name": "Sample", "file": "gold.xlsx", "mapping": {"nope": 1}})
    assert response.status_code == 400 and response.get_json()["error"] == "unknown key in the mapping"
    assert stored(platform) == []


@pytest.mark.parametrize("body", [
    {"name": "x"},                                           # no file key
    {"name": "x", "file": None},
    {"name": "x", "file": ["gold.xlsx"]},                    # a list where a name is expected
    {"name": "x", "file": "gold.csv"},
    {"name": "x", "file": "dir/gold.xlsx"},
    {"name": "x", "file": "..\\gold.xlsx"},
    {"name": "x", "file": "a..xlsx"},
    {"name": "x", "file": "g" * 256 + ".xlsx"},
    {"name": "", "file": "gold.xlsx"},
    {"name": "n" * 256, "file": "gold.xlsx"},
    {"name": 5, "file": "gold.xlsx"},
    {"name": "x", "file": "gold.xlsx", "extra": 1},
    {"name": "x", "file": "gold.xlsx", "description": "d" * 2001},
    {"name": "x", "file": "gold.xlsx", "description": 7},
])
def test_a_bad_create_body_answers_400_and_never_touches_the_bucket(api, platform, body):
    client, _module = api
    put_file(platform, workbook())
    assert create(client, body).status_code == 400
    assert stored(platform) == [f"gold/{ADMIN}/gold.xlsx"]


def test_a_file_that_was_never_uploaded_answers_400(api):
    client, _module = api
    assert create(client, {"name": "x", "file": "gold.xlsx"}).status_code == 400


def test_a_file_of_another_user_is_not_found_under_this_user(api, platform):
    client, _module = api
    put_file(platform, workbook(), user=OTHER_ADMIN)
    assert create(client, {"name": "x", "file": "gold.xlsx"}).status_code == 400
    assert stored(platform) == [f"gold/{OTHER_ADMIN}/gold.xlsx"]


def test_a_listed_size_over_the_cap_answers_413_and_one_at_the_cap_loads(api, platform, monkeypatch):
    client, _module = api
    data = workbook()
    put_file(platform, data)
    monkeypatch.setattr(evaluation_routes, "MAX_GOLD_BYTES", len(data) - 1)
    assert create(client, {"name": "x", "file": "gold.xlsx"}).status_code == 413
    monkeypatch.setattr(evaluation_routes, "MAX_GOLD_BYTES", len(data))
    assert create(client, {"name": "x", "file": "gold.xlsx"}).status_code == 201


def test_a_platform_error_answers_a_fixed_text_and_never_the_detail(api, platform):
    client, _module = api
    put_file(platform, workbook())
    platform.fail_with = PlatformError("internal detail", kind="unavailable")
    platform.fail_on = {"list_artifacts"}
    response = create(client, {"name": "x", "file": "gold.xlsx"})
    assert response.status_code == 502 and "internal detail" not in response.get_data(as_text=True)


def test_a_failed_delete_does_not_fail_a_load_that_saved_its_rows(api, platform):
    client, _module = api
    put_file(platform, workbook())
    platform.fail_with = PlatformError("internal detail", kind="unavailable")
    platform.fail_on = {"delete_artifact"}
    assert create(client, {"name": "x", "file": "gold.xlsx"}).status_code == 201


def test_a_missing_run_bucket_answers_400_for_a_file_that_was_never_uploaded(api):
    client, _module = api
    assert create(client, {"name": "x", "file": "gold.xlsx"}).status_code == 400


# ------------------------------------------------------------------------------ multipart


def multipart(client, data, mapping=None, name="Sample"):
    form = {"file": (io.BytesIO(data), "gold.xlsx"), "name": name}
    if mapping is not None:
        form["mapping"] = mapping
    return client.post("/backend/gold-sets", headers=hdr(), content_type="multipart/form-data", data=form)


def test_a_multipart_upload_with_a_mapping_field_loads_the_second_layout(api):
    client, _module = api
    data = workbook([["K1", "Question one", "Answer one"]], header_rows=1, first_sheet="Only")
    mapping = json.dumps({"sheets": "all", "number": "A", "question": "B", "answer": "C"})
    response = multipart(client, data, mapping)
    assert response.status_code == 201 and response.get_json()["question_count"] == 1


def test_a_multipart_upload_without_a_mapping_uses_the_default_layout(api):
    client, _module = api
    assert multipart(client, workbook()).get_json()["question_count"] == 2


def test_a_multipart_mapping_that_is_not_json_or_too_large_answers_400(api):
    client, _module = api
    assert multipart(client, workbook(), "{not json").status_code == 400
    assert multipart(client, workbook(), json.dumps({"separator": "x" * 9000})).status_code == 400
    assert multipart(client, workbook(), json.dumps(["list"])).status_code == 400


def test_a_multipart_mapping_the_parser_cannot_nest_deep_enough_for_answers_400_not_500(api, monkeypatch):
    client, _module = api

    # Python builds with a low recursion limit raise RecursionError for a few thousand nested brackets, which fit in the
    # size cap; the interpreter of the test run parses them, so the parser is made to fail the same way.
    nested = "[" * 4000 + "]" * 4000
    real_loads = json.loads

    def too_deep(text, *args, **kwargs):
        if text == nested:
            raise RecursionError("maximum recursion depth exceeded")
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr(evaluation_routes.json, "loads", too_deep)
    response = multipart(client, workbook(), nested)
    assert response.status_code == 400 and response.get_json()["error"] == "mapping is not valid JSON"


# ------------------------------------------------------------------------------ preview


def test_the_preview_returns_the_cells_by_letter_and_keeps_the_file(api, platform):
    client, _module = api
    put_file(platform, workbook())
    response = client.post("/backend/gold-sets/preview", json={"file": "gold.xlsx"}, headers=hdr())
    assert response.status_code == 200
    sheets = {s["name"]: s for s in response.get_json()["sheets"]}
    assert sheets["Vendor"]["rows"][1]["cells"]["E"] == "Is the handbook reviewed?"
    assert stored(platform) == [f"gold/{ADMIN}/gold.xlsx"]
    only = client.post("/backend/gold-sets/preview", json={"file": "gold.xlsx", "sheets": ["Vendor"]}, headers=hdr())
    assert [s["name"] for s in only.get_json()["sheets"]] == ["Vendor"]


def test_the_preview_of_an_unreadable_file_answers_400_with_a_fixed_text(api, platform):
    client, _module = api
    put_file(platform, b"not a workbook")
    response = client.post("/backend/gold-sets/preview", json={"file": "gold.xlsx"}, headers=hdr())
    assert response.status_code == 400 and response.get_json()["error"] == "not a readable .xlsx workbook"
    assert stored(platform) == [f"gold/{ADMIN}/gold.xlsx"]


@pytest.mark.parametrize("body", [
    {}, {"file": "gold.csv"}, {"file": "../gold.xlsx"}, {"file": "gold.xlsx", "sheets": "Vendor"},
    {"file": "gold.xlsx", "sheets": [1]}, {"file": "gold.xlsx", "sheets": ["s"] * 51}, {"file": "gold.xlsx", "x": 1},
])
def test_a_bad_preview_body_answers_400(api, platform, body):
    client, _module = api
    put_file(platform, workbook())
    assert client.post("/backend/gold-sets/preview", json=body, headers=hdr()).status_code == 400


# ---------------------------------------------------------------------------- evaluations


def post_evaluation(client, payload, user=ADMIN, project=P1):
    return client.post("/backend/evaluations", json=payload, headers=hdr(user, project))


def test_a_second_evaluation_of_one_gold_set_links_the_first(api, platform, session_factory):
    client, _module = api
    gold_id = load_gold(client, platform)
    first = post_evaluation(client, {"gold_set_id": gold_id, "run_id": make_run(session_factory)}).get_json()
    second = post_evaluation(client, {"gold_set_id": gold_id, "run_id": make_run(session_factory, "Next")}).get_json()
    assert first["compared_to_evaluation_id"] is None and second["compared_to_evaluation_id"] == first["id"]


@pytest.mark.parametrize("size, status", [(0, 201), (200, 201), (201, 400), (-1, 400), ("5", 400), (True, 400),
                                          (2.5, 400), (None, 400), ([5], 400)])
def test_the_sample_size_is_a_whole_number_from_zero_to_two_hundred(api, platform, session_factory, size, status):
    client, _module = api
    gold_id = load_gold(client, platform)
    run_id = make_run(session_factory)
    assert post_evaluation(client, {"gold_set_id": gold_id, "run_id": run_id, "sample_size": size}).status_code == status


def test_the_list_filters_by_gold_set_and_run_and_refuses_a_text_id(api, platform, session_factory):
    client, _module = api
    first_gold, second_gold = load_gold(client, platform), load_gold(client, platform)
    run_id = make_run(session_factory)
    post_evaluation(client, {"gold_set_id": first_gold, "run_id": run_id})
    post_evaluation(client, {"gold_set_id": second_gold, "run_id": run_id})
    listed = client.get(f"/backend/evaluations?gold_set_id={second_gold}", headers=hdr()).get_json()["items"]
    assert [e["gold_set_id"] for e in listed] == [second_gold]
    assert len(client.get(f"/backend/evaluations?run_id={run_id}", headers=hdr()).get_json()["items"]) == 2
    assert client.get(f"/backend/evaluations?gold_set_id={first_gold}&run_id=999", headers=hdr()).get_json() == {"items": []}
    assert client.get("/backend/evaluations?gold_set_id=x", headers=hdr()).status_code == 400
    assert client.get("/backend/evaluations?gold_set_id=-1", headers=hdr()).status_code == 400


@pytest.mark.parametrize("arg", ["run_id", "gold_set_id"])
@pytest.mark.parametrize("value", ["0", "2147483648", "99999999999", "1" * 20, "1" * 5000, ""])
def test_the_list_refuses_an_id_filter_that_is_zero_or_out_of_range(api, arg, value):
    client, _module = api
    response = client.get(f"/backend/evaluations?{arg}={value}", headers=hdr())
    assert response.status_code == 400, response.get_data(as_text=True)
    assert response.get_json()["error"] == f"{arg} must be a number"


def test_the_list_accepts_the_largest_id_filter(api):
    client, _module = api
    response = client.get("/backend/evaluations?run_id=2147483647&gold_set_id=1", headers=hdr())
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json() == {"items": []}


def test_the_list_leaves_out_the_parts_that_grow_with_the_questions_and_the_detail_keeps_them(
        api, platform, session_factory):
    client, module = api
    module.llm_client = lambda project_id: FakeLlmClient(['{"score": 2, "reason": "same"}'])
    gold_id = load_gold(client, platform)
    created = post_evaluation(client, {"gold_set_id": gold_id, "run_id": make_run(session_factory), "judge": True})
    assert created.status_code == 201
    detail = client.get(f"/backend/evaluations/{created.get_json()['id']}", headers=hdr()).get_json()
    listed = client.get("/backend/evaluations", headers=hdr()).get_json()["items"][0]
    assert detail["scores"]["items"] and detail["scores"]["sample"] and detail["scores"]["correctness"]["details"]
    assert not {"items", "sample"} & set(listed["scores"]) and "details" not in listed["scores"]["correctness"]
    assert set(listed) == set(detail) and listed["scores"]["correctness"]["judged"] == detail["scores"]["correctness"]["judged"]
    assert {k: v for k, v in detail["scores"].items() if k not in ("items", "sample", "correctness")} == \
           {k: v for k, v in listed["scores"].items() if k != "correctness"}


# ------------------------------------------------------------------------------- compare


def compare(client, query, user=ADMIN, project=P1):
    return client.get(f"/backend/evaluations/compare?{query}", headers=hdr(user, project))


def test_compare_gives_the_metric_table_and_the_changed_questions_of_one_gold_set(api, platform, session_factory):
    client, _module = api
    gold_id = load_gold(client, platform)
    a = post_evaluation(client, {"gold_set_id": gold_id, "run_id": make_run(session_factory)}).get_json()
    b = post_evaluation(client, {"gold_set_id": gold_id, "run_id": make_run(session_factory, "Next", ("K1",))}).get_json()
    response = compare(client, f"a={a['id']}&b={b['id']}")
    assert response.status_code == 200
    body = response.get_json()
    assert body["a"]["id"] == a["id"] and body["b"]["id"] == b["id"] and "items" not in body["a"]["scores"]
    assert {row["key"] for row in body["metrics"]} >= {"correct_rate", "reference_accuracy", "coverage", "flag_rate"}
    assert set(body["questions"]) >= {"better", "worse", "same", "rows"} and isinstance(body["notes"], list)


def test_compare_of_two_gold_sets_answers_400(api, platform, session_factory):
    client, _module = api
    first, second = load_gold(client, platform), load_gold(client, platform)
    run_id = make_run(session_factory)
    a = post_evaluation(client, {"gold_set_id": first, "run_id": run_id}).get_json()["id"]
    b = post_evaluation(client, {"gold_set_id": second, "run_id": run_id}).get_json()["id"]
    response = compare(client, f"a={a}&b={b}")
    assert response.status_code == 400 and "different gold sets" in response.get_json()["error"]


@pytest.mark.parametrize("query", ["", "a=1", "b=1", "a=x&b=1", "a=1&b=", "a=-1&b=1", "a=1.5&b=1", "a=0&b=1",
                                   "a=99999999999&b=1"])
def test_compare_with_a_missing_or_bad_id_answers_400(api, query):
    client, _module = api
    assert compare(client, query).status_code == 400


def test_compare_of_a_missing_evaluation_or_one_of_another_project_answers_404(api, platform, session_factory):
    client, _module = api
    gold_id = load_gold(client, platform)
    a = post_evaluation(client, {"gold_set_id": gold_id, "run_id": make_run(session_factory)}).get_json()["id"]
    assert compare(client, f"a={a}&b={a + 50}").status_code == 404
    assert compare(client, f"a={a}&b={a}", project=P2).status_code == 404
    assert compare(client, f"a={a}&b={a}").status_code == 200   # the same evaluation twice shows no change


def test_the_editor_cannot_compare(api):
    client, _module = api
    assert compare(client, "a=1&b=2", user=EDITOR).status_code == 403


# ------------------------------------------------------------------------------------ CLI


def test_the_cli_loads_a_gold_file_with_a_mapping_and_prints_the_comparison_of_a_second_evaluation(
        session_factory, sqlite_url, tmp_path, capsys):
    gold_file = tmp_path / "gold.xlsx"
    gold_file.write_bytes(workbook([["K1", "Question one", "Answer one", "Doc_A.pdf", "p. 4"]], first_sheet="Only"))
    mapping_file = tmp_path / "mapping.json"
    mapping_file.write_text(json.dumps({"sheets": ["Vendor"], "header_row": 1, "number": "A", "question": "B",
                                        "answer": "C", "documents": "D", "locations": "E"}), encoding="utf-8")
    common = ["--database-url", sqlite_url, "--project-id", str(P1)]
    assert cli.main([*common, "load-gold", "--name", "Other", "--file", str(gold_file),
                     "--mapping", str(mapping_file)]) == 0
    with session_factory() as s:
        gold_id = s.query(GoldSet).one().id
    capsys.readouterr()
    first_run, second_run = make_run(session_factory, answered=("K1",)), make_run(session_factory, "Next", ("K1",))
    assert cli.main([*common, "evaluate", "--gold-set-id", str(gold_id), "--run-id", str(first_run),
                     "--sample-size", "5"]) == 0
    assert "Comparison with the previous evaluation" not in capsys.readouterr().out
    assert cli.main([*common, "evaluate", "--gold-set-id", str(gold_id), "--run-id", str(second_run)]) == 0
    assert "Comparison with the previous evaluation" in capsys.readouterr().out
    with session_factory() as s:
        rows = s.query(Evaluation).order_by(Evaluation.id).all()
        assert [r.compared_to_evaluation_id for r in rows] == [None, rows[0].id]


def test_the_cli_refuses_a_mapping_file_that_is_not_json_and_a_sample_size_over_the_cap(
        session_factory, sqlite_url, tmp_path):
    gold_file = tmp_path / "gold.xlsx"
    gold_file.write_bytes(workbook())
    bad = tmp_path / "mapping.json"
    bad.write_text("{not json", encoding="utf-8")
    common = ["--database-url", sqlite_url, "--project-id", str(P1)]
    with pytest.raises(SystemExit, match="mapping file is not valid JSON"):
        cli.main([*common, "load-gold", "--name", "x", "--file", str(gold_file), "--mapping", str(bad)])
    with pytest.raises(SystemExit, match="sample-size"):
        cli.main([*common, "evaluate", "--gold-set-id", "1", "--run-id", "1", "--sample-size", "201"])
    with session_factory() as s:
        assert s.query(GoldSet).count() == 0 and s.query(Run).count() == 0
