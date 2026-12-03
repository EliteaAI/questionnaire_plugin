"""Runs and configs: the run uses the version it pinned at start, its sources and its two answer settings."""

import datetime as dt
import io

import openpyxl
import pytest
from plugins.questionnaire_plugin.core.db.models import (
    Config,
    ConfigVersion,
    Run,
    RunAnswer,
    RunQuestion,
    Source,
)
from plugins.questionnaire_plugin.core.export.xlsx import build_export
from plugins.questionnaire_plugin.core.pipeline.answering import AnsweringStage
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.tests.unit import test_contexts_api
from plugins.questionnaire_plugin.tests.unit.test_api_authz import (
    EDITOR,
    P1,
    VIEWER,
    hdr,
)
from plugins.questionnaire_plugin.tests.unit.test_configs_api import (
    add_source,
    make,
    save,
)
from plugins.questionnaire_plugin.tests.unit.test_context_answering import (
    answering_run,
    attach_overall,
)
from plugins.questionnaire_plugin.tests.unit.test_pipeline_m1 import _drive

env = test_contexts_api.env
LIVE = {"run.max_references": 3, "run.show_suggestions": True}
NOW = dt.datetime(2026, 11, 9, 14, 5, tzinfo=dt.UTC)


def draft(c, config_id, **extra):
    return c.post("/backend/runs", json={"name": "r", "config_id": config_id, **extra}, headers=hdr(EDITOR))


def start(c, fake, rid):
    test_contexts_api._ready_to_start(c, fake, rid)
    return c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR))


def snapshot_of(sf, rid):
    with sf() as s:
        return dict(s.get(Run, rid).settings_snapshot or {})


def test_a_run_keeps_its_version_after_the_config_changes(env):
    c, fake, sf = env
    config = make(c)
    rid = draft(c, config["id"]).get_json()["id"]
    assert start(c, fake, rid).status_code == 202
    before = snapshot_of(sf, rid)
    assert (before["run.max_references"], before["run.show_suggestions"]) == (4, False)
    second = add_source(sf)
    assert save(c, config["id"], 1, sources=[second], answer_settings={"max_references": 7, "show_suggestions": True}).status_code == 200
    with sf() as s:
        run = s.get(Run, rid)
        assert run.config_version_id == s.query(ConfigVersion).filter_by(config_id=config["id"], version=1).one().id
        assert run.source_ids == [1]
    assert snapshot_of(sf, rid) == before
    detail = c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()
    listed = next(r for r in c.get("/backend/runs", headers=hdr(VIEWER)).get_json()["items"] if r["id"] == rid)
    for body in (detail, listed):
        assert (body["config_name"], body["config_version"]) == ("Bank", 1)


def test_a_draft_shows_the_latest_version_and_a_run_without_a_config_shows_none(env):
    c, _, _ = env
    config = make(c)
    assert save(c, config["id"], 1).status_code == 200
    created = draft(c, config["id"]).get_json()
    assert (created["config_name"], created["config_version"]) == ("Bank", 2)
    plain = c.post("/backend/runs", json={"name": "p", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()
    assert (plain["config_name"], plain["config_version"]) == (None, None)
    labels = {r["id"]: r["config_version"] for r in c.get("/backend/runs", headers=hdr(VIEWER)).get_json()["items"]}
    assert labels == {created["id"]: 2, plain["id"]: None}


def test_a_run_made_from_a_config_takes_the_config_sources(env):
    c, _, sf = env
    second = add_source(sf)
    config = make(c, sources=[1, second])
    taken = draft(c, config["id"]).get_json()
    assert taken["source_ids"] == [1, second]
    assert draft(c, config["id"], source_ids=[second, 1]).get_json()["source_ids"] == [1, second]


def test_a_run_with_other_sources_than_the_config_is_refused(env):
    c, _, sf = env
    second = add_source(sf)
    config = make(c)
    refused = draft(c, config["id"], source_ids=[second])
    assert refused.status_code == 400 and refused.get_json()["error"] == "the sources come from the config"
    with sf() as s:
        assert s.query(Run).count() == 0


def test_a_config_without_sources_keeps_the_body_sources(env):
    c, _, sf = env
    config_id, _ = test_contexts_api.new_config(sf)
    assert draft(c, config_id, source_ids=[1]).get_json()["source_ids"] == [1]
    assert draft(c, config_id).get_json()["source_ids"] == []


def test_a_config_source_that_was_deleted_stops_the_draft(env):
    c, _, sf = env
    second = add_source(sf)
    config = make(c, sources=[second])
    with sf() as s:
        s.get(Source, second).is_deleted = True
        s.commit()
    refused = draft(c, config["id"])
    assert refused.status_code == 400 and "unknown sources" in refused.get_json()["error"]


def test_start_uses_the_sources_of_the_version_that_is_latest_at_that_moment(env):
    c, fake, sf = env
    second = add_source(sf)
    config = make(c)
    rid = draft(c, config["id"]).get_json()["id"]
    assert save(c, config["id"], 1, sources=[second]).status_code == 200
    assert start(c, fake, rid).status_code == 202
    with sf() as s:
        assert s.get(Run, rid).source_ids == [second]


def test_start_is_refused_when_a_source_of_the_pinned_version_was_deleted(env):
    c, fake, sf = env
    second = add_source(sf)
    config = make(c)
    rid = draft(c, config["id"]).get_json()["id"]
    assert save(c, config["id"], 1, sources=[second]).status_code == 200
    with sf() as s:
        s.get(Source, second).is_deleted = True
        s.commit()
    refused = start(c, fake, rid)
    assert refused.status_code == 400 and "no longer exists" in refused.get_json()["error"]
    with sf() as s:
        run = s.get(Run, rid)
        assert (run.status, run.config_version_id, run.source_ids) == ("draft", None, [1])


def test_start_with_a_config_that_has_no_sources_needs_sources_on_the_run(env):
    c, fake, sf = env
    config_id, _ = test_contexts_api.new_config(sf)
    rid = draft(c, config_id).get_json()["id"]
    refused = start(c, fake, rid)
    assert refused.status_code == 400 and refused.get_json()["error"] == "pick at least one source"


def test_start_after_review_does_not_pin_again_or_change_the_sources(env):
    c, fake, sf = env
    second = add_source(sf)
    config = make(c, answer_settings={"max_references": 2, "show_suggestions": False})
    rid = draft(c, config["id"], review_questions=True).get_json()["id"]
    assert start(c, fake, rid).status_code == 202
    first = snapshot_of(sf, rid)
    with sf() as s:
        run = s.get(Run, rid)
        run.status, run.stage, run.worker_credential = "review_pending", None, None
        # Confirm needs a question to answer and the revision of the review that the caller read.
        s.add(RunQuestion(project_id=P1, run_id=rid, ordinal=1, text_original="Q1?", location={}))
        s.commit()
    assert save(c, config["id"], 1, sources=[second], answer_settings={"max_references": 9, "show_suggestions": True}).status_code == 200
    resumed = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR), query_string={"revision": 0})
    assert resumed.status_code == 202, resumed.get_json()
    with sf() as s:
        run = s.get(Run, rid)
        assert run.source_ids == [1] and run.config_version_id is not None
    assert snapshot_of(sf, rid) == first


