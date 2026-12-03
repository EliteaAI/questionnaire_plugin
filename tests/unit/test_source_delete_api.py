"""DELETE /backend/sources/<id>: the warning for configs that use the source, the confirm, and the new config versions."""

import datetime as dt

import pytest
from plugins.questionnaire_plugin.core.configs import service as configs_service
from plugins.questionnaire_plugin.core.contexts.service import VersionConflict
from plugins.questionnaire_plugin.core.db.base import utcnow
from plugins.questionnaire_plugin.core.db.models import (
    Config,
    ConfigVersion,
    Run,
    Source,
)
from plugins.questionnaire_plugin.tests.unit import test_configs_api, test_contexts_api
from plugins.questionnaire_plugin.tests.unit.test_api_authz import (
    ADMIN,
    EDITOR,
    P1,
    P2,
    VIEWER,
    hdr,
)
from plugins.questionnaire_plugin.tests.unit.test_runs_api import with_session

env = test_contexts_api.env
add_source = test_configs_api.add_source
make = test_configs_api.make
save = test_configs_api.save
CONFLICT = "changed by someone else, reload"
WARNING = "a config uses this source; confirm to delete it"


def delete(c, source_id, user=ADMIN, project=P1, **query):
    return c.delete(f"/backend/sources/{source_id}", headers=hdr(user, project=project), query_string=query)


def confirm_with(c, source_id, config_ids, **query):
    return delete(c, source_id, confirm="true", configs=",".join(str(i) for i in config_ids), **query)


def is_deleted(sf, source_id):
    with sf() as s:
        return s.get(Source, source_id).is_deleted


def versions_of(sf, config_id):
    with sf() as s:
        rows = s.query(ConfigVersion).filter_by(config_id=config_id).order_by(ConfigVersion.version).all()
        return [{**{f: getattr(r, f) for f in configs_service.COPIED_FIELDS}, "version": r.version, "id": r.id,
                 "change_note": r.change_note, "created_by": r.created_by} for r in rows]


def test_a_source_no_config_uses_is_deleted_at_once_with_no_warning(env):
    c, _, sf = env
    other, third = add_source(sf), add_source(sf)
    config_id = make(c, sources=[other])["id"]
    first = delete(c, 1)
    assert first.status_code == 200 and first.get_json() == {"ok": True, "configs": []}
    assert is_deleted(sf, 1) and not is_deleted(sf, other)
    assert len(versions_of(sf, config_id)) == 1
    # a valid list that names a config the source never had changes nothing
    listed = delete(c, third, confirm="true", configs=str(config_id))
    assert listed.status_code == 200 and listed.get_json()["configs"] == []
    assert len(versions_of(sf, config_id)) == 1
    assert delete(c, 1).status_code == 404                                  # already deleted


def test_a_source_two_configs_use_is_refused_and_both_are_named(env):
    c, _, sf = env
    first = make(c, name="Alpha")["id"]
    second = make(c, name="Beta")["id"]
    refused = delete(c, 1)
    body = refused.get_json()
    assert refused.status_code == 409 and body["ok"] is False and body["error"] == WARNING
    assert body["configs"] == [{"config_id": first, "name": "Alpha"}, {"config_id": second, "name": "Beta"}]
    assert not is_deleted(sf, 1)
    assert len(versions_of(sf, first)) == 1 and len(versions_of(sf, second)) == 1
    only_flag = delete(c, 1, confirm="true")           # a confirm with no list names no config
    assert only_flag.status_code == 409 and len(only_flag.get_json()["configs"]) == 2
    assert not is_deleted(sf, 1)


def test_only_the_current_version_of_a_live_config_counts(env):
    c, _, sf = env
    other = add_source(sf)
    moved = make(c, name="Moved")["id"]
    assert save(c, moved, 1, sources=[other]).status_code == 200          # v1 holds source 1, v2 does not
    gone = make(c, name="Gone")["id"]
    live = make(c, name="Live")["id"]
    with sf() as s:
        s.get(Config, gone).is_deleted = True
        foreign = Config(project_id=P2, name="Foreign", current_version=1)
        s.add(foreign)
        s.flush()
        s.add(ConfigVersion(project_id=P2, config_id=foreign.id, version=1, sources=[1], created_at=utcnow()))
        s.commit()
    refused = delete(c, 1)
    assert refused.status_code == 409
    assert refused.get_json()["configs"] == [{"config_id": live, "name": "Live"}]
    done = confirm_with(c, 1, [live])
    assert done.status_code == 200 and done.get_json()["configs"] == [{"config_id": live, "name": "Live"}]
    assert len(versions_of(sf, moved)) == 2 and len(versions_of(sf, gone)) == 1


