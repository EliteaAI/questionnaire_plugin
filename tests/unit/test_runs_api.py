"""Run lifecycle routes (M1): files, start (credential capture), resume, pause, cancel,
answers paging, exports; authorization for owner/editor, viewer, foreign project, no session."""

import datetime as dt
import io

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import event

from plugins.questionnaire_plugin.core.crypto import CredentialBox
from plugins.questionnaire_plugin.core.db.base import utcnow
from plugins.questionnaire_plugin.core.db.models import Run, RunAnswer, RunEvent, RunQuestion, Source
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.platform.roles import StaticRoleResolver
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.tests.conftest import make_plugin_app
from plugins.questionnaire_plugin.tests.unit.test_api_authz import ADMIN, EDITOR, P1, P2, SECRET, VIEWER, hdr

KEY = Fernet.generate_key().decode()


def with_session(client):
    """The Werkzeug client ignores a raw Cookie header; use its jar like a browser would."""
    client.set_cookie("other", "1")
    client.set_cookie("centry_auth_session", "sess-abc-123")


def without_session(client):
    client.delete_cookie("centry_auth_session")


@pytest.fixture
def env(session_factory, sqlite_url):
    settings = Settings(database_url=sqlite_url, ui_host_shared_secret=SECRET, platform_api_url="http://platform",
                        credential_key=KEY)
    roles = StaticRoleResolver({(P1, ADMIN): ["admin"], (P1, EDITOR): ["editor"], (P1, VIEWER): ["viewer"], (P2, ADMIN): ["admin"]})
    fake = FakePlatformClient()
    app, module = make_plugin_app(session_factory, settings, roles, platform=fake)
    with session_factory() as s:
        s.add(Source(project_id=P1, name="Lib", type="uploaded_files", scope={}, status="ok")); s.commit()
    return app.test_client(), fake, session_factory


def test_run_create_requires_known_sources(env):
    c, fake, sf = env
    assert c.post("/backend/runs", json={"name": "r", "source_ids": [99]}, headers=hdr(EDITOR)).status_code == 400
    assert c.post("/backend/runs", json={"name": "r", "source_ids": [0]}, headers=hdr(EDITOR)).status_code == 400
    created = c.post("/backend/runs", json={"name": "r", "source_ids": [1, 1]}, headers=hdr(EDITOR)).get_json()
    assert created["status"] == "draft" and created["source_ids"] == [1]


def test_run_create_stores_the_review_flag_and_refuses_a_bad_one(env):
    c, _fake, sf = env
    plain = c.post("/backend/runs", json={"name": "r", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()
    assert "review_questions" not in plain["progress"]
    held = c.post("/backend/runs", json={"name": "r", "source_ids": [1], "review_questions": True}, headers=hdr(EDITOR))
    assert held.status_code == 201 and held.get_json()["progress"]["review_questions"] is True
    with sf() as s:
        assert s.get(Run, held.get_json()["id"]).progress == {"review_questions": True}
    for bad in ("yes", 1, None):
        refused = c.post("/backend/runs", json={"name": "r", "source_ids": [1], "review_questions": bad}, headers=hdr(EDITOR))
        assert refused.status_code == 400 and "review_questions" in refused.get_json()["error"]


def _review_pending_run(c, fake, sf):
    rid = _started_run(c, fake)
    with sf() as s:
        run = s.get(Run, rid)
        run.status, run.stage, run.worker_credential = lifecycle.REVIEW_PENDING, None, None
        s.commit()
    return rid


def test_start_from_review_pending_sets_status_and_stage_and_a_new_credential(env):
    c, fake, sf = env
    rid = _review_pending_run(c, fake, sf)
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(VIEWER)).status_code == 403
    without_session(c)
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR)).status_code == 401
    with_session(c)
    started = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR))
    assert started.status_code == 202 and started.get_json()["status"] == "checking_config"
    with sf() as s:
        run = s.get(Run, rid)
        assert (run.status, run.stage) == (lifecycle.CHECKING_CONFIG, lifecycle.CHECKING_CONFIG)
        assert run.queued_at is not None and run.worker_credential and b"sess-abc-123" not in run.worker_credential
        messages = [e.message for e in s.query(RunEvent).filter_by(run_id=rid)]
    assert "answering started after review" in messages
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR)).status_code == 409    # no second start


