"""Context routes: CRUD, copy, soft delete with confirmation, config attach, question attach, the run snapshot."""

import datetime as dt

import pytest
from sqlalchemy import select

from plugins.questionnaire_plugin.core.contexts import service
from plugins.questionnaire_plugin.core.db.base import as_utc, utcnow
from plugins.questionnaire_plugin.core.db.models import (
    Config, ConfigVersion, Context, ContextVersion, Run, RunQuestion, Source,
)
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.platform.roles import StaticRoleResolver
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.tests.conftest import make_plugin_app
from plugins.questionnaire_plugin.tests.unit.test_api_authz import ADMIN, EDITOR, P1, P2, SECRET, VIEWER, hdr
from plugins.questionnaire_plugin.tests.unit.test_runs_api import KEY, with_session


@pytest.fixture
def env(session_factory, sqlite_url):
    settings = Settings(database_url=sqlite_url, ui_host_shared_secret=SECRET, platform_api_url="http://platform",
                        credential_key=KEY)
    roles = StaticRoleResolver({(P1, ADMIN): ["admin"], (P1, EDITOR): ["editor"], (P1, VIEWER): ["viewer"], (P2, ADMIN): ["admin"]})
    fake = FakePlatformClient()
    app, _ = make_plugin_app(session_factory, settings, roles, platform=fake)
    with session_factory() as s:
        s.add(Source(project_id=P1, name="Lib", type="uploaded_files", scope={}, status="ok"))
        s.commit()
    return app.test_client(), fake, session_factory


def new_context(c, name="Glossary", text="Acme means Acme Corp.", **extra):
    response = c.post("/backend/contexts", json={"name": name, "text": text, **extra}, headers=hdr(EDITOR))
    assert response.status_code == 201
    return response.get_json()


def new_config(sf, version_ids=()):
    with sf() as s:
        config = Config(project_id=P1, name="Standard", current_version=1)
        s.add(config)
        s.flush()
        version = ConfigVersion(project_id=P1, config_id=config.id, version=1, overall_context_version_ids=list(version_ids),
                                group_contexts=[], created_at=service.utcnow())
        s.add(version)
        s.commit()
        return config.id, version.id


def version_id_of(sf, context_id):
    with sf() as s:
        context = s.get(Context, context_id)
        return s.execute(select(ContextVersion.id).where(ContextVersion.context_id == context_id,
                                                         ContextVersion.version == context.version)).scalar_one()


