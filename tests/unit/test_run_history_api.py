"""Run history routes: list filters and search, starters, input file download, the config version chosen at create,
and the clone that outlives a deleted original."""

import datetime as dt

import pytest
from cryptography.fernet import Fernet
from plugins.questionnaire_plugin.core.db.models import (
    Config,
    ConfigVersion,
    Run,
    RunAnswer,
    RunExport,
    RunQuestion,
    Source,
)
from plugins.questionnaire_plugin.core.platform.errors import PlatformError
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.platform.roles import StaticRoleResolver
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.core.sources.service import MAX_ID
from plugins.questionnaire_plugin.tests.conftest import make_plugin_app
from plugins.questionnaire_plugin.tests.unit import test_contexts_api
from plugins.questionnaire_plugin.tests.unit.test_api_authz import (
    ADMIN,
    EDITOR,
    P1,
    P2,
    SECRET,
    STRANGER,
    VIEWER,
    hdr,
)
from plugins.questionnaire_plugin.tests.unit.test_configs_api import (
    add_source,
    make,
    save,
)
from plugins.questionnaire_plugin.tests.unit.test_runs_api import with_session
from sqlalchemy import select

KEY = Fernet.generate_key().decode()
UNKNOWN_ROLE = 14
BUCKET = f"questionnaire-{P1}-runs"
DAY = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.UTC)


@pytest.fixture
def names():
    """The platform names of the users: ``{user_id: name}``; an id that is missing has no name."""
    return {EDITOR: "Eda Editor", ADMIN: "Adam Admin"}


@pytest.fixture
def env(session_factory, sqlite_url, names):
    settings = Settings(database_url=sqlite_url, ui_host_shared_secret=SECRET, platform_api_url="http://platform",
                        credential_key=KEY)
    roles = StaticRoleResolver({(P1, ADMIN): ["admin"], (P1, EDITOR): ["editor"], (P1, VIEWER): ["viewer"],
                                (P1, UNKNOWN_ROLE): ["auditor"], (P2, ADMIN): ["admin"]})
    fake = FakePlatformClient()
    app, _ = make_plugin_app(session_factory, settings, roles, platform=fake, user_name_of=names.get)
    with session_factory() as s:
        s.add(Source(project_id=P1, name="Lib", type="uploaded_files", scope={}, status="ok"))
        s.commit()
    return app.test_client(), fake, session_factory


def _seed(sf, **runs):
    """One run per keyword (the keyword is the key of the returned dict); ``project_id`` defaults to P1."""
    with sf() as s:
        rows = {key: Run(**{"project_id": P1, "name": key, "created_at": DAY, **fields}) for key, fields in runs.items()}
        s.add_all(rows.values())
        s.commit()
        return {key: row.id for key, row in rows.items()}


def _listed(c, user=VIEWER, **query):
    response = c.get("/backend/runs", query_string={"limit": 200, **query}, headers=hdr(user))
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _names(c, **query):
    return {item["name"] for item in _listed(c, **query)["items"]}


def _started(c, fake, **body):
    """A run created with ``body`` (a name and the sources by default), given one input file and started."""
    created = c.post("/backend/runs", json={"name": "r", "source_ids": [1], **body}, headers=hdr(EDITOR))
    assert created.status_code == 201, created.get_json()
    rid = created.get_json()["id"]
    test_contexts_api._ready_to_start(c, fake, rid)
    started = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR))
    assert started.status_code == 202, started.get_json()
    return rid


def _settle(sf, rid, status=lifecycle.FINISHED, **fields):
    with sf() as s:
        run = s.get(Run, rid)
        run.status, run.worker_credential = status, None
        for key, value in fields.items():
            setattr(run, key, value)
        s.commit()


# ------------------------------------------------------------------------------------------ list filters

STATUSES_BY_GROUP = {
    "review": {"review_pending"},
    "running": {"created", "queued", "syncing", "extracting", "checking_config", "answering", "checking",
                "translating", "exporting"},
    "paused": {"paused"},
    "waiting": {"waiting_user", "waiting_clarification"},
    "finished": {"finished"},
    "cancelled": {"cancelled"},
    "failed": {"failed"},
}