@pytest.mark.parametrize("status", [lifecycle.QUEUED, lifecycle.EXTRACTING, lifecycle.PAUSED, lifecycle.FINISHED])
def test_start_is_refused_in_every_other_state(env, status):
    c, fake, sf = env
    rid = _started_run(c, fake)
    with sf() as s:
        s.get(Run, rid).status = status
        s.commit()
    refused = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR))
    assert refused.status_code == 409 and refused.get_json()["error"] == f"run is {status}"


def test_cancel_in_review_pending_ends_the_run(env):
    c, fake, sf = env
    rid = _review_pending_run(c, fake, sf)
    assert c.post(f"/backend/runs/{rid}/cancel", headers=hdr(EDITOR)).get_json()["status"] == "cancelled"
    with sf() as s:
        assert s.get(Run, rid).status == lifecycle.CANCELLED


def test_run_extra_context_accepts_20000_and_refuses_20001(env):
    c, fake, sf = env
    ok = c.post("/backend/runs", json={"name": "r", "source_ids": [1], "extra_context": "x" * 20000}, headers=hdr(EDITOR))
    assert ok.status_code == 201 and len(ok.get_json()["extra_context"]) == 20000
    refused = c.post("/backend/runs", json={"name": "r", "source_ids": [1], "extra_context": "x" * 20001}, headers=hdr(EDITOR))
    assert refused.status_code == 400 and "20000" in refused.get_json()["error"]