def new_run_with_question(c, sf, status="draft"):
    rid = c.post("/backend/runs", json={"name": "r", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()["id"]
    with sf() as s:
        question = RunQuestion(project_id=P1, run_id=rid, ordinal=1, client_number="K01", text_original="Is there a handbook?",
                               group="Vendor", location={})
        s.add(question)
        s.get(Run, rid).status = status
        s.commit()
        return rid, question.id


def test_create_list_get_and_edit_a_context(env):
    c, _, sf = env
    created = new_context(c, tags=["legal"])
    assert (created["version"], created["tags"]) == (1, ["legal"])
    listed = c.get("/backend/contexts", headers=hdr(VIEWER)).get_json()
    assert [i["id"] for i in listed["items"]] == [created["id"]] and listed["total"] == 1
    detail = c.get(f"/backend/contexts/{created['id']}", headers=hdr(VIEWER)).get_json()
    assert detail["used_by"] == []
    edited = c.put(f"/backend/contexts/{created['id']}", json={"text": "New text"}, headers=hdr(EDITOR)).get_json()
    assert (edited["version"], edited["text"]) == (2, "New text")
    with sf() as s:
        assert len(s.execute(select(ContextVersion)).scalars().all()) == 2


def test_invalid_context_bodies_are_refused_with_fixed_messages(env):
    c, _, _ = env
    too_long = "x" * (service.MAX_CONTEXT_CHARS + 1)
    for body in ({"name": "", "text": "t"}, {"name": "n", "text": too_long}, {"name": "n", "text": "t", "tags": "a"}, {"text": "t"}):
        response = c.post("/backend/contexts", json=body, headers=hdr(EDITOR))
        assert response.status_code == 400 and response.get_json()["ok"] is False
    assert c.get("/backend/contexts/999", headers=hdr(VIEWER)).status_code == 404


def test_contexts_are_private_to_their_project(env):
    c, _, _ = env
    created = new_context(c)
    assert c.get(f"/backend/contexts/{created['id']}", headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.get("/backend/contexts", headers=hdr(ADMIN, project=P2)).get_json()["total"] == 0


def test_copy_creates_a_new_context(env):
    c, _, _ = env
    created = new_context(c)
    copy = c.post(f"/backend/contexts/{created['id']}/copy", headers=hdr(EDITOR))
    assert copy.status_code == 201
    body = copy.get_json()
    assert body["id"] != created["id"] and body["name"].startswith(service.COPY_PREFIX) and body["version"] == 1


def test_text_edit_is_refused_when_a_competing_version_exists(env):
    c, _, sf = env
    created = new_context(c)
    with sf() as s:
        s.add(ContextVersion(project_id=P1, context_id=created["id"], version=2, text="rival", created_at=service.utcnow()))
        s.commit()
    response = c.put(f"/backend/contexts/{created['id']}", json={"text": "mine"}, headers=hdr(EDITOR))
    assert response.status_code == 409


def test_delete_of_an_unused_context_is_a_soft_delete(env):
    c, _, sf = env
    created = new_context(c)
    assert c.delete(f"/backend/contexts/{created['id']}", headers=hdr(EDITOR)).status_code == 403
    assert c.delete(f"/backend/contexts/{created['id']}", headers=hdr(ADMIN)).status_code == 200
    assert c.get(f"/backend/contexts/{created['id']}", headers=hdr(VIEWER)).status_code == 404
    with sf() as s:
        assert s.get(Context, created["id"]).is_deleted is True


def test_delete_of_a_used_context_needs_confirmation(env):
    c, _, sf = env
    created = new_context(c)
    config_id, _ = new_config(sf, [version_id_of(sf, created["id"])])
    refused = c.delete(f"/backend/contexts/{created['id']}", headers=hdr(ADMIN))
    assert refused.status_code == 409
    assert refused.get_json()["configs"] == [{"config_id": config_id, "name": "Standard"}]
    assert c.get(f"/backend/contexts/{created['id']}", headers=hdr(VIEWER)).get_json()["used_by"] == refused.get_json()["configs"]
    assert c.delete(f"/backend/contexts/{created['id']}?confirm=true", headers=hdr(ADMIN)).status_code == 200
    view = c.get(f"/backend/configs/{config_id}/contexts", headers=hdr(VIEWER)).get_json()
    assert [(e["name"], e["deleted"]) for e in view["overall"]] == [("Glossary", True)]


def test_config_attach_writes_a_new_config_version(env):
    c, _, sf = env
    first = new_context(c)
    second = new_context(c, name="Terms", text="Terms text")
    config_id, _ = new_config(sf)
    response = c.put(f"/backend/configs/{config_id}/contexts", headers=hdr(EDITOR),
                     json={"overall_context_ids": [first["id"], second["id"]],
                           "group_contexts": [{"group": "Vendor", "context_ids": [second["id"]]}]})
    assert response.status_code == 200
    body = response.get_json()
    assert body["version"] == 2
    assert [e["name"] for e in body["overall"]] == ["Glossary", "Terms"]
    assert body["groups"][0]["group"] == "Vendor" and body["groups"][0]["contexts"][0]["name"] == "Terms"
    with sf() as s:
        assert s.get(Config, config_id).current_version == 2
        assert len(s.execute(select(ConfigVersion)).scalars().all()) == 2


def test_config_attach_keeps_a_group_with_no_contexts(env):
    c, _, sf = env
    config_id, _ = new_config(sf)
    response = c.put(f"/backend/configs/{config_id}/contexts", headers=hdr(EDITOR),
                     json={"group_contexts": [{"group": "Vendor", "context_ids": []}]})
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["groups"] == [{"group": "Vendor", "contexts": []}]
    with sf() as s:
        latest = s.execute(select(ConfigVersion).where(ConfigVersion.config_id == config_id, ConfigVersion.version == 2)).scalar_one()
        assert latest.group_contexts == [{"group": "Vendor", "context_version_ids": []}]


def test_config_attach_is_refused_when_a_competing_config_version_exists(env):
    c, _, sf = env
    created = new_context(c)
    config_id, _ = new_config(sf)
    with sf() as s:
        s.add(ConfigVersion(project_id=P1, config_id=config_id, version=2, overall_context_version_ids=[], group_contexts=[],
                            created_at=service.utcnow()))
        s.commit()
    response = c.put(f"/backend/configs/{config_id}/contexts", json={"overall_context_ids": [created["id"]]}, headers=hdr(EDITOR))
    assert response.status_code == 409, response.get_json()
    with sf() as s:
        assert s.get(Config, config_id).current_version == 1


def test_config_attach_refuses_an_empty_body(env):
    c, _, sf = env
    config_id, _ = new_config(sf)
    response = c.put(f"/backend/configs/{config_id}/contexts", json={}, headers=hdr(EDITOR))
    assert response.status_code == 400, response.get_json()
    with sf() as s:
        assert s.get(Config, config_id).current_version == 1


def test_config_attach_refuses_more_contexts_than_the_limit_allows(env):
    c, _, sf = env
    ids = [new_context(c, name=f"C{i}")["id"] for i in range(service.MAX_CONTEXTS_PER_LEVEL + 1)]
    config_id, _ = new_config(sf)
    response = c.put(f"/backend/configs/{config_id}/contexts", json={"overall_context_ids": ids}, headers=hdr(EDITOR))
    assert response.status_code == 400, response.get_json()
    assert "at most" in response.get_json()["error"]
    with sf() as s:
        assert s.get(Config, config_id).current_version == 1


def test_config_attach_refuses_more_groups_than_the_limit_allows(env):
    c, _, sf = env
    context_id = new_context(c)["id"]
    config_id, _ = new_config(sf)
    groups = [{"group": f"g{i}", "context_ids": [context_id]} for i in range(service.MAX_GROUPS + 1)]
    response = c.put(f"/backend/configs/{config_id}/contexts", json={"group_contexts": groups}, headers=hdr(EDITOR))
    assert response.status_code == 400, response.get_json()
    assert "at most" in response.get_json()["error"]
    with sf() as s:
        assert s.get(Config, config_id).current_version == 1


def test_context_list_clamps_limit_and_offset(env):
    c, _, _ = env
    new_context(c)
    body = c.get("/backend/contexts?limit=100000&offset=-5", headers=hdr(VIEWER)).get_json()
    assert (body["limit"], body["offset"]) == (200, 0)
    assert c.get("/backend/contexts?limit=0", headers=hdr(VIEWER)).get_json()["limit"] == 1


def test_config_attach_refuses_unknown_deleted_and_foreign_contexts(env):
    c, _, sf = env
    gone = new_context(c)
    c.delete(f"/backend/contexts/{gone['id']}", headers=hdr(ADMIN))
    config_id, _ = new_config(sf)
    for ids in ([999], [gone["id"]]):
        response = c.put(f"/backend/configs/{config_id}/contexts", json={"overall_context_ids": ids}, headers=hdr(EDITOR))
        assert response.status_code == 400 and response.get_json()["error"] == "unknown context"
    assert c.put(f"/backend/configs/{config_id}/contexts", json={"overall_context_ids": []}, headers=hdr(VIEWER)).status_code == 403
    assert c.get("/backend/configs/999/contexts", headers=hdr(VIEWER)).status_code == 404


def test_question_attach_before_answering_and_refused_after(env):
    c, _, sf = env
    created = new_context(c)
    rid, qid = new_run_with_question(c, sf)
    url = f"/backend/runs/{rid}/questions/{qid}/contexts"
    ok = c.put(url, json={"context_ids": [created["id"]]}, headers=hdr(EDITOR))
    assert ok.status_code == 200 and ok.get_json()["context_version_ids"] == [version_id_of(sf, created["id"])]
    assert c.put(url, json={"context_ids": [999]}, headers=hdr(EDITOR)).status_code == 400
    assert c.put(f"/backend/runs/{rid}/questions/999/contexts", json={"context_ids": []}, headers=hdr(EDITOR)).status_code == 404
    assert c.put(url, json={"context_ids": []}, headers=hdr(VIEWER)).status_code == 403
    with sf() as s:
        s.get(Run, rid).context_snapshot = {"limit": 30000, "texts": {}}
        s.commit()
    late = c.put(url, json={"context_ids": [created["id"]]}, headers=hdr(EDITOR))
    assert late.status_code == 409 and late.get_json()["error"] == "answering has started"


def _hold_review(sf, rid, user, seconds):
    with sf() as s:
        run = s.get(Run, rid)
        run.review_editor_id, run.review_editor_name = user, "Ada"
        run.review_lock_until = utcnow() + dt.timedelta(seconds=seconds)
        s.commit()


def test_question_attach_in_review_is_refused_while_another_editor_holds_the_review(env):
    c, _, sf = env
    created = new_context(c)
    rid, qid = new_run_with_question(c, sf, status="review_pending")
    _hold_review(sf, rid, ADMIN, 60)
    response = c.put(f"/backend/runs/{rid}/questions/{qid}/contexts", json={"context_ids": [created["id"]]}, headers=hdr(EDITOR))
    assert response.status_code == 409, response.get_json()
    assert response.get_json()["editor"] == {"id": ADMIN, "name": "Ada"}
    with sf() as s:
        assert s.get(RunQuestion, qid).context_version_ids == []
        assert s.get(Run, rid).review_editor_id == ADMIN


@pytest.mark.parametrize("holder", [None, (EDITOR, 60), (ADMIN, -60)], ids=["free", "own_live", "other_expired"])
def test_question_attach_in_review_takes_the_review_lock(env, holder):
    c, _, sf = env
    created = new_context(c)
    rid, qid = new_run_with_question(c, sf, status="review_pending")
    if holder:
        _hold_review(sf, rid, *holder)
    response = c.put(f"/backend/runs/{rid}/questions/{qid}/contexts", json={"context_ids": [created["id"]]}, headers=hdr(EDITOR),
                     query_string={"revision": 0})
    assert response.status_code == 200, response.get_json()
    with sf() as s:
        run = s.get(Run, rid)
        assert run.review_revision == 1
        assert run.review_editor_id == EDITOR
        assert run.review_editor_name == ("Ada" if holder == (EDITOR, 60) else f"User {EDITOR}")
        assert as_utc(run.review_lock_until) > utcnow() + dt.timedelta(seconds=100)


def test_question_attach_is_refused_while_a_worker_stage_runs(env):
    c, _, sf = env
    created = new_context(c)
    rid, qid = new_run_with_question(c, sf, status="running")
    response = c.put(f"/backend/runs/{rid}/questions/{qid}/contexts", json={"context_ids": [created["id"]]}, headers=hdr(EDITOR))
    assert response.status_code == 409


def test_question_attach_refuses_text_that_passes_the_limit(env):
    c, _, sf = env
    created = new_context(c, text="y" * 1000)
    rid, qid = new_run_with_question(c, sf)
    with sf() as s:
        s.get(RunQuestion, qid).file_context = "f" * 40000
        s.commit()
    response = c.put(f"/backend/runs/{rid}/questions/{qid}/contexts", json={"context_ids": [created["id"]]}, headers=hdr(EDITOR))
    assert response.status_code == 400


def test_run_contexts_route_returns_the_snapshot(env):
    c, _, sf = env
    rid, _ = new_run_with_question(c, sf)
    assert c.get(f"/backend/runs/{rid}/contexts", headers=hdr(VIEWER)).get_json() == {}
    with sf() as s:
        s.get(Run, rid).context_snapshot = {"limit": 30000, "texts": {"1": {"name": "G", "text": "t"}}}
        s.commit()
    body = c.get(f"/backend/runs/{rid}/contexts", headers=hdr(VIEWER)).get_json()
    assert body["texts"]["1"]["name"] == "G"
    assert c.get(f"/backend/runs/{rid}/contexts", headers=hdr(ADMIN, project=P2)).status_code == 404


def test_create_a_config_and_attach_contexts_to_it(env):
    c, _, sf = env
    created = c.post("/backend/configs", json={"name": "  Bank  ", "description": "For banks"}, headers=hdr(EDITOR))
    assert created.status_code == 201
    body = created.get_json()
    assert (body["name"], body["description"], body["current_version"]) == ("Bank", "For banks", 0)
    assert c.get(f"/backend/configs/{body['id']}/contexts", headers=hdr(VIEWER)).status_code == 200
    context = new_context(c)
    attached = c.put(f"/backend/configs/{body['id']}/contexts", json={"overall_context_ids": [context["id"]]}, headers=hdr(EDITOR))
    assert attached.status_code == 200
    with sf() as s:
        assert s.get(Config, body["id"]).current_version == 1 and s.get(Config, body["id"]).project_id == P1


@pytest.mark.parametrize("payload", [{}, {"name": ""}, {"name": 5}, {"name": "x" * 300}, {"name": "A", "description": 3},
                                     {"name": "A", "owner": 1}, [], "A"])
def test_create_a_config_refuses_a_bad_body(env, payload):
    c, _, sf = env
    assert c.post("/backend/configs", json=payload, headers=hdr(EDITOR)).status_code == 400
    with sf() as s:
        assert s.query(Config).count() == 0


def _draft_run(c, **extra):
    return c.post("/backend/runs", json={"name": "r", "source_ids": [1], **extra}, headers=hdr(EDITOR))


def _ready_to_start(c, fake, rid):
    fake.upload_artifact(P1, "questionnaire-1-runs", f"runs/{rid}/input/questionnaire.xlsx", b"PK...")
    assert c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": "questionnaire.xlsx"}]}, headers=hdr(EDITOR)).status_code == 201
    with_session(c)


def test_run_create_takes_a_live_config_of_the_project_only(env):
    c, _, sf = env
    config_id, _ = new_config(sf)
    assert _draft_run(c, config_id=config_id).get_json()["config_id"] == config_id
    assert _draft_run(c, config_id=999).status_code == 400
    assert _draft_run(c, config_id=0).status_code == 400
    assert _draft_run(c, config_id=True).status_code == 400
    with sf() as s:
        foreign = Config(project_id=P2, name="Other", current_version=0)
        gone = Config(project_id=P1, name="Gone", current_version=0, is_deleted=True)
        s.add_all([foreign, gone])
        s.commit()
        foreign_id, gone_id = foreign.id, gone.id
    for refused in (foreign_id, gone_id):
        response = _draft_run(c, config_id=refused)
        assert response.status_code == 400 and response.get_json()["error"] == "unknown config"


def test_first_start_pins_the_latest_config_version_and_later_edits_do_not_move_it(env):
    c, fake, sf = env
    first = new_context(c, name="One")
    config_id, version_one = new_config(sf, [version_id_of(sf, first["id"])])
    draft = _draft_run(c, config_id=config_id).get_json()
    rid = draft["id"]
    assert draft["config_version_id"] is None     # nothing is pinned in a draft
    _ready_to_start(c, fake, rid)
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR)).status_code == 202
    second = new_context(c, name="Two")
    assert c.put(f"/backend/configs/{config_id}/contexts", json={"overall_context_ids": [second["id"]]},
                 headers=hdr(EDITOR)).status_code == 200
    with sf() as s:
        assert s.get(Run, rid).config_version_id == version_one
        assert s.get(Config, config_id).current_version == 2


def test_start_takes_the_version_that_is_latest_at_that_moment(env):
    c, fake, sf = env
    config_id, _ = new_config(sf)
    rid = _draft_run(c, config_id=config_id).get_json()["id"]
    _ready_to_start(c, fake, rid)
    second = new_context(c, name="Two")
    assert c.put(f"/backend/configs/{config_id}/contexts", json={"overall_context_ids": [second["id"]]},
                 headers=hdr(EDITOR)).status_code == 200
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR)).status_code == 202
    with sf() as s:
        latest = s.execute(select(ConfigVersion).where(ConfigVersion.config_id == config_id)
                           .order_by(ConfigVersion.version.desc())).scalars().first()
        assert latest.version == 2 and s.get(Run, rid).config_version_id == latest.id