@pytest.mark.parametrize("group", sorted(STATUSES_BY_GROUP))
def test_runs_list_filters_by_state_group(env, group):
    c, _fake, sf = env
    every_status = set().union(*STATUSES_BY_GROUP.values()) | {"draft"}
    _seed(sf, **{status: {"status": status} for status in every_status})
    _seed(sf, foreign={"status": "finished", "project_id": P2})
    body = _listed(c, state=group)
    assert {item["name"] for item in body["items"]} == STATUSES_BY_GROUP[group]
    assert body["total"] == len(STATUSES_BY_GROUP[group])
    # a draft is in no group; the old `status` key and no key at all still work
    assert "draft" not in _names(c, state=group)
    assert _names(c, status="draft") == {"draft"}
    assert _names(c) == every_status


def test_runs_list_filters_by_config_starter_and_date(env):
    c, _fake, sf = env
    with sf() as s:
        config = Config(project_id=P1, name="Vendor", current_version=0)
        s.add(config)
        s.commit()
        config_id = config.id
    _seed(sf,
          # SQLite returns naive times, so a started run also gets its finish time (the duration subtracts them)
          early={"status": "finished", "started_by": EDITOR, "started_at": DAY - dt.timedelta(days=10),
                 "finished_at": DAY - dt.timedelta(days=10)},
          late={"status": "finished", "started_by": ADMIN, "started_at": DAY, "finished_at": DAY, "config_id": config_id},
          draft={"status": "draft", "started_by": EDITOR, "created_at": DAY + dt.timedelta(days=1)})
    assert _names(c, config_id=config_id) == {"late"}
    assert _names(c, started_by=EDITOR) == {"early", "draft"}
    assert _names(c, started_by=ADMIN, config_id=config_id) == {"late"}
    assert _names(c, started_by=str(MAX_ID)) == set()
    # `from` is a UTC day, `to` includes its whole day, and a run that never started is dated by its creation
    assert _names(c, **{"from": "2026-12-01"}) == {"late", "draft"}
    assert _names(c, to="2026-12-01") == {"early", "late"}
    assert _names(c, **{"from": "2026-12-01", "to": "2026-12-01"}) == {"late"}
    assert _names(c, **{"from": "2026-11-21", "to": "2026-11-21"}) == {"early"}
    assert _names(c, **{"from": "2026-12-02"}) == {"draft"}
    total = _listed(c, started_by=EDITOR, limit=1)
    assert (total["total"], len(total["items"])) == (2, 1)