def test_files_start_and_credential_capture(env):
    c, fake, sf = env
    rid = c.post("/backend/runs", json={"name": "r", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()["id"]
    with_session(c)
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR)).status_code == 400   # no files
    assert c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": "q.pdf"}]}, headers=hdr(EDITOR)).status_code == 400
    assert c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": "../x.xlsx"}]}, headers=hdr(EDITOR)).status_code == 400
    assert c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": "questionnaire.xlsx"}]}, headers=hdr(EDITOR)).status_code == 400  # not uploaded
    fake.upload_artifact(P1, "questionnaire-1-runs", f"runs/{rid}/input/questionnaire.xlsx", b"PK...")
    ok = c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": "questionnaire.xlsx"}]}, headers=hdr(EDITOR))
    assert ok.status_code == 201 and ok.get_json()["files"] == [{"name": "questionnaire.xlsx", "size": 5}]
    assert ok.get_json()["upload"]["prefix"] == f"runs/{rid}/input/"
    assert c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": "questionnaire.xlsx"}]}, headers=hdr(VIEWER)).status_code == 403
    # start without a platform session cookie is refused; with it the credential is stored encrypted
    without_session(c)
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR)).status_code == 401
    with_session(c)
    started = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR))
    assert started.status_code == 202 and started.get_json()["status"] == "queued"
    with sf() as s:
        run = s.get(Run, rid)
        assert run.worker_credential and b"sess-abc-123" not in run.worker_credential
        material = CredentialBox(KEY).open(run.worker_credential)
        assert (material.cookie_name, material.cookie_value) == ("centry_auth_session", "sess-abc-123")
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR)).status_code == 409
    assert c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": "questionnaire.xlsx"}]}, headers=hdr(EDITOR)).status_code == 409
    # foreign project sees nothing
    for path in ("files", "start", "resume", "pause", "cancel", "exports"):
        assert c.post(f"/backend/runs/{rid}/{path}", headers=hdr(ADMIN, project=P2),
                      json={"files": [{"name": "b.xlsx"}]} if path == "files" else None).status_code == 404
    assert c.get(f"/backend/runs/{rid}/answers", headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.get(f"/backend/runs/{rid}/answers").status_code == 403


def test_word_files_are_registered_and_other_formats_refused(env):
    c, fake, _sf = env
    rid = c.post("/backend/runs", json={"name": "r", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()["id"]
    for name in ("q.pdf", "q.doc", "q.docx.exe"):
        refused = c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": name}]}, headers=hdr(EDITOR))
        assert refused.status_code == 400, refused.get_data(as_text=True)
    fake.upload_artifact(P1, "questionnaire-1-runs", f"runs/{rid}/input/q.docx", b"PK")
    ok = c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": "q.docx"}]}, headers=hdr(EDITOR))
    assert ok.status_code == 201, ok.get_data(as_text=True)
    assert ok.get_json()["files"] == [{"name": "q.docx", "size": 2}]


SKIPPED = [{"location": {"file": "q.docx", "sheet": "Text", "row": 1}, "text": "Instructions", "reason": "heading"}]


def _extracted_run(sf, *, status=lifecycle.REVIEW_PENDING, total=3, language="de", project=P1):
    with sf() as s:
        run = Run(project_id=project, name="lang", status=status, language=language,
                  progress={"total": total, "extraction": {"skipped": list(SKIPPED), "skipped_total": 1}})
        s.add(run); s.commit()
        return run.id


def _language_events(sf, rid):
    with sf() as s:
        return s.query(RunEvent).filter_by(run_id=rid, stage="language").order_by(RunEvent.id).all()


def test_editor_changes_the_language_without_touching_progress(env):
    c, _fake, sf = env
    rid = _extracted_run(sf)
    with sf() as s:
        before = s.get(Run, rid).progress
    changed = c.post(f"/backend/runs/{rid}/language", json={"language": " FR "}, headers=hdr(EDITOR))
    assert changed.status_code == 200, changed.get_data(as_text=True)
    body = changed.get_json()
    assert body["language"] == "fr" and body["language_changed_at"]
    events = _language_events(sf, rid)
    assert len(events) == 1 and events[0].data["old"] == "de" and events[0].data["new"] == "fr"
    with sf() as s:
        assert s.get(Run, rid).progress == before
        assert s.query(RunQuestion).filter_by(run_id=rid).count() == 0
    detail = c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()
    assert detail["language"] == "fr" and detail["language_changed_at"] == body["language_changed_at"]


def test_language_changed_at_helper_adds_the_key_only_after_a_language_event(env):
    from plugins.questionnaire_plugin.routes.api import add_language_changed_at
    c, _fake, sf = env
    rid = _extracted_run(sf)
    with sf() as s:
        before = {}
        add_language_changed_at(s, P1, rid, before)
    assert before == {}
    assert c.post(f"/backend/runs/{rid}/language", json={"language": "fr"}, headers=hdr(EDITOR)).status_code == 200
    with sf() as s:
        after = {}
        add_language_changed_at(s, P1, rid, after)
    assert after["language_changed_at"] == _language_events(sf, rid)[0].ts.isoformat()


def test_same_language_again_writes_no_event(env):
    c, _fake, sf = env
    rid = _extracted_run(sf, language="de")
    same = c.post(f"/backend/runs/{rid}/language", json={"language": "de"}, headers=hdr(EDITOR))
    assert same.status_code == 200 and same.get_json()["language"] == "de"
    assert "language_changed_at" not in same.get_json()
    assert _language_events(sf, rid) == []


@pytest.mark.parametrize("status", [lifecycle.REVIEW_PENDING, lifecycle.ANSWERING, lifecycle.PAUSED, lifecycle.FAILED,
                                    lifecycle.WAITING_USER, lifecycle.FINISHED, lifecycle.CANCELLED])
def test_language_can_change_after_extraction_in_every_later_status(env, status):
    c, _fake, sf = env
    rid = _extracted_run(sf, status=status)
    changed = c.post(f"/backend/runs/{rid}/language", json={"language": "nl"}, headers=hdr(EDITOR))
    assert changed.status_code == 200, changed.get_data(as_text=True)
    assert changed.get_json()["language"] == "nl"


def test_language_route_refuses_a_viewer_a_stranger_and_another_project(env):
    c, _fake, sf = env
    rid = _extracted_run(sf)
    assert c.post(f"/backend/runs/{rid}/language", json={"language": "fr"}, headers=hdr(VIEWER)).status_code == 403
    assert c.post(f"/backend/runs/{rid}/language", json={"language": "fr"}).status_code == 403
    assert c.post(f"/backend/runs/{rid}/language", json={"language": "fr"}, headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.post("/backend/runs/9999/language", json={"language": "fr"}, headers=hdr(EDITOR)).status_code == 404
    with sf() as s:
        assert s.get(Run, rid).language == "de"
    assert _language_events(sf, rid) == []


@pytest.mark.parametrize("body", [[], {}, {"language": ""}, {"language": "e"}, {"language": "english"}, {"language": "e1"},
                                  {"language": 5}, {"language": None}, {"language": "fr", "extra": 1}, {"lang": "fr"}])
def test_language_route_refuses_a_bad_body(env, body):
    c, _fake, sf = env
    rid = _extracted_run(sf)
    bad = c.post(f"/backend/runs/{rid}/language", json=body, headers=hdr(EDITOR))
    assert bad.status_code == 400, bad.get_data(as_text=True)
    assert c.post(f"/backend/runs/{rid}/language", data="not json", headers=hdr(EDITOR)).status_code == 400
    with sf() as s:
        assert s.get(Run, rid).language == "de"


@pytest.mark.parametrize("status,total", [(lifecycle.DRAFT, 0), (lifecycle.QUEUED, 0), (lifecycle.SYNCING, 0),
                                          (lifecycle.EXTRACTING, 5), (lifecycle.QUEUED, 3),
                                          (lifecycle.REVIEW_PENDING, 0)])
def test_language_route_refuses_before_the_questions_exist(env, status, total):
    c, _fake, sf = env
    rid = _extracted_run(sf, status=status, total=total)
    refused = c.post(f"/backend/runs/{rid}/language", json={"language": "fr"}, headers=hdr(EDITOR))
    assert refused.status_code == 409, refused.get_data(as_text=True)
    assert "extracted" in refused.get_json()["error"]
    with sf() as s:
        assert s.get(Run, rid).language == "de"
    assert _language_events(sf, rid) == []


def test_runs_list_leaves_out_the_skipped_list_and_the_detail_has_it(env):
    c, _fake, sf = env
    rid = _extracted_run(sf)
    listed = c.get("/backend/runs", headers=hdr(VIEWER)).get_json()["items"]
    extraction = next(r for r in listed if r["id"] == rid)["progress"]["extraction"]
    assert "skipped" not in extraction and extraction["skipped_total"] == 1
    detail = c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()
    assert detail["progress"]["extraction"]["skipped"] == SKIPPED
    with sf() as s:
        assert s.get(Run, rid).progress["extraction"]["skipped"] == SKIPPED     # the list is only hidden, not dropped
    with_session(c)
    assert c.post(f"/backend/runs/{rid}/cancel", headers=hdr(EDITOR)).get_json()["progress"]["extraction"]["skipped"] == SKIPPED


def test_run_detail_reports_the_queue_position(env):
    c, _fake, sf = env
    with sf() as s:
        first = Run(project_id=P1, name="first", status=lifecycle.QUEUED)
        other_project = Run(project_id=P2, name="other", status=lifecycle.QUEUED)
        draft = Run(project_id=P1, name="draft", status=lifecycle.DRAFT)
        s.add_all([first, other_project, draft]); s.flush()
        s.add(Run(project_id=P1, name="second", status=lifecycle.QUEUED)); s.commit()
        first_id, draft_id = first.id, draft.id
        second_id = s.query(Run).filter_by(name="second").one().id
    # a run of another project stands in the same line: the limit is per installation
    assert c.get(f"/backend/runs/{first_id}", headers=hdr(VIEWER)).get_json()["queue_position"] == 1
    assert c.get(f"/backend/runs/{second_id}", headers=hdr(VIEWER)).get_json()["queue_position"] == 3
    assert c.get(f"/backend/runs/{draft_id}", headers=hdr(VIEWER)).get_json()["queue_position"] is None
    with_session(c)
    assert c.post(f"/backend/runs/{first_id}/pause", headers=hdr(EDITOR)).get_json()["queue_position"] is None
    assert c.get(f"/backend/runs/{second_id}", headers=hdr(VIEWER)).get_json()["queue_position"] == 2


def test_pause_resume_cancel_rules(env):
    c, fake, sf = env
    rid = c.post("/backend/runs", json={"name": "r", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()["id"]
    fake.upload_artifact(P1, "questionnaire-1-runs", f"runs/{rid}/input/a.xlsx", b"x")
    assert c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": "a.xlsx"}]}, headers=hdr(EDITOR)).status_code == 201
    with_session(c)
    assert c.post(f"/backend/runs/{rid}/resume", headers=hdr(EDITOR)).status_code == 409   # draft
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR)).status_code == 202
    assert c.post(f"/backend/runs/{rid}/pause", headers=hdr(VIEWER)).status_code == 403
    paused = c.post(f"/backend/runs/{rid}/pause", headers=hdr(EDITOR))
    assert paused.status_code == 202 and paused.get_json()["status"] == "paused" and paused.get_json()["pause_reason"] == "user"
    # pretend the worker paused it mid-answering with an expired credential
    with sf() as s:
        run = s.get(Run, rid); run.status = lifecycle.PAUSED; run.stage = "answering"; run.pause_reason = "credential_expired"
        run.worker_credential = None; s.commit()
    without_session(c)
    assert c.post(f"/backend/runs/{rid}/resume", headers=hdr(EDITOR)).status_code == 401
    with_session(c)
    resumed = c.post(f"/backend/runs/{rid}/resume", headers=hdr(EDITOR)).get_json()
    assert resumed["status"] == "answering" and resumed["pause_reason"] is None
    with sf() as s:
        assert s.get(Run, rid).worker_credential is not None
    cancelled = c.post(f"/backend/runs/{rid}/cancel", headers=hdr(EDITOR)).get_json()
    assert cancelled["status"] == "answering"       # running: the worker cancels at the next checkpoint
    with sf() as s:
        assert s.get(Run, rid).cancel_requested is True
        run = s.get(Run, rid); run.status = lifecycle.FAILED; run.cancel_requested = False; s.commit()
    assert c.post(f"/backend/runs/{rid}/cancel", headers=hdr(EDITOR)).get_json()["status"] == "cancelled"
    assert c.post(f"/backend/runs/{rid}/cancel", headers=hdr(EDITOR)).status_code == 409


def _started_run(c, fake):
    rid = c.post("/backend/runs", json={"name": "r", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()["id"]
    fake.upload_artifact(P1, "questionnaire-1-runs", f"runs/{rid}/input/a.xlsx", b"x")
    assert c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": "a.xlsx"}]}, headers=hdr(EDITOR)).status_code == 201
    with_session(c)
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR)).status_code == 202
    return rid


def test_start_and_resume_stamp_the_moment_the_run_joined_the_line(env):
    c, fake, sf = env
    rid = _started_run(c, fake)
    with sf() as s:
        run = s.get(Run, rid)
        started_at = run.queued_at
        assert started_at is not None
        run.status = lifecycle.PAUSED; run.stage = "answering"; run.queued_at = None; s.commit()
    assert c.post(f"/backend/runs/{rid}/resume", headers=hdr(EDITOR)).status_code == 202
    with sf() as s:
        assert s.get(Run, rid).queued_at is not None


def test_cancel_of_a_queued_run_that_no_worker_holds_is_immediate(env):
    c, fake, sf = env
    rid = _started_run(c, fake)
    body = c.post(f"/backend/runs/{rid}/cancel", headers=hdr(EDITOR)).get_json()
    assert body["status"] == "cancelled" and body["queue_position"] is None
    with sf() as s:
        run = s.get(Run, rid)
        assert run.worker_credential is None and run.finished_at is not None and run.cancel_requested is False


def test_cancel_of_a_queued_run_that_a_worker_holds_is_a_request(env):
    c, fake, sf = env
    rid = _started_run(c, fake)
    with sf() as s:
        run = s.get(Run, rid); run.lease_owner = "w1"; run.lease_until = utcnow() + dt.timedelta(seconds=30); s.commit()
    body = c.post(f"/backend/runs/{rid}/cancel", headers=hdr(EDITOR)).get_json()
    assert body["status"] == "queued"
    with sf() as s:
        assert s.get(Run, rid).cancel_requested is True


def test_run_list_reports_queue_positions(env):
    c, _fake, sf = env
    with sf() as s:
        s.add_all([Run(project_id=P1, name="a", status=lifecycle.QUEUED), Run(project_id=P2, name="other", status=lifecycle.QUEUED),
                   Run(project_id=P1, name="b", status=lifecycle.QUEUED), Run(project_id=P1, name="d", status=lifecycle.DRAFT)])
        s.commit()
    items = {r["name"]: r["queue_position"] for r in c.get("/backend/runs", headers=hdr(VIEWER)).get_json()["items"]}
    assert items == {"a": 1, "b": 3, "d": None}


def test_run_list_asks_the_database_once_for_all_positions(env):
    c, _fake, sf = env
    with sf() as s:
        s.add_all([Run(project_id=P1, name=f"r{i}", status=lifecycle.QUEUED) for i in range(5)]); s.commit()
    statements = []

    def listener(conn, cursor, statement, *rest):
        statements.append(statement)

    engine = sf().get_bind()
    event.listen(engine, "before_cursor_execute", listener)
    try:
        assert c.get("/backend/runs", headers=hdr(VIEWER)).status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    # five waiting runs, one statement for all their positions (the self-join of the run table)
    assert sum("join run as" in s.lower() for s in statements) == 1


def _seed_answers(sf, rid):
    with sf() as s:
        q1 = RunQuestion(project_id=P1, run_id=rid, ordinal=1, client_number="K01", text_original="Is there a handbook?", group="Vendor", location={})
        q2 = RunQuestion(project_id=P1, run_id=rid, ordinal=2, client_number="K02", text_original="How often reviewed?", group="Vendor", location={})
        q3 = RunQuestion(project_id=P1, run_id=rid, ordinal=3, client_number="A01", text_original="Kamera?", group="Site", location={})
        s.add_all([q1, q2, q3]); s.flush()
        from plugins.questionnaire_plugin.core.db.base import utcnow
        s.add(RunAnswer(project_id=P1, run_id=rid, run_question_id=q1.id, attempt=1, status="answered", answer_en="Yes, annually.",
                        references=[{"name": "A.pdf", "page_number": 3}], created_at=utcnow()))
        s.add(RunAnswer(project_id=P1, run_id=rid, run_question_id=q2.id, attempt=1, status="not_found",
                        not_found_reason="no source states it", created_at=utcnow()))
        run = s.get(Run, rid); run.status = lifecycle.ANSWERING; run.progress = {"total": 3, "done": 2}
        s.commit()


def test_viewer_gets_an_excel_built_in_memory_and_nothing_is_stored(env):
    c, fake, sf = env
    rid = c.post("/backend/runs", json={"name": "r", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()["id"]
    assert c.get(f"/backend/runs/{rid}/workbook", headers=hdr(VIEWER)).status_code == 409      # draft
    _seed_answers(sf, rid)
    response = c.get(f"/backend/runs/{rid}/workbook", headers=hdr(VIEWER))
    assert response.status_code == 200, response.data[:200]
    assert response.data[:2] == b"PK" and "attachment" in response.headers["Content-Disposition"]
    assert response.headers["Cache-Control"] == "no-store"
    assert c.get(f"/backend/runs/{rid}/exports", headers=hdr(VIEWER)).get_json()["items"] == []
    assert c.post(f"/backend/runs/{rid}/exports", headers=hdr(VIEWER)).status_code == 403
    # a project member who is not a viewer, a stranger and a foreign project
    assert c.get(f"/backend/runs/{rid}/workbook", headers=hdr(EDITOR)).status_code == 200
    assert c.get(f"/backend/runs/{rid}/workbook", headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.get(f"/backend/runs/{rid}/workbook").status_code == 403
    with sf() as s:
        empty = Run(project_id=P1, name="empty", status=lifecycle.ANSWERING); s.add(empty); s.commit()
        empty_id = empty.id
    assert c.get(f"/backend/runs/{empty_id}/workbook", headers=hdr(VIEWER)).status_code == 409   # nothing to export yet


def test_answers_paging_filters_and_exports(env):
    c, fake, sf = env
    rid = c.post("/backend/runs", json={"name": "Sample", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()["id"]
    assert c.post(f"/backend/runs/{rid}/exports", headers=hdr(EDITOR)).status_code == 409    # draft
    _seed_answers(sf, rid)
    page = c.get(f"/backend/runs/{rid}/answers?limit=2", headers=hdr(VIEWER)).get_json()
    assert page["total"] == 3 and len(page["items"]) == 2 and page["groups"] == ["Site", "Vendor"]
    assert page["counts"] == {"answered": 1, "suggested": 0, "not_found": 1, "error": 0, "pending": 1}
    assert page["items"][0]["answer"]["references"] == [{"name": "A.pdf", "page_number": 3}]
    assert c.get(f"/backend/runs/{rid}/answers?status=pending", headers=hdr(VIEWER)).get_json()["items"][0]["question"]["client_number"] == "A01"
    assert c.get(f"/backend/runs/{rid}/answers?status=not_found", headers=hdr(VIEWER)).get_json()["total"] == 1
    assert c.get(f"/backend/runs/{rid}/answers?group=Site", headers=hdr(VIEWER)).get_json()["total"] == 1
    assert c.get(f"/backend/runs/{rid}/answers?q=annually", headers=hdr(VIEWER)).get_json()["total"] == 1
    assert c.get(f"/backend/runs/{rid}/answers?status=bogus", headers=hdr(VIEWER)).status_code == 400
    recent = c.get(f"/backend/runs/{rid}/answers?order=recent", headers=hdr(VIEWER)).get_json()
    assert recent["total"] == 2 and all(i["answer"] for i in recent["items"])
    assert c.get(f"/backend/runs/{rid}/answers?order=sideways", headers=hdr(VIEWER)).status_code == 400
    # partial export of a running run; a viewer reads and downloads exports but cannot build one
    assert c.post(f"/backend/runs/{rid}/exports", headers=hdr(VIEWER)).status_code == 403
    created = c.post(f"/backend/runs/{rid}/exports", headers=hdr(EDITOR))
    assert created.status_code == 201 and created.get_json()["kind"] == "partial" and created.get_json()["row_count"] == 3
    eid = created.get_json()["id"]
    assert c.get(f"/backend/runs/{rid}/exports", headers=hdr(VIEWER)).get_json()["items"][0]["id"] == eid
    download = c.get(f"/backend/runs/{rid}/exports/{eid}/download", headers=hdr(VIEWER))
    assert download.status_code == 200 and download.data[:2] == b"PK" and "attachment" in download.headers["Content-Disposition"]
    assert c.get(f"/backend/runs/{rid}/exports/{eid}/download", headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()["exports"][0]["id"] == eid


def test_resume_honours_a_pending_cancel(env):
    c, _fake, sf = env
    rid = c.post("/backend/runs", json={"name": "r", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()["id"]
    with sf() as s:
        run = s.get(Run, rid); run.status = lifecycle.PAUSED; run.stage = "answering"; run.cancel_requested = True
        s.commit()
    with_session(c)
    refused = c.post(f"/backend/runs/{rid}/resume", headers=hdr(EDITOR))
    assert refused.status_code == 409 and "cancel" in refused.get_json()["error"]
    with sf() as s:
        run = s.get(Run, rid)
        assert run.status == lifecycle.CANCELLED and run.cancel_requested is True and run.worker_credential is None


# What a user receives for a Word questionnaire: the run goes through sync and extraction on the fake platform and the
# scripted model, then every check reads the routes of the app, never the database rows.
APPROVED_WORD_QUESTIONS = [
    ("1.", "Is there an information security policy?"),
    ("2.", "Who approves the policy?"),
    ("2.1.", "Is the approval recorded?"),
    ("A-04", "Is access reviewed every quarter?"),
    ("Q12)", "Are leavers removed within a day?"),
    ("1.2", "Is multi-factor authentication used?"),
    ("T-1", "Is data encrypted at rest?"),
    ("T-2", "Is data encrypted in transit?"),
]


@pytest.fixture
def word_run(env):
    from plugins.questionnaire_plugin.core.pipeline.stages import LeaseHandle, RunContext, StageRunner, stage_set_by_name
    from plugins.questionnaire_plugin.core.runs.leasing import claim_run
    from plugins.questionnaire_plugin.tests.fakes import sample_questionnaire_document, services

    c, _fake, sf = env
    document = sample_questionnaire_document()
    srv = services(docx=document)
    srv.platform.upload_artifact(P1, "questionnaire-1-src-1", "Handbook.pdf", b"%PDF")      # the source needs one file to sync
    with sf() as s:
        run = Run(project_id=P1, name="Word", status=lifecycle.QUEUED, source_ids=[1], worker_credential=b"fake",
                  files=[{"name": "questionnaire.docx", "size": len(document), "key": "runs/1/input/questionnaire.docx"}])
        s.add(run); s.commit()
        rid = run.id
    with sf() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    ctx = RunContext(run_id=rid, project_id=P1, session_factory=sf, lease=LeaseHandle("w1"), services=srv)
    assert StageRunner(stage_set_by_name("m1")[:2], sf).run(ctx) == lifecycle.FINISHED
    return c, rid


def _listed_questions(c, rid):
    page = c.get(f"/backend/runs/{rid}/answers?limit=100", headers=hdr(VIEWER))
    assert page.status_code == 200, page.get_data(as_text=True)
    return [(i["question"]["client_number"], i["question"]["text_original"]) for i in page.get_json()["items"]]


def test_word_questionnaire_lists_the_approved_numbers_and_texts_in_order(word_run):
    c, rid = word_run
    assert _listed_questions(c, rid) == APPROVED_WORD_QUESTIONS
    assert c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()["progress"]["total"] == len(APPROVED_WORD_QUESTIONS)


def test_word_questionnaire_skipped_report_lists_header_and_instruction_rows_not_the_questions(word_run):
    c, rid = word_run
    extraction = c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()["progress"]["extraction"]
    skipped = {e["text"]: e["reason"] for e in extraction["skipped"]}
    assert skipped["Instructions"] == "heading"
    assert skipped["Answer every question and name the evidence you used."] == "not_a_question"
    assert skipped["No. | Question"] == "not_a_question"
    assert extraction["skipped_total"] == len(extraction["skipped"]) == 7
    counted = {text for _number, text in _listed_questions(c, rid)}
    assert counted.isdisjoint(skipped), counted & set(skipped)
    assert len(counted) == len(APPROVED_WORD_QUESTIONS)


def test_word_questionnaire_shows_the_detected_language_and_an_editor_changes_it_without_new_extraction(word_run):
    c, rid = word_run
    detail = c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()
    assert detail["language"] == "en"
    before = (_listed_questions(c, rid), detail["progress"]["extraction"])
    changed = c.post(f"/backend/runs/{rid}/language", json={"language": "de"}, headers=hdr(EDITOR))
    assert changed.status_code == 200, changed.get_data(as_text=True)
    after_detail = c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()
    assert after_detail["language"] == "de"
    assert (_listed_questions(c, rid), after_detail["progress"]["extraction"]) == before


def test_word_questionnaire_language_change_is_refused_for_a_viewer_and_keeps_the_detected_language(word_run):
    c, rid = word_run
    refused = c.post(f"/backend/runs/{rid}/language", json={"language": "de"}, headers=hdr(VIEWER))
    assert refused.status_code == 403, refused.get_data(as_text=True)
    assert c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()["language"] == "en"