def test_a_config_with_no_version_pins_nothing(env):
    c, fake, sf = env
    created = c.post("/backend/configs", json={"name": "Empty"}, headers=hdr(EDITOR)).get_json()
    rid = _draft_run(c, config_id=created["id"]).get_json()["id"]
    _ready_to_start(c, fake, rid)
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR)).status_code == 202
    with sf() as s:
        run = s.get(Run, rid)
        assert run.config_id == created["id"] and run.config_version_id is None


def test_start_is_refused_when_the_config_was_deleted_after_the_run_was_created(env):
    c, fake, sf = env
    config_id, _ = new_config(sf)
    rid = _draft_run(c, config_id=config_id).get_json()["id"]
    _ready_to_start(c, fake, rid)
    with sf() as s:
        s.get(Config, config_id).is_deleted = True
        s.commit()
    refused = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR))
    assert refused.status_code == 409 and "config" in refused.get_json()["error"]
    with sf() as s:
        assert s.get(Run, rid).status == "draft"


def test_start_after_review_keeps_the_pinned_version_when_the_config_or_a_context_changed(env):
    c, fake, sf = env
    first = new_context(c, name="One")
    config_id, version_one = new_config(sf, [version_id_of(sf, first["id"])])
    rid = _draft_run(c, config_id=config_id, review_questions=True).get_json()["id"]
    _ready_to_start(c, fake, rid)
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR)).status_code == 202
    with sf() as s:                    # the worker has extracted the questions and parked the run
        run = s.get(Run, rid)
        run.status, run.stage, run.worker_credential = "review_pending", None, None
        s.add(RunQuestion(project_id=P1, run_id=rid, ordinal=1, text_original="Is there a handbook?", location={}))
        s.commit()
    second = new_context(c, name="Two")
    assert c.put(f"/backend/configs/{config_id}/contexts", json={"overall_context_ids": [second["id"]]},
                 headers=hdr(EDITOR)).status_code == 200
    assert c.delete(f"/backend/contexts/{first['id']}?confirm=true", headers=hdr(ADMIN)).status_code == 200
    resumed = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR), query_string={"revision": 0})
    assert resumed.status_code == 202 and resumed.get_json()["status"] == "checking_config"
    with sf() as s:
        assert s.get(Run, rid).config_version_id == version_one


def test_start_is_refused_when_the_config_names_a_deleted_context(env):
    c, fake, sf = env
    created = new_context(c)
    _, config_version_id = new_config(sf, [version_id_of(sf, created["id"])])
    c.delete(f"/backend/contexts/{created['id']}?confirm=true", headers=hdr(ADMIN))
    rid = c.post("/backend/runs", json={"name": "r", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()["id"]
    fake.upload_artifact(P1, "questionnaire-1-runs", f"runs/{rid}/input/questionnaire.xlsx", b"PK...")
    c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": "questionnaire.xlsx"}]}, headers=hdr(EDITOR))
    with sf() as s:
        s.get(Run, rid).config_version_id = config_version_id
        s.commit()
    with_session(c)
    response = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR))
    assert response.status_code == 409 and "deleted" in response.get_json()["error"]
