"""Who refreshes a source's knowledge map, and with which sign-in: the claim, the worker and the two sync entries."""

import datetime as dt
import threading
import time

import pytest
from cryptography.fernet import Fernet
from plugins.questionnaire_plugin.core.crypto import CredentialBox, SessionMaterial
from plugins.questionnaire_plugin.core.db.base import utcnow
from plugins.questionnaire_plugin.core.db.models import (
    MAP_DUE_PREDICATE,
    CatalogItem,
    Run,
    Source,
    SourceSync,
    Topic,
)
from plugins.questionnaire_plugin.core.pipeline.runtime import (
    FakeRunServices,
    RunServices,
)
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.platform.llm import FakeLlmClient
from plugins.questionnaire_plugin.core.platform.roles import StaticRoleResolver
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.core.sources.knowledge_map import (
    MAP_LEASE_SECONDS,
    NO_SIGN_IN,
    claim_map_refresh,
    run_map_refresh,
)
from plugins.questionnaire_plugin.tests.conftest import make_plugin_app
from plugins.questionnaire_plugin.tests.unit.test_api_authz import (
    EDITOR,
    P1,
    SECRET,
    hdr,
)
from plugins.questionnaire_plugin.worker.main import Worker
from sqlalchemy import event

P = 1
KEY = Fernet.generate_key().decode()
TOPICS = '{"topics": [{"label": "Backups", "summary": "Nightly.", "chunks": [1]}]}'


def _platform():
    fake = FakePlatformClient(search_results=[{"page_content": "text", "metadata": {"chunk_id": "c1"}, "score": 1.0}])
    fake.create_toolkit(P, toolkit_type="artifact", name="t", settings={})
    return fake


def _services(llm=None):
    return FakeRunServices(platform=_platform(), llm=llm or FakeLlmClient([TOPICS]))


def _source(s, name="docs"):
    source = Source(project_id=P, name=name, type="uploaded_files", scope={}, toolkit_id=1, index_name="qsrc1")
    s.add(source)
    s.flush()
    s.add(CatalogItem(project_id=P, source_id=source.id, item_key="a.txt", kind="file", name="a.txt", version="v1",
                      metadata_={}))
    return source.id


def _row(s, source_id, state="due", claimed=None, credential=b"sealed"):
    row = SourceSync(project_id=P, source_id=source_id, trigger="manual", status="finished", started_at=utcnow(),
                     map_state=state, map_claimed_at=claimed, map_credential=credential)
    s.add(row)
    s.flush()
    return row.id


def _states(sf):
    with sf() as s:
        return [(row.map_state, row.map_credential) for row in s.query(SourceSync).order_by(SourceSync.id)]


def _claim(sf):
    with sf() as s:
        claim = claim_map_refresh(s)
        s.commit()
        return claim


def _wait_for(check):
    deadline = time.monotonic() + 10
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.01)


# --------------------------------------------------------------------- claim


@pytest.mark.parametrize("state", [None, "done", "failed", "waiting", "skipped"])
def test_only_a_due_refresh_is_claimed(session_factory, state):
    with session_factory() as s:
        _row(s, _source(s), state)
        s.commit()
    assert _claim(session_factory) is None


def test_the_newest_due_refresh_of_a_source_is_claimed_and_the_older_ones_are_skipped(session_factory):
    with session_factory() as s:
        sid = _source(s)
        _row(s, sid, credential=b"old")
        newest = _row(s, sid, credential=b"new")
        s.commit()
    claim = _claim(session_factory)
    assert (claim.sync_id, claim.source_id, claim.project_id, claim.credential) == (newest, sid, P, b"new")
    assert "new" not in repr(claim)
    assert _states(session_factory) == [("skipped", None), ("running", b"new")]
    assert _claim(session_factory) is None


def test_a_source_that_is_being_refreshed_is_left_alone_and_another_source_is_taken(session_factory):
    with session_factory() as s:
        busy, free = _source(s, "busy"), _source(s, "free")
        _row(s, busy, "running", utcnow() - dt.timedelta(seconds=MAP_LEASE_SECONDS - 60))
        _row(s, busy)
        wanted = _row(s, free)
        s.commit()
    assert _claim(session_factory).sync_id == wanted
    assert [state for state, _ in _states(session_factory)] == ["running", "due", "running"]