def test_a_cloned_run_keeps_the_pin_and_takes_the_answer_settings_of_it(env):
    c, fake, sf = env
    config = make(c)
    rid = draft(c, config["id"]).get_json()["id"]
    assert start(c, fake, rid).status_code == 202
    with sf() as s:
        run = s.get(Run, rid)
        run.status, run.worker_credential, run.settings_snapshot = lifecycle.FINISHED, None, {}
        s.commit()
        pinned = run.config_version_id
    assert save(c, config["id"], 1, sources=[add_source(sf)]).status_code == 200
    clone = c.post(f"/backend/runs/{rid}/clone", headers=hdr(EDITOR)).get_json()
    assert (clone["config_version_id"], clone["config_name"], clone["config_version"]) == (pinned, "Bank", 1)
    assert snapshot_of(sf, clone["id"]) == {}
    assert c.post(f"/backend/runs/{clone['id']}/start", headers=hdr(EDITOR)).status_code == 202
    with sf() as s:
        run = s.get(Run, clone["id"])
        assert run.config_version_id == pinned and run.source_ids == [1]
        assert AnsweringStage._settings_of(run, LIVE) == {"run.max_references": 4, "run.show_suggestions": False}


def test_a_clone_keeps_the_answer_settings_its_original_froze_when_the_version_holds_none(env):
    c, fake, sf = env
    config = make(c, answer_settings={})
    rid = draft(c, config["id"]).get_json()["id"]
    assert start(c, fake, rid).status_code == 202
    frozen = {"run.max_references": 5, "run.show_suggestions": False}
    with sf() as s:
        run = s.get(Run, rid)
        run.settings_snapshot = {**(run.settings_snapshot or {}), **frozen}
        run.status, run.worker_credential = lifecycle.FINISHED, None
        s.commit()
    clone = c.post(f"/backend/runs/{rid}/clone", headers=hdr(EDITOR)).get_json()
    assert {k: v for k, v in snapshot_of(sf, clone["id"]).items() if k in frozen} == frozen
    assert c.post(f"/backend/runs/{clone['id']}/start", headers=hdr(EDITOR)).status_code == 202
    with sf() as s:
        assert AnsweringStage._settings_of(s.get(Run, clone["id"]), LIVE) == frozen


def test_a_clone_of_a_run_that_froze_no_answer_settings_stays_empty(env):
    c, fake, sf = env
    config = make(c, answer_settings={})
    rid = draft(c, config["id"]).get_json()["id"]
    assert start(c, fake, rid).status_code == 202
    with sf() as s:
        run = s.get(Run, rid)
        run.status, run.worker_credential, run.settings_snapshot = lifecycle.FINISHED, None, {}
        s.commit()
    clone = c.post(f"/backend/runs/{rid}/clone", headers=hdr(EDITOR)).get_json()
    assert snapshot_of(sf, clone["id"]) == {}


