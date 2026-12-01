"""Context service and the join: versions, copy, used-by, soft delete, the run snapshot and the cut order."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from plugins.questionnaire_plugin.core.contexts import join, service
from plugins.questionnaire_plugin.core.db.base import utcnow
from plugins.questionnaire_plugin.core.db.models import Config, ConfigVersion, ContextVersion, Run, RunQuestion

PROJECT = 1


def make_context(session, name="Glossary", text="Acme means Acme Corp.", **extra):
    return service.create_context(session, PROJECT, 7, {"name": name, "text": text, **extra})


def make_config(session, overall=(), groups=()):
    config = Config(project_id=PROJECT, name="Standard", current_version=1)
    session.add(config)
    session.flush()
    session.add(ConfigVersion(project_id=PROJECT, config_id=config.id, version=1, overall_context_version_ids=list(overall),
                              group_contexts=[{"group": g, "context_version_ids": list(ids)} for g, ids in groups],
                              created_at=utcnow()))
    session.flush()
    return config


def test_create_context_writes_version_one(session_factory):
    with session_factory() as session:
        context = make_context(session, tags=["legal"])
        session.commit()
        versions = session.execute(select(ContextVersion)).scalars().all()
        assert (context.version, context.owner_user_id, context.tags) == (1, 7, ["legal"])
        assert [(v.context_id, v.version, v.text) for v in versions] == [(context.id, 1, "Acme means Acme Corp.")]


def test_text_edit_adds_a_version_and_keeps_the_old_text(session_factory):
    with session_factory() as session:
        context = make_context(session)
        service.update_context(session, PROJECT, context, {"text": "Acme means Acme Inc."})
        session.commit()
        texts = {v.version: v.text for v in session.execute(select(ContextVersion)).scalars()}
        assert context.version == 2
        assert texts == {1: "Acme means Acme Corp.", 2: "Acme means Acme Inc."}


def test_name_edit_keeps_the_version(session_factory):
    with session_factory() as session:
        context = make_context(session)
        service.update_context(session, PROJECT, context, {"name": "Terms", "description": "d", "tags": ["a"],
                                                           "text": context.text})
        session.commit()
        assert (context.version, context.name, context.description) == (1, "Terms", "d")
        assert len(session.execute(select(ContextVersion)).scalars().all()) == 1


def test_copy_makes_a_new_context_with_version_one(session_factory):
    with session_factory() as session:
        source = make_context(session, name="n" * 255, tags=["x"])
        service.update_context(session, PROJECT, source, {"text": "second"})
        copy = service.copy_context(session, PROJECT, 9, source)
        session.commit()
        assert copy.id != source.id and (copy.version, copy.text, copy.owner_user_id, copy.tags) == (1, "second", 9, ["x"])
        assert copy.name == ("Copy of " + "n" * 255)[:255]


@pytest.mark.parametrize("payload", [
    {"name": "", "text": "t"}, {"name": "n", "text": "x" * 20001}, {"name": "n", "text": "t", "tags": [f"t{i}" for i in range(21)]},
    {"name": "n", "text": "t", "owner": 1}, {"name": "n", "text": 5}, {"name": "n"},
])
def test_validate_context_refuses_bad_input(payload):
    with pytest.raises(service.ContextError):
        service.validate_context(payload)


def test_validate_context_accepts_the_limit_and_partial_bodies():
    assert service.validate_context({"name": " n ", "text": "x" * 20000})["name"] == "n"
    assert service.validate_context({"description": ""}, partial=True) == {"description": None}
    with pytest.raises(service.ContextError):
        service.validate_context({}, partial=True)


def test_used_by_lists_configs_whose_latest_version_uses_the_context(session_factory):
    with session_factory() as session:
        context = make_context(session)
        other = make_context(session, name="Other")
        old = session.execute(select(ContextVersion).where(ContextVersion.context_id == context.id)).scalar_one()
        config = make_config(session, overall=[old.id])
        by_group = make_config(session, groups=[("Sheet", [session.execute(
            select(ContextVersion).where(ContextVersion.context_id == other.id)).scalar_one().id])])
        # a newer config version drops the context: the config no longer uses it
        gone = make_config(session, overall=[old.id])
        gone.current_version = 2
        session.add(ConfigVersion(project_id=PROJECT, config_id=gone.id, version=2, created_at=utcnow()))
        session.flush()
        assert service.contexts_used_by(session, PROJECT, context.id) == [{"config_id": config.id, "name": "Standard"}]
        assert [c["config_id"] for c in service.contexts_used_by(session, PROJECT, other.id)] == [by_group.id]


def test_soft_delete_keeps_the_version_text(session_factory):
    with session_factory() as session:
        context = make_context(session)
        service.soft_delete_context(session, context)
        session.commit()
        assert context.is_deleted is True
        assert session.execute(select(ContextVersion.text)).scalar_one() == "Acme means Acme Corp."


def question(qid=1, group="Sheet", file_context="file text"):
    return SimpleNamespace(id=qid, group=group, file_context=file_context)


def snapshot(**extra):
    base = {"limit": 30000, "run": "run text", "texts": {"1": {"text": "overall one"}, "2": {"text": "overall two"},
                                                          "3": {"text": "group text"}, "4": {"text": "question text"}},
            "overall": [1, 2], "groups": {"Sheet": [3]}, "questions": {"1": {"ids": [4]}}}
    return {**base, **extra}


def test_join_orders_question_group_run_overall_file():
    joined = join.join_question_context(snapshot(), question())
    labels = [line.rstrip(":") for line in joined.text.split("\n") if line.endswith(":")]
    assert labels == ["Question context", "Group context", "Run context", "Overall context", "Context from the file"]
    assert "overall one\n\noverall two" in joined.text and joined.cut == {}
    assert joined.text.endswith("Context from the file:\nfile text")


def test_join_without_any_context_is_empty():
    empty = {"limit": 30000, "run": None, "texts": {}, "overall": [], "groups": {}, "questions": {}}
    assert join.join_question_context(empty, question(file_context=None)).text == ""


@pytest.mark.parametrize("limit, kept", [
    (480, {"overall": 0}),
    (700, {"overall": 206}),
])
def test_join_cuts_overall_then_group_never_run_question_or_file(limit, kept):
    # The four uncut blocks with their labels and separators take 475 characters; the overall label adds 19.
    snap = snapshot(limit=limit, texts={"1": {"text": "o" * 3000}, "3": {"text": "g" * 100}, "4": {"text": "q" * 100}},
                    overall=[1], run="r" * 100)
    joined = join.join_question_context(snap, question(file_context="f" * 100))
    assert joined.cut == kept
    assert len(joined.text) <= limit
    for level, letter in (("Question", "q"), ("Group", "g"), ("Run", "r"), ("Context from the file", "f")):
        assert letter * 100 in joined.text, level
    if kept["overall"] == 0:
        assert "Overall context" not in joined.text
    else:
        # The label words hold single "o" letters, so a run of them is the overall text.
        assert "o" * kept["overall"] in joined.text and "o" * (kept["overall"] + 1) not in joined.text


def test_join_cuts_the_group_when_the_overall_is_gone_and_never_the_rest():
    snap = snapshot(limit=2000, texts={"1": {"text": "o" * 100}, "3": {"text": "g" * 3000}, "4": {"text": "q" * 1000}},
                    overall=[1], run="r" * 500)
    joined = join.join_question_context(snap, question(file_context="f" * 200))
    assert joined.cut["overall"] == 0 and 0 < joined.cut["group"] < 3000
    assert len(joined.text) == 2000
    assert ("q" * 1000) in joined.text and ("r" * 500) in joined.text and ("f" * 200) in joined.text


def test_join_reports_uncut_parts_that_pass_the_limit():
    snap = snapshot(limit=2000, run="r" * 2500)
    joined = join.join_question_context(snap, question())
    assert joined.cut[join.UNCUT_KEY] == len(joined.text) > 2000 and "r" * 2500 in joined.text


def test_cut_questions_and_over_limit_questions_are_counted_apart():
    snapshot_ = {"questions": {"1": {"cut": {"overall": 10}}, "2": {"cut": {join.UNCUT_KEY: 2500}},
                               "3": {"cut": {"group": 0, join.UNCUT_KEY: 2100}}, "4": {"ids": [7]}}}
    assert join.cut_questions(snapshot_) == [1, 3]
    assert join.over_limit_questions(snapshot_) == [2, 3]


def test_clamp_limit_holds_the_range():
    assert [join.clamp_limit(v) for v in (30000, 10, 10**9, "x", True, 2500.0)] == [30000, 2000, 200000, 30000, 30000, 2500]


def test_snapshot_keeps_the_text_of_a_deleted_context(session_factory):
    with session_factory() as session:
        overall = make_context(session, name="Overall", text="overall text")
        attached = make_context(session, name="Question", text="question text")
        version = {c.context_id: c.id for c in session.execute(select(ContextVersion)).scalars()}
        config = make_config(session, overall=[version[overall.id]])
        run = Run(project_id=PROJECT, name="r", config_id=config.id, extra_context="run text", status="draft",
                  config_version_id=session.execute(select(ConfigVersion.id)).scalar_one())
        session.add(run)
        session.flush()
        row = RunQuestion(project_id=PROJECT, run_id=run.id, ordinal=1, text_original="Q?", group="Sheet",
                          context_version_ids=[version[attached.id]])
        session.add(row)
        session.flush()
        service.soft_delete_context(session, overall)
        service.update_context(session, PROJECT, attached, {"text": "edited later"})
        built = join.build_snapshot(session, run, limit=30000)
        joined = join.join_question_context(built, row)
        assert "overall text" in joined.text and "question text" in joined.text and "edited later" not in joined.text
        assert built["run"] == "run text" and built["limit"] == 30000
        assert built["texts"][str(version[overall.id])]["name"] == "Overall"
        assert join.cut_questions(built) == []


def add_context_versions(session, *names):
    """One context per name; the ids of their versions, in the order of the names."""
    made = [make_context(session, name=name, text=f"{name} text") for name in names]
    by_context = {v.context_id: v.id for v in session.execute(select(ContextVersion)).scalars()}
    return [by_context[c.id] for c in made]


def test_snapshot_adds_review_group_contexts_after_the_configured_ones_without_duplicates(session_factory):
    with session_factory() as session:
        configured, added, other = add_context_versions(session, "Configured", "Added", "Other")
        config = make_config(session, groups=[("Sheet", [configured])])
        run = Run(project_id=PROJECT, name="r", config_id=config.id, status="draft",
                  config_version_id=session.execute(select(ConfigVersion.id)).scalar_one(),
                  review_group_contexts={"Sheet": [added, configured, added], "Prüfung": [other]})
        session.add(run)
        session.flush()
        rows = [RunQuestion(project_id=PROJECT, run_id=run.id, ordinal=i, text_original="Q?", group=group)
                for i, group in enumerate(["Sheet", "Prüfung", "sheet", None], start=1)]
        session.add_all(rows)
        session.flush()
        built = join.build_snapshot(session, run, limit=30000)
        assert built["groups"] == {"Sheet": [configured, added], "Prüfung": [other]}
        assert [join.join_question_context(built, row).text for row in rows] == [
            "Group context:\nConfigured text\n\nAdded text", "Group context:\nOther text", "", ""]


def test_snapshot_loads_review_group_contexts_of_a_run_without_a_configuration(session_factory):
    with session_factory() as session:
        (own,) = add_context_versions(session, "Own")
        foreign_context = service.create_context(session, PROJECT + 1, 7, {"name": "Foreign", "text": "foreign text"})
        foreign = session.execute(select(ContextVersion.id).where(ContextVersion.context_id == foreign_context.id)
                                  ).scalar_one()
        run = Run(project_id=PROJECT, name="r", status="draft",
                  review_group_contexts={"Sheet": [own, foreign], "Empty": []})
        session.add(run)
        session.flush()
        row = RunQuestion(project_id=PROJECT, run_id=run.id, ordinal=1, text_original="Q?", group="Sheet")
        session.add(row)
        session.flush()
        built = join.build_snapshot(session, run, limit=30000)
        assert list(built["texts"]) == [str(own)]
        assert join.join_question_context(built, row).text == "Group context:\nOwn text"
        assert built["groups"]["Empty"] == []