def test_runs_list_search_matches_name_file_config_and_starter_but_not_answers(env):
    c, fake, sf = env
    with sf() as s:
        config = Config(project_id=P1, name="Vendor Review", current_version=0)
        foreign_config = Config(project_id=P2, name="Vendor Review", current_version=0)
        s.add_all([config, foreign_config])
        s.commit()
        config_id, foreign_config_id = config.id, foreign_config.id
    ids = _seed(sf,
                byname={"name": "Zürich 100% done", "status": "finished"},
                bycfg={"config_id": config_id, "status": "finished"},
                bystarter={"started_by": 4, "started_by_name": "Jürgen", "status": "finished"},
                plain={"status": "finished"},
                foreign={"project_id": P2, "name": "Zürich 100% done", "config_id": foreign_config_id,
                         "started_by_name": "Jürgen"})
    # the file name comes from the files route, so the search reads what that route stores
    created = c.post("/backend/runs", json={"name": "with file", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()
    fake.upload_artifact(P1, BUCKET, f"runs/{created['id']}/input/Quarterly_Report.XLSX", b"x")
    assert c.post(f"/backend/runs/{created['id']}/files", json={"files": [{"name": "Quarterly_Report.XLSX"}]},
                  headers=hdr(EDITOR)).status_code == 201
    with sf() as s:
        question = RunQuestion(project_id=P1, run_id=ids["plain"], ordinal=1, text_original="Is the vault secret?",
                               location={})
        s.add(question)
        s.flush()
        s.add(RunAnswer(project_id=P1, run_id=ids["plain"], run_question_id=question.id, status="answered",
                        answer_en="The hidden answer", created_at=DAY))
        s.commit()
    assert _names(c, q="ZÜRICH") == {"Zürich 100% done"}
    assert _names(c, q="100%") == {"Zürich 100% done"} and _names(c, q="%") == {"Zürich 100% done"}
    assert _names(c, q="_") == {"with file"}          # `_` matches itself, not any character
    assert _names(c, q="quarterly_report") == {"with file"} and _names(c, q="quarterlyxreport") == set()
    assert _names(c, q="jürgen") == {"bystarter"}
    assert _names(c, q="vendor") == {"bycfg"}
    assert _names(c, q="secret") == set() and _names(c, q="hidden") == set()
    assert _names(c, q="   ") == {"Zürich 100% done", "bycfg", "bystarter", "plain", "with file"}
    assert _listed(c, q="vendor")["total"] == 1


@pytest.mark.parametrize("query", [
    {"state": "bogus"}, {"state": "draft"}, {"status": "nope"},
    {"config_id": "0"}, {"config_id": str(MAX_ID + 1)}, {"config_id": "true"}, {"config_id": "-1"},
    {"started_by": "9" * 400}, {"started_by": "1.5"}, {"started_by": "١٢"},
    {"from": "2026-13-01"}, {"to": "yesterday"}, {"from": "20261201"},
    {"from": "2026-12-02", "to": "2026-12-01"},
    {"q": "x" * 201}, {"q": "a\x00b"}, {"q": "a\nb"},
], ids=lambda query: repr(query)[:40])
def test_runs_list_refuses_bad_filter_values(env, query):
    c, _fake, sf = env
    _seed(sf, one={"status": "finished"})
    refused = c.get("/backend/runs", query_string=query, headers=hdr(VIEWER))
    assert refused.status_code == 400, refused.get_json()
    body = refused.get_json()
    assert body["ok"] is False and isinstance(body["error"], str) and "Traceback" not in body["error"]


def test_runs_list_takes_a_search_of_exactly_the_cap(env):
    c, _fake, sf = env
    _seed(sf, one={"status": "finished"})
    assert c.get("/backend/runs", query_string={"q": "x" * 200}, headers=hdr(VIEWER)).status_code == 200
    assert c.get("/backend/runs", query_string={"q": "é" * 200}, headers=hdr(VIEWER)).status_code == 200


# ------------------------------------------------------------------------------- starter name and cost

def test_list_and_detail_show_the_starter_name_and_the_cost_tokens(env, names):
    c, fake, sf = env
    created = c.post("/backend/runs", json={"name": "r", "source_ids": [1]}, headers=hdr(EDITOR))
    assert created.get_json()["started_by_name"] == "Eda Editor"
    rid = created.get_json()["id"]
    test_contexts_api._ready_to_start(c, fake, rid)
    # the admin starts the run: the name that is stored follows the user who started it
    started = c.post(f"/backend/runs/{rid}/start", headers=hdr(ADMIN))
    assert started.status_code == 202, started.get_json()
    cost = {"amount": 1.5, "currency": "USD", "tokens_in": 1200, "tokens_out": 300}
    _settle(sf, rid, cost=cost)
    listed = next(item for item in _listed(c)["items"] if item["id"] == rid)
    detail = c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()
    for body in (listed, detail):
        assert (body["started_by"], body["started_by_name"]) == (ADMIN, "Adam Admin")
        assert body["cost"] == cost
    # a lookup that fails stores no name, and the run is still made
    names.clear()
    nameless = c.post("/backend/runs", json={"name": "n", "source_ids": [1]}, headers=hdr(EDITOR))
    assert nameless.status_code == 201 and nameless.get_json()["started_by_name"] is None
    with sf() as s:
        assert s.get(Run, nameless.get_json()["id"]).started_by_name is None


@pytest.mark.parametrize("confirming_user, expected", [(EDITOR, "Eda Editor"), (ADMIN, None)],
                         ids=["same_user_keeps_the_name", "other_user_stores_none"])
def test_confirm_after_review_with_a_failing_name_lookup_keeps_only_the_name_of_the_same_user(
        env, names, confirming_user, expected):
    c, fake, sf = env
    rid = _started(c, fake)
    _settle(sf, rid, lifecycle.REVIEW_PENDING)
    with sf() as s:
        s.add(RunQuestion(project_id=P1, run_id=rid, ordinal=1, text_original="Q1?", location={}))
        s.commit()
    names.clear()           # the lookup fails now
    confirmed = c.post(f"/backend/runs/{rid}/start", headers=hdr(confirming_user), query_string={"revision": 0})
    assert confirmed.status_code == 202, confirmed.get_json()
    with sf() as s:
        run = s.get(Run, rid)
        assert (run.started_by, run.started_by_name) == (confirming_user, expected)


# --------------------------------------------------------------------------------------------- starters

def test_starters_list_is_project_scoped_and_open_to_every_member(env):
    c, _fake, sf = env
    _seed(sf,
          a={"started_by": 5, "started_by_name": "Old Name"},
          b={"started_by": 6},
          c={"started_by": 5, "started_by_name": "New Name"},
          d={"started_by": 5},                              # the newest run has no name: the newest stored name wins
          e={"started_by": None, "started_by_name": "Nobody"},
          foreign={"project_id": P2, "started_by": 7, "started_by_name": "Elsewhere"})
    for user in (VIEWER, EDITOR, ADMIN):
        response = c.get("/backend/runs/starters", headers=hdr(user))
        assert response.status_code == 200, response.get_json()
        assert response.get_json() == {"items": [{"id": 5, "name": "New Name"}, {"id": 6, "name": None}]}
    assert c.get("/backend/runs/starters", headers=hdr(STRANGER)).status_code == 403
    assert c.get("/backend/runs/starters", headers=hdr(EDITOR, project=P2)).status_code == 403
    assert c.get("/backend/runs/starters", headers=hdr(ADMIN, project=P2)).get_json() == {
        "items": [{"id": 7, "name": "Elsewhere"}]}
    assert c.post("/backend/runs/starters", headers=hdr(EDITOR)).status_code in (404, 405)


def test_starters_list_holds_at_most_200_users(env):
    c, _fake, sf = env
    _seed(sf, **{f"r{n}": {"started_by": n} for n in range(1, 202)})
    items = c.get("/backend/runs/starters", headers=hdr(VIEWER)).get_json()["items"]
    assert len(items) == 200 and items[0]["id"] == 201       # the newest users are kept


# ------------------------------------------------------------------------------------- input download

def _file_run(c, fake, sf, name="Überblick.xlsx", data=b"PK\x03\x04 input"):
    created = c.post("/backend/runs", json={"name": "r", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()
    rid = created["id"]
    fake.upload_artifact(P1, BUCKET, f"runs/{rid}/input/{name}", data)
    assert c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": name}]}, headers=hdr(EDITOR)).status_code == 201
    return rid


def test_input_file_download_returns_the_stored_file_to_every_member(env):
    c, fake, sf = env
    rid = _file_run(c, fake, sf)
    for user in (VIEWER, EDITOR, ADMIN, UNKNOWN_ROLE):
        response = c.get(f"/backend/runs/{rid}/files/0/download", headers=hdr(user))
        assert response.status_code == 200, user
        assert response.data == b"PK\x03\x04 input"
        assert response.headers["Content-Type"] == "application/octet-stream"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Content-Disposition"] == (
            "attachment; filename=\"_berblick.xlsx\"; filename*=UTF-8''%C3%9Cberblick.xlsx")
    assert c.get(f"/backend/runs/{rid}/files/0/download", headers=hdr(STRANGER)).status_code == 403
    # a run of another project is not found, and neither is a position that is not in the list
    assert c.get(f"/backend/runs/{rid}/files/0/download", headers=hdr(ADMIN, project=P2)).status_code == 404
    for index in (1, 10, 10_000_000_000_000):
        assert c.get(f"/backend/runs/{rid}/files/{index}/download", headers=hdr(VIEWER)).status_code == 404, index
    assert c.get(f"/backend/runs/{rid}/files/-1/download", headers=hdr(VIEWER)).status_code == 404
    assert c.get(f"/backend/runs/{rid + 99}/files/0/download", headers=hdr(VIEWER)).status_code == 404


def test_input_file_download_answers_404_when_the_file_is_gone_and_502_when_the_platform_fails(env):
    c, fake, sf = env
    rid = _file_run(c, fake, sf, name="a.xlsx")
    fake.fail_with, fake.fail_on = PlatformError("boom", kind="server_error"), {"download_artifact"}
    failed = c.get(f"/backend/runs/{rid}/files/0/download", headers=hdr(VIEWER))
    assert failed.status_code == 502 and "boom" not in failed.get_data(as_text=True)
    fake.fail_with = None
    fake.delete_artifact(P1, BUCKET, f"runs/{rid}/input/a.xlsx")
    gone = c.get(f"/backend/runs/{rid}/files/0/download", headers=hdr(VIEWER))
    assert gone.status_code == 404 and gone.get_json()["error"] == "input file is gone"


@pytest.mark.parametrize("entry, expected_status", [
    ({"name": 'a"b\r\nc.xlsx', "key": "runs/KEY/input/ok.xlsx"}, 200),
    ({"name": "x.xlsx", "key": "runs/KEY/input/../../other/secret"}, 404),
    ({"name": "x.xlsx"}, 404),                          # no stored key: the input path of its name, which is not there
    ({"key": "runs/KEY/input/ok.xlsx"}, 200),           # no name: the last part of the key
    ({"name": "x.xlsx", "key": ""}, 404),
    ("not an object", 404),
    (None, 404),
], ids=["header_breaking_name", "dotdot_key", "no_key", "no_name", "empty_key", "string_entry", "null_entry"])
def test_input_file_download_survives_odd_stored_entries(env, entry, expected_status):
    c, fake, sf = env
    rid = _seed(sf, odd={"status": "finished"})["odd"]
    fake.upload_artifact(P1, BUCKET, f"runs/{rid}/input/ok.xlsx", b"data")
    if isinstance(entry, dict):
        entry = {key: value.replace("KEY", str(rid)) if isinstance(value, str) else value for key, value in entry.items()}
    with sf() as s:
        s.get(Run, rid).files = [entry]
        s.commit()
    response = c.get(f"/backend/runs/{rid}/files/0/download", headers=hdr(VIEWER))
    assert response.status_code == expected_status, response.get_data(as_text=True)
    if expected_status == 200:
        disposition = response.headers["Content-Disposition"]
        assert "\r" not in disposition and "\n" not in disposition and disposition.count('"') == 2


# --------------------------------------------------------------------------------- config version pin

def _two_versions(c, sf):
    """A config with version 1 (source 1) and version 2 (sources 1 and 2); returns the config id and the version ids."""
    config = make(c)
    second = add_source(sf)
    assert save(c, config["id"], 1, sources=[1, second]).status_code == 200
    with sf() as s:
        ids = {v.version: v.id for v in s.execute(select(ConfigVersion).where(ConfigVersion.config_id == config["id"])).scalars()}
    return config["id"], ids, second


def test_new_run_from_a_config_version_pins_it_and_keeps_it_at_start(env):
    c, fake, sf = env
    config_id, versions, second = _two_versions(c, sf)
    pinned = c.post("/backend/runs", json={"name": "old", "config_id": config_id, "config_version": 1}, headers=hdr(EDITOR))
    assert pinned.status_code == 201, pinned.get_json()
    body = pinned.get_json()
    assert (body["config_version_id"], body["config_version"], body["source_ids"]) == (versions[1], 1, [1])
    # without the key the run takes the latest version at start, with that version's sources
    latest = c.post("/backend/runs", json={"name": "new", "config_id": config_id}, headers=hdr(EDITOR)).get_json()
    assert (latest["config_version_id"], latest["source_ids"]) == (None, [1, second])

    test_contexts_api._ready_to_start(c, fake, body["id"])
    started = c.post(f"/backend/runs/{body['id']}/start", headers=hdr(EDITOR))
    assert started.status_code == 202, started.get_json()
    assert (started.get_json()["config_version_id"], started.get_json()["source_ids"]) == (versions[1], [1])
    test_contexts_api._ready_to_start(c, fake, latest["id"])
    assert c.post(f"/backend/runs/{latest['id']}/start", headers=hdr(EDITOR)).get_json()["config_version_id"] == versions[2]
    with sf() as s:
        assert s.get(Run, body["id"]).config_version_id == versions[1]


@pytest.mark.parametrize("body, fragment", [
    ({"config_id": "C", "config_version": 99}, "unknown config version"),
    ({"config_id": "C", "config_version": 0}, "config_version"),
    ({"config_id": "C", "config_version": -1}, "config_version"),
    ({"config_id": "C", "config_version": MAX_ID + 1}, "config_version"),
    ({"config_id": "C", "config_version": True}, "config_version"),
    ({"config_id": "C", "config_version": "1"}, "config_version"),
    ({"config_id": "C", "config_version": [1]}, "config_version"),
    ({"config_id": "C", "config_version": 1.5}, "config_version"),
    ({"config_version": 1}, "needs config_id"),
    ({"config_id": "C", "config_version": 1, "source_ids": [1, 2]}, "sources come from the config"),
], ids=["unknown", "zero", "negative", "over_cap", "bool", "string", "list", "float", "no_config", "other_sources"])
def test_create_refuses_a_bad_config_version(env, body, fragment):
    c, _fake, sf = env
    config_id, _versions, _second = _two_versions(c, sf)
    payload = {"name": "r", **{k: (config_id if v == "C" else v) for k, v in body.items()}}
    refused = c.post("/backend/runs", json=payload, headers=hdr(EDITOR))
    assert refused.status_code == 400 and fragment in refused.get_json()["error"], refused.get_json()
    with sf() as s:
        assert s.query(Run).count() == 0


def test_a_version_of_another_config_or_a_config_with_no_version_is_unknown(env):
    c, _fake, sf = env
    config = make(c)
    with sf() as s:
        empty = Config(project_id=P1, name="Empty", current_version=0)
        s.add(empty)
        s.commit()
        empty_id = empty.id
    refused = c.post("/backend/runs", json={"name": "r", "config_id": empty_id, "config_version": 1}, headers=hdr(EDITOR))
    assert refused.status_code == 400 and refused.get_json()["error"] == "unknown config version"
    assert c.post("/backend/runs", json={"name": "r", "config_id": config["id"], "config_version": 1},
                  headers=hdr(EDITOR)).status_code == 201


def test_a_clone_of_a_run_with_no_pin_never_pins_the_latest_at_start(env):
    c, fake, sf = env
    with sf() as s:
        config = Config(project_id=P1, name="Early", current_version=0)
        s.add(config)
        s.commit()
        config_id = config.id
    rid = _started(c, fake, config_id=config_id)
    with sf() as s:
        assert s.get(Run, rid).config_version_id is None
    _settle(sf, rid)
    clone_id = c.post(f"/backend/runs/{rid}/clone", headers=hdr(EDITOR)).get_json()["id"]
    second = add_source(sf)
    with sf() as s:
        s.add(ConfigVersion(project_id=P1, config_id=config_id, version=1, created_at=DAY, sources=[second]))
        s.get(Config, config_id).current_version = 1
        s.commit()
    started = c.post(f"/backend/runs/{clone_id}/start", headers=hdr(EDITOR))
    assert started.status_code == 202, started.get_json()
    with sf() as s:
        clone = s.get(Run, clone_id)
        assert (clone.config_version_id, clone.source_ids) == (None, [1])


@pytest.mark.parametrize("change", ["same_sources", "sources_changed"])
def test_continue_of_a_run_pinned_at_create_pins_the_latest_version(env, change):
    c, fake, sf = env
    config_id, versions, _second = _two_versions(c, sf)
    if change == "same_sources":
        assert save(c, config_id, 2, sources=[1, _second]).status_code == 200      # version 3 holds the same sources as version 2
    rid = _started(c, fake, config_id=config_id, config_version=2, source_ids=[])
    if change == "sources_changed":
        # the run keeps the sources of version 2; a later version that lists other sources is refused at Continue
        assert save(c, config_id, 2, sources=[1]).status_code == 200
    _settle(sf, rid, lifecycle.WAITING_CLARIFICATION, stage=lifecycle.CHECKING_CONFIG)
    with_session(c)
    response = c.post(f"/backend/runs/{rid}/continue", headers=hdr(EDITOR))
    with sf() as s:
        run = s.get(Run, rid)
        if change == "same_sources":
            assert response.status_code == 202, response.get_json()
            assert s.get(ConfigVersion, run.config_version_id).version == 3
        else:
            assert response.status_code == 409 and "sources of the config changed" in response.get_json()["error"]
            assert run.config_version_id == versions[2] and run.status == lifecycle.WAITING_CLARIFICATION


# ---------------------------------------------------------------------- clone and delete leave rows alone

def _state_of(sf, rid):
    """Every column of the run, its questions, its exports and its stored input keys."""
    with sf() as s:
        run = s.get(Run, rid)
        columns = {column.key: getattr(run, column.key) for column in Run.__table__.columns}
        questions = [(q.ordinal, q.text_original, q.excluded_by_user) for q in
                     s.execute(select(RunQuestion).where(RunQuestion.run_id == rid).order_by(RunQuestion.ordinal)).scalars()]
        exports = [(e.id, e.artifact_key, e.row_count) for e in
                   s.execute(select(RunExport).where(RunExport.run_id == rid)).scalars()]
        return columns, questions, exports, [f.get("key") for f in run.files]


def test_clone_and_new_run_from_config_leave_the_original_row_and_files_unchanged(env):
    c, fake, sf = env
    config_id, _versions, _second = _two_versions(c, sf)
    rid = _started(c, fake, config_id=config_id, config_version=1, source_ids=[])
    _settle(sf, rid)
    with sf() as s:
        s.add(RunQuestion(project_id=P1, run_id=rid, ordinal=1, text_original="Q?", location={}))
        s.add(RunExport(project_id=P1, run_id=rid, kind="xlsx", artifact_key=f"runs/{rid}/export/a.xlsx",
                        created_at=DAY, row_count=1))
        s.commit()
    before = _state_of(sf, rid)
    stored = fake.download_artifact(P1, BUCKET, before[3][0])
    clone = c.post(f"/backend/runs/{rid}/clone", headers=hdr(EDITOR))
    assert clone.status_code == 201, clone.get_json()
    again = c.post("/backend/runs", json={"name": "from config", "config_id": config_id, "config_version": 1},
                   headers=hdr(EDITOR))
    assert again.status_code == 201, again.get_json()
    assert _state_of(sf, rid) == before
    assert fake.download_artifact(P1, BUCKET, before[3][0]) == stored
    body = clone.get_json()
    assert (body["cloned_from_id"], body["parent_run_id"], body["parent_deleted"], body["started_by_name"]) == (
        rid, rid, False, "Eda Editor")
    with sf() as s:
        copy = s.get(Run, body["id"])
        assert copy.file_names == s.get(Run, rid).file_names and copy.file_names == "questionnaire.xlsx"


def test_delete_of_an_original_keeps_its_clone_working_and_marked_deleted(env):
    c, fake, sf = env
    rid = _started(c, fake)
    _settle(sf, rid)
    clone_id = c.post(f"/backend/runs/{rid}/clone", headers=hdr(EDITOR)).get_json()["id"]
    for user in (EDITOR, VIEWER, UNKNOWN_ROLE, STRANGER):
        assert c.delete(f"/backend/runs/{rid}", headers=hdr(user)).status_code == 403, user
    assert c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).status_code == 200
    assert c.delete(f"/backend/runs/{rid}", headers=hdr(ADMIN)).status_code == 200
    assert c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).status_code == 404
    clone = c.get(f"/backend/runs/{clone_id}", headers=hdr(VIEWER)).get_json()
    assert (clone["cloned_from_id"], clone["parent_run_id"], clone["parent_deleted"]) == (rid, None, True)
    assert clone["relation"] == "clone"
    # the clone starts, and its copied input file still downloads: the delete removes no stored file
    with_session(c)
    assert c.post(f"/backend/runs/{clone_id}/start", headers=hdr(EDITOR)).status_code == 202
    download = c.get(f"/backend/runs/{clone_id}/files/0/download", headers=hdr(VIEWER))
    assert download.status_code == 200 and download.data == b"PK..."
    listed = next(item for item in _listed(c)["items"] if item["id"] == clone_id)
    assert listed["parent_deleted"] is True