def test_a_run_starts_from_a_copied_config(env):
    c, fake, sf = env
    original = make(c)
    copy = c.post(f"/backend/configs/{original['id']}/copy", headers=hdr(EDITOR)).get_json()
    assert save(c, copy["id"], 1, guidance="Changed in the copy.").status_code == 200
    rid = draft(c, copy["id"]).get_json()["id"]
    assert start(c, fake, rid).status_code == 202
    with sf() as s:
        run = s.get(Run, rid)
        pinned = s.get(ConfigVersion, run.config_version_id)
        assert (run.config_id, pinned.config_id, pinned.version, pinned.guidance) == (copy["id"], copy["id"], 2, "Changed in the copy.")
        assert s.get(Config, original["id"]).current_version == 1
    assert c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()["config_name"] == "Copy of Bank"


def test_answer_settings_of_the_config_reach_the_engine(env):
    c, fake, sf = env
    config = make(c, answer_settings={"max_references": 5, "show_suggestions": False})
    rid = draft(c, config["id"]).get_json()["id"]
    assert start(c, fake, rid).status_code == 202
    assert save(c, config["id"], 1, answer_settings={"max_references": 8, "show_suggestions": True}).status_code == 200
    with sf() as s:
        run = s.get(Run, rid)
        assert dict(run.settings_snapshot) == {"run.max_references": 5, "run.show_suggestions": False}
        assert AnsweringStage._settings_of(run, LIVE) == {"run.max_references": 5, "run.show_suggestions": False}


def test_a_run_without_a_config_reads_the_live_settings(env):
    c, _, sf = env
    rid = c.post("/backend/runs", json={"name": "p", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()["id"]
    with sf() as s:
        run = s.get(Run, rid)
        run.settings_snapshot = {"run.max_references": 9}
        assert AnsweringStage._settings_of(run, LIVE) is LIVE


@pytest.mark.parametrize("answer_settings,expected", [
    ({}, {}),
    ({"max_references": 6}, {"run.max_references": 6}),
    ({"show_suggestions": False}, {"run.show_suggestions": False}),
    ({"max_references": None, "show_suggestions": None}, {}),
    ({"max_references": True, "show_suggestions": 1}, {}),
    ({"max_references": "6"}, {}),
], ids=["empty", "references-only", "suggestions-only", "none-values", "wrong-types", "text-number"])
def test_a_version_without_answer_settings_keeps_the_live_settings(env, answer_settings, expected):
    c, fake, sf = env
    config_id, version_id = test_contexts_api.new_config(sf)
    with sf() as s:
        version = s.get(ConfigVersion, version_id)
        version.sources = [1]
        version.answer_settings = answer_settings
        s.commit()
    rid = draft(c, config_id).get_json()["id"]
    assert start(c, fake, rid).status_code == 202
    assert snapshot_of(sf, rid) == expected
    with sf() as s:
        run = s.get(Run, rid)
        assert AnsweringStage._settings_of(run, LIVE) == {**LIVE, **expected}
        assert all(value is not None for value in AnsweringStage._settings_of(run, LIVE).values())


def test_the_export_of_a_run_with_no_answer_settings_shows_suggestions(env):
    c, fake, sf = env
    config_id, version_id = test_contexts_api.new_config(sf)
    with sf() as s:
        s.get(ConfigVersion, version_id).sources = [1]
        s.commit()
    rid = draft(c, config_id).get_json()["id"]
    assert start(c, fake, rid).status_code == 202
    with sf() as s:
        run = s.get(Run, rid)
        question = RunQuestion(project_id=P1, run_id=rid, ordinal=1, text_original="Q1", group="G", location={})
        s.add(question)
        s.flush()
        answer = RunAnswer(project_id=P1, run_id=rid, run_question_id=question.id, created_at=NOW, status="suggested",
                           answer_en="Maybe eight.")
        data = build_export(run, [question], {question.id: answer}, sources={}, exported_at=NOW, partial=True)
    row = [[cell.value for cell in line] for line in openpyxl.load_workbook(io.BytesIO(data))["Answers"].iter_rows()][1]
    assert row[4] == "Maybe eight." and row[11] is None


def test_the_stage_records_the_effective_answer_settings_of_a_config_run_and_cites_that_many_references(session_factory):
    run_id, srv = answering_run(session_factory, rows=1)
    attach_overall(session_factory, run_id, "Overall text.")
    with session_factory() as s:
        s.get(Run, run_id).settings_snapshot = {"run.max_references": 2}
        s.commit()
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        snapshot = s.get(Run, run_id).settings_snapshot
    assert (snapshot["run.max_references"], snapshot["run.show_suggestions"]) == (2, True)
    answer_calls = [call for call in srv.llm.calls if "Evidence:" in call[-1]["content"]]
    assert answer_calls and all("Cite at most 2 evidence numbers" in call[0]["content"] for call in answer_calls)


def test_the_stage_leaves_a_run_without_a_config_alone(session_factory):
    run_id, srv = answering_run(session_factory, rows=1)
    assert _drive(session_factory, run_id, srv) == lifecycle.FINISHED
    with session_factory() as s:
        assert "run.max_references" not in s.get(Run, run_id).settings_snapshot