def test_a_confirmed_delete_gives_each_config_a_version_without_the_source(env):
    c, _, sf = env
    other, third = add_source(sf), add_source(sf)
    context = test_contexts_api.new_context(c)
    config_id = make(c, sources=[other, 1, third], overall_context_ids=[context["id"]])["id"]
    before = versions_of(sf, config_id)[0]
    done = confirm_with(c, 1, [config_id])
    assert done.status_code == 200, done.get_json()
    assert is_deleted(sf, 1)
    rows = versions_of(sf, config_id)
    assert [r["version"] for r in rows] == [1, 2]
    new = rows[1]
    assert new["sources"] == [other, third]
    assert new["change_note"] == "source Lib deleted" and new["created_by"] == ADMIN
    for field in configs_service.COPIED_FIELDS:
        if field != "sources":
            assert new[field] == before[field], field
    assert rows[0] == before and 1 in rows[0]["sources"]                  # the earlier version keeps the id
    with sf() as s:
        assert s.get(Config, config_id).current_version == 2


def test_a_run_started_after_the_delete_uses_the_new_version(env):
    c, fake, sf = env
    other = add_source(sf)
    config_id = make(c, sources=[1, other])["id"]
    rid = c.post("/backend/runs", json={"name": "r", "config_id": config_id}, headers=hdr(EDITOR)).get_json()["id"]
    fake.upload_artifact(P1, "questionnaire-1-runs", f"runs/{rid}/input/a.xlsx", b"x")
    assert c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": "a.xlsx"}]}, headers=hdr(EDITOR)).status_code == 201
    assert delete(c, 1).status_code == 409
    assert confirm_with(c, 1, [config_id]).status_code == 200
    with_session(c)
    started = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR))
    assert started.status_code == 202, started.get_json()
    with sf() as s:
        run = s.get(Run, rid)
        assert run.source_ids == [other]
        assert run.config_version_id == versions_of(sf, config_id)[1]["id"]


def test_a_config_whose_only_source_is_deleted_gets_an_empty_list_and_its_draft_cannot_start(env):
    c, fake, sf = env
    config_id = make(c, sources=[1])["id"]
    rid = c.post("/backend/runs", json={"name": "r", "config_id": config_id}, headers=hdr(EDITOR)).get_json()["id"]
    fake.upload_artifact(P1, "questionnaire-1-runs", f"runs/{rid}/input/a.xlsx", b"x")
    assert c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": "a.xlsx"}]}, headers=hdr(EDITOR)).status_code == 201
    assert delete(c, 1).status_code == 409
    assert confirm_with(c, 1, [config_id]).status_code == 200
    assert versions_of(sf, config_id)[1]["sources"] == []
    with_session(c)
    refused = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR))
    assert refused.status_code == 400 and refused.get_json()["error"] == "one of the sources no longer exists"


def test_deleting_the_first_source_of_three_saves_a_version_that_a_later_save_accepts(env):
    c, _, sf = env
    second, third = add_source(sf), add_source(sf)
    config_id = make(c, sources=[1, second, third])["id"]
    assert confirm_with(c, 1, [config_id]).status_code == 200
    assert versions_of(sf, config_id)[1]["sources"] == [second, third]
    latest = c.get(f"/backend/configs/{config_id}", headers=hdr(VIEWER)).get_json()
    assert latest["current_version"] == 2 and latest["latest"]["sources"] == [second, third]
    assert save(c, config_id, 2, sources=[third, second]).status_code == 200   # the saved list is valid for a new save
    created = c.post("/backend/runs", json={"name": "r", "config_id": config_id}, headers=hdr(EDITOR))
    assert created.status_code == 201 and created.get_json()["source_ids"] == [third, second]


def test_a_stored_version_that_a_save_would_refuse_does_not_block_the_confirm(env):
    c, _, sf = env
    second, third, gone = add_source(sf), add_source(sf), add_source(sf, deleted=True)
    config_id = make(c)["id"]
    stored = [third, 1, second, gone]                    # not in id order, and one id is soft-deleted already
    with sf() as s:
        config = s.get(Config, config_id)
        first = versions_of(sf, config_id)[0]
        s.add(ConfigVersion(project_id=P1, config_id=config_id, version=2, sources=stored, created_at=utcnow(),
                            **{f: first[f] for f in configs_service.COPIED_FIELDS if f != "sources"}))
        config.current_version = 2
        s.commit()
    done = confirm_with(c, 1, [config_id])
    assert done.status_code == 200, done.get_json()
    assert versions_of(sf, config_id)[2]["sources"] == [third, second, gone]
    assert is_deleted(sf, 1)