def test_the_claim_poll_holds_the_predicate_of_the_partial_index_as_literal_text(session_factory):
    statements = []
    with session_factory() as s:
        _row(s, _source(s))
        s.commit()
        event.listen(s.get_bind(), "before_cursor_execute", lambda conn, cur, sql, *rest: statements.append(sql))
        claim_map_refresh(s)
    assert MAP_DUE_PREDICATE in statements[0]


@pytest.mark.parametrize("map_state", ["due", "running"])
@pytest.mark.parametrize("opened", ["running", "finalising", "listing"])
def test_a_source_with_an_open_sync_is_not_claimed_until_the_sync_ends(session_factory, opened, map_state):
    lapsed = utcnow() - dt.timedelta(seconds=MAP_LEASE_SECONDS + 1)
    with session_factory() as s:
        syncing, free = _source(s, "syncing"), _source(s, "free")
        waiting = _row(s, syncing, map_state, lapsed if map_state == "running" else None)
        other = _row(s, free)
        if opened == "listing":
            source = s.get(Source, syncing)
            source.sync_state, source.sync_lock_until = "indexing", utcnow() + dt.timedelta(minutes=5)
        else:
            s.add(SourceSync(project_id=P, source_id=syncing, trigger="manual", status=opened, started_at=utcnow()))
        s.commit()
    assert _claim(session_factory).sync_id == other
    assert _claim(session_factory) is None
    assert _states(session_factory)[0] == (map_state, b"sealed")
    with session_factory() as s:
        # A listing whose lock ran out and a sync that failed are over, although the source did not return to idle.
        if opened == "listing":
            s.get(Source, syncing).sync_lock_until = utcnow() - dt.timedelta(seconds=1)
        else:
            s.query(SourceSync).filter_by(status=opened, source_id=syncing, map_state=None).one().status = "failed"
            s.get(Source, syncing).sync_state = "error"
        s.commit()
    assert _claim(session_factory).sync_id == waiting


def test_a_deleted_source_is_claimed_although_a_sync_of_it_never_ended(session_factory):
    with session_factory() as s:
        sid = _source(s)
        due = _row(s, sid)
        s.add(SourceSync(project_id=P, source_id=sid, trigger="manual", status="running", started_at=utcnow()))
        s.get(Source, sid).is_deleted = True
        s.commit()
    assert _claim(session_factory).sync_id == due


def test_a_refresh_whose_worker_stopped_renewing_is_claimed_again(session_factory):
    with session_factory() as s:
        stale = _row(s, _source(s), "running", utcnow() - dt.timedelta(seconds=MAP_LEASE_SECONDS + 1))
        s.commit()
    assert _claim(session_factory).sync_id == stale


# ------------------------------------------------------------------ identity


@pytest.mark.parametrize("credential", [None, b"not a sealed session"])
def test_a_refresh_without_a_usable_sign_in_waits_and_drops_it(session_factory, credential):
    with session_factory() as s:
        _row(s, _source(s), credential=credential)
        s.commit()
    services = RunServices("http://platform", CredentialBox(KEY))
    report = run_map_refresh(session_factory, _claim(session_factory), services)
    assert (report["state"], report["reason"]) == ("waiting", NO_SIGN_IN)
    assert _states(session_factory) == [("waiting", None)]


class _BrokenServices:
    def clients_for(self, sealed, project_id):
        raise ValueError("secret-session-text")


def test_clients_that_cannot_be_built_end_the_refresh_as_failed(session_factory, caplog):
    with session_factory() as s:
        _row(s, _source(s))
        s.commit()
    assert run_map_refresh(session_factory, _claim(session_factory), _BrokenServices())["state"] == "failed"
    assert _states(session_factory) == [("failed", None)] and "secret-session-text" not in caplog.text


@pytest.mark.parametrize("services", [
    RunServices("http://platform", CredentialBox(KEY)), FakeRunServices(platform=None, llm=None)])
def test_the_clients_of_a_run_are_the_clients_of_its_sealed_session(services, monkeypatch):
    asked = []
    monkeypatch.setattr(type(services), "clients_for", lambda self, sealed, project_id: asked.append((sealed, project_id)))
    services.clients(Run(project_id=9, worker_credential=b"sealed"))
    assert asked == [(b"sealed", 9)]


def test_a_sealed_session_gives_clients_of_the_project():
    box = CredentialBox(KEY)
    clients = RunServices("http://platform", box).clients_for(box.seal(SessionMaterial("p_auth_session", "v")), 7)
    try:
        assert clients.llm.project_id == 7
    finally:
        clients.close()


