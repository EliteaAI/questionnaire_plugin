import pytest
from sqlalchemy import select

from plugins.questionnaire_plugin.core.db.models import Run, RunEvent
from plugins.questionnaire_plugin.core.db.scoped import (
    ScopeError, new_scoped, scoped_get, scoped_query, scoped_select, unscoped_tables,
)
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.runs.serialize import ValidationFailure, clamp_page, validate_new_run
from plugins.questionnaire_plugin.methods.descriptor import build_descriptor, redact_descriptor


def test_every_table_is_project_scoped():
    assert unscoped_tables() == []


def test_transitions():
    assert lifecycle.can_transition("created", "syncing")
    assert lifecycle.can_transition("exporting", "finished")
    assert not lifecycle.can_transition("finished", "syncing")
    assert lifecycle.can_transition("extracting", "checking_config")
    assert lifecycle.can_transition("checking_config", "review_pending")
    assert lifecycle.can_transition("checking_config", "waiting_clarification")
    assert lifecycle.can_transition("waiting_clarification", "checking_config")
    assert not lifecycle.can_transition("waiting_clarification", "answering")
    assert lifecycle.CLAIMABLE >= set(lifecycle.WORKER_STAGES)
    assert "review_pending" not in lifecycle.CLAIMABLE
    with pytest.raises(lifecycle.IllegalTransition):
        lifecycle.check_transition("cancelled", "finished")


def test_scoped_helpers_isolate_projects(session_factory):
    with session_factory() as s:
        s.add(new_scoped(Run, 1, name="p1")); s.add(new_scoped(Run, 2, name="p2")); s.commit()
        ids = {r.project_id for r in s.execute(scoped_select(Run, 1)).scalars()}
        assert ids == {1}
        assert scoped_query(s, Run, 2).count() == 1
        foreign = s.execute(scoped_select(Run, 2)).scalars().one()
        assert scoped_get(s, Run, 1, foreign.id) is None   # foreign project reads as "not found"
        assert scoped_get(s, Run, 2, foreign.id) is foreign
    with pytest.raises(ScopeError):
        scoped_select(Run, 0)
    with pytest.raises(ScopeError):
        new_scoped(Run, 1, project_id=2, name="x")
    with pytest.raises(ScopeError):
        scoped_select(Run, True)


def test_validation_and_paging():
    assert validate_new_run({"name": " A "})["name"] == "A"
    for bad in [{"name": ""}, {"name": "x", "evil": 1}, [], {"name": "x" * 300}]:
        with pytest.raises(ValidationFailure):
            validate_new_run(bad)
    assert validate_new_run({"name": "A"})["review_questions"] is False and validate_new_run({"name": "A"})["config_id"] is None
    ok = validate_new_run({"name": "A", "config_id": 4, "review_questions": True})
    assert ok["config_id"] == 4 and ok["review_questions"] is True
    for bad in [{"config_id": 0}, {"config_id": -1}, {"config_id": "4"}, {"config_id": True}, {"config_id": 1.5},
                {"review_questions": "true"}, {"review_questions": 1}, {"review_questions": None}]:
        with pytest.raises(ValidationFailure):
            validate_new_run({"name": "A", **bad})
    assert clamp_page("5000", "-3") == (200, 0)
    assert clamp_page(None, None) == (50, 0)
    assert clamp_page("abc", "1") == (50, 0)


@pytest.mark.parametrize("body, message", [
    ({"name": ""}, "name is required"),
    ({"name": "x", "Prüfung": 1}, "unknown fields: ['Prüfung']"),
], ids=["fixed-text", "text-with-a-non-ascii-key"])
def test_a_refused_run_body_carries_the_text_for_the_client(body, message):
    with pytest.raises(ValidationFailure) as refused:
        validate_new_run(body)
    assert (refused.value.message, str(refused.value)) == (message, message)


def test_descriptor_shape_and_redaction():
    d = build_descriptor("http://q:8080", "s3cret-s3cret-s3cret")
    assert d["name"] == "questionnaire"
    uis = {u["name"]: u for u in d["configuration"]["provided_ui"]}
    assert set(uis) == {"ui", "api"}
    assert uis["ui"]["headers"]["X-User-Id"] == {"type": "user_id"}
    assert uis["api"]["headers"]["X-Questionnaire-Proxy-Secret"] == "s3cret-s3cret-s3cret"
    tk = d["provided_toolkits"][0]
    assert tk["toolkit_metadata"]["application"] is True
    assert tk["toolkit_metadata"]["custom_ui_route"] == "ui"
    assert tk["toolkit_metadata"]["type_override"] == "questionnaire"
    public = redact_descriptor(d)
    assert "s3cret" not in str(public)
    assert "s3cret" in str(d)   # the original is untouched