def test_a_confirm_that_misses_a_new_config_is_refused_with_the_new_list(env):
    c, _, sf = env
    seen = make(c, name="Seen")["id"]
    assert delete(c, 1).get_json()["configs"] == [{"config_id": seen, "name": "Seen"}]
    late = make(c, name="Late")["id"]                                   # created after the admin saw the list
    refused = confirm_with(c, 1, [seen])
    assert refused.status_code == 409
    assert [i["config_id"] for i in refused.get_json()["configs"]] == [seen, late]
    assert not is_deleted(sf, 1) and len(versions_of(sf, seen)) == 1 and len(versions_of(sf, late)) == 1
    # a config of the list that no longer uses the source, or does not exist, is no reason to refuse
    done = confirm_with(c, 1, [seen, late, 4242])
    assert done.status_code == 200 and [i["config_id"] for i in done.get_json()["configs"]] == [seen, late]
    assert is_deleted(sf, 1)


def test_an_empty_config_list_is_an_empty_list_and_covers_no_user(env):
    c, _, sf = env
    config_id = make(c)["id"]
    unused = add_source(sf)
    done = delete(c, unused, configs="")
    assert done.status_code == 200 and done.get_json() == {"ok": True, "configs": []}, done.get_json()
    assert is_deleted(sf, unused)
    # a confirm with the empty list does not cover a config that uses the source
    refused = delete(c, 1, confirm="true", configs="")
    assert refused.status_code == 409 and refused.get_json()["error"] == WARNING
    assert [i["config_id"] for i in refused.get_json()["configs"]] == [config_id]
    assert not is_deleted(sf, 1) and len(versions_of(sf, config_id)) == 1


@pytest.mark.parametrize("bad", ["abc", "-1", "0", "1,,2", "1,", " 1", "2147483648", "99999999999999999999",
                                 "١٢", ",".join(["1"] * 501)],
                         ids=["word", "negative", "zero", "empty_part", "trailing_comma", "space", "over_max_id",
                              "very_long", "arabic_digits", "501_ids"])
def test_a_confirm_with_a_bad_config_list_is_refused(env, bad):
    c, _, sf = env
    config_id = make(c)["id"]
    refused = delete(c, 1, confirm="true", configs=bad)
    assert refused.status_code == 400, refused.get_json()
    assert refused.get_json()["ok"] is False and "configs" in refused.get_json()["error"]
    assert not is_deleted(sf, 1) and len(versions_of(sf, config_id)) == 1


def test_the_largest_allowed_config_list_is_accepted(env):
    c, _, sf = env
    config_id = make(c)["id"]
    ids = [config_id] + list(range(config_id + 1, config_id + 500))
    assert len(ids) == 500
    assert confirm_with(c, 1, ids).status_code == 200
    assert is_deleted(sf, 1)


def test_a_lost_race_with_a_config_save_changes_nothing(env, monkeypatch):
    c, _, sf = env
    first, second = make(c, name="Alpha")["id"], make(c, name="Beta")["id"]
    real = configs_service._write_version
    calls = []

    def lose_the_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise VersionConflict
        return real(*args, **kwargs)

    monkeypatch.setattr(configs_service, "_write_version", lose_the_second)
    refused = confirm_with(c, 1, [first, second])
    assert refused.status_code == 409 and refused.get_json()["error"] == CONFLICT
    assert len(calls) == 2
    assert not is_deleted(sf, 1)
    with sf() as s:
        assert [s.get(Config, i).current_version for i in (first, second)] == [1, 1]
    assert len(versions_of(sf, first)) == 1 and len(versions_of(sf, second)) == 1


@pytest.mark.parametrize("query", [{}, {"confirm": "true"}, {"confirm": "true", "configs": "1"}],
                         ids=["plain", "confirm", "confirm_and_list"])
def test_a_running_sync_refuses_before_the_config_check(env, query):
    c, _, sf = env
    config_id = make(c)["id"]
    with sf() as s:
        row = s.get(Source, 1)
        row.sync_state, row.sync_lock_until = "indexing", utcnow() + dt.timedelta(minutes=5)
        s.commit()
    refused = delete(c, 1, **query)
    assert refused.status_code == 409, refused.get_json()
    assert refused.get_json() == {"ok": False, "error": "a sync is running"}
    assert not is_deleted(sf, 1) and len(versions_of(sf, config_id)) == 1


def test_only_an_admin_can_confirm_a_delete(env):
    c, _, sf = env
    config_id = make(c)["id"]
    for user in (EDITOR, VIEWER):
        refused = delete(c, 1, user=user, confirm="true", configs=str(config_id))
        assert refused.status_code == 403, refused.get_json()
    other_project = delete(c, 1, project=P2, confirm="true", configs=str(config_id))
    assert other_project.status_code == 404
    assert not is_deleted(sf, 1) and len(versions_of(sf, config_id)) == 1