# -------------------------------------------------------------------- worker


def _worker(sf, sqlite_url, services):
    settings = Settings(database_url=sqlite_url, worker_max_runs=1, lease_seconds=30, heartbeat_seconds=5,
                        poll_seconds=0.02, stage_set="noop")
    return Worker(settings, sf, services=services, shutdown_grace_seconds=10)


def test_one_map_refresh_runs_at_a_time_while_run_claims_go_on(session_factory, sqlite_url):
    release, started = threading.Event(), threading.Event()

    def answer(_messages):
        started.set()
        assert release.wait(10)
        return TOPICS

    with session_factory() as s:
        _row(s, _source(s, "first"))
        _row(s, _source(s, "second"))
        s.add(Run(project_id=P, name="Run", status=lifecycle.QUEUED, source_ids=[], files=[]))
        s.commit()
    worker = _worker(session_factory, sqlite_url, _services(FakeLlmClient(answer)))
    try:
        assert worker._refresh_map_if_due() is True
        assert started.wait(10)
        assert worker._refresh_map_if_due() is False
        assert worker._claim_if_capacity() is True
    finally:
        release.set()
    worker._map_thread.join(10)
    assert [state for state, _ in _states(session_factory)] == ["done", "due"]
    assert worker._refresh_map_if_due() is True
    worker._map_thread.join(10)
    assert [state for state, _ in _states(session_factory)] == ["done", "done"]


def test_the_worker_loop_refreshes_a_due_map(session_factory, sqlite_url):
    with session_factory() as s:
        _row(s, _source(s))
        s.commit()
    worker = _worker(session_factory, sqlite_url, _services())
    loop = threading.Thread(target=worker.serve_forever, daemon=True)
    loop.start()
    try:
        _wait_for(lambda: _states(session_factory) == [("done", None)])
    finally:
        worker.request_stop()
        loop.join(10)
    assert not loop.is_alive()
    with session_factory() as s:
        assert [t.label for t in s.query(Topic)] == ["Backups"]


@pytest.mark.parametrize("stopped, services", [(True, "fake"), (False, None)])
def test_a_stopping_worker_or_one_without_services_claims_no_map(session_factory, sqlite_url, stopped, services):
    with session_factory() as s:
        _row(s, _source(s))
        s.commit()
    worker = _worker(session_factory, sqlite_url, _services() if services else None)
    if stopped:
        worker.request_stop()
    assert worker._refresh_map_if_due() is False
    assert _states(session_factory) == [("due", b"sealed")]


# ------------------------------------------------------------- sync entries


@pytest.mark.parametrize("cookie, key, sealed", [
    ("p_auth_session=abc", KEY, True), (None, KEY, False), ("other=1", KEY, False), ("p_auth_session=abc", None, False),
    ("p_auth_session=abc", "", False), ("p_auth_session=abc", "not-a-fernet-key", False),
    ("p_auth_session=abc", "ключ", False)])
def test_sync_now_stores_the_sealed_session_when_it_can_and_answers_the_same_without(
        session_factory, sqlite_url, cookie, key, sealed):
    settings = Settings(database_url=sqlite_url, ui_host_shared_secret=SECRET, platform_api_url="http://platform",
                        credential_key=key)
    platform = FakePlatformClient()
    app, _ = make_plugin_app(session_factory, settings, StaticRoleResolver({(P1, EDITOR): ["editor"]}),
                             platform=platform)
    client = app.test_client(use_cookies=False)   # so the Cookie header below reaches the route as it is
    sid = client.post("/backend/sources", json={"name": "Lib"}, headers=hdr(EDITOR)).get_json()["id"]
    platform.upload_artifact(P1, f"questionnaire-{P1}-src-{sid}", "a.pdf", b"%PDF")
    headers = {**hdr(EDITOR), **({"Cookie": cookie} if cookie else {})}
    response = client.post(f"/backend/sources/{sid}/sync", json={}, headers=headers)
    assert response.status_code == 202 and "map_credential" not in response.get_data(as_text=True)
    with session_factory() as s:
        stored = s.query(SourceSync).one().map_credential
    if sealed:
        assert CredentialBox(KEY).open(stored) == SessionMaterial("p_auth_session", "abc")
    else:
        assert stored is None
