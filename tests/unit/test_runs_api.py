"""Run lifecycle routes (M1): files, start (credential capture), resume, pause, cancel,
answers paging, exports; authorization for owner/editor, viewer, foreign project, no session."""

import datetime as dt
import io
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import event, text
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import Insert

from plugins.questionnaire_plugin.core.crypto import CredentialBox
from plugins.questionnaire_plugin.core.db.base import utcnow
from plugins.questionnaire_plugin.core.db.models import (
    Config, ConfigVersion, Run, RunAnswer, RunEvent, RunQuestion, Source, SourceSync, SourceSyncItem,
)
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


@pytest.mark.parametrize("extra", [{}, {"review_questions": False}, {"review_questions": True}],
                         ids=["no_key", "false", "true"])
def test_run_create_always_holds_the_run_for_review(env, extra):
    c, _fake, sf = env
    held = c.post("/backend/runs", json={"name": "r", "source_ids": [1], **extra}, headers=hdr(EDITOR))
    assert held.status_code == 201, held.get_json()
    assert held.get_json()["progress"]["review_questions"] is True
    with sf() as s:
        assert s.get(Run, held.get_json()["id"]).progress == {"review_questions": True}


@pytest.mark.parametrize("bad", ["yes", 1, None, ["true"]], ids=["string", "number", "null", "list"])
def test_run_create_refuses_a_review_flag_that_is_not_a_boolean(env, bad):
    c, _fake, sf = env
    refused = c.post("/backend/runs", json={"name": "r", "source_ids": [1], "review_questions": bad}, headers=hdr(EDITOR))
    assert refused.status_code == 400 and "review_questions" in refused.get_json()["error"], refused.get_json()
    with sf() as s:
        assert s.query(Run).count() == 0


def _review_pending_run(c, fake, sf, *, excluded=(False,), **fields):
    """A started run that the worker parked in review, with one question row per entry of ``excluded``."""
    rid = _started_run(c, fake)
    with sf() as s:
        run = s.get(Run, rid)
        run.status, run.stage, run.worker_credential = lifecycle.REVIEW_PENDING, None, None
        for key, value in fields.items():
            setattr(run, key, value)
        s.add_all([RunQuestion(project_id=P1, run_id=rid, ordinal=i, text_original=f"Q{i}?", location={},
                               excluded_by_user=flag) for i, flag in enumerate(excluded, start=1)])
        s.commit()
    return rid


def _lock(user, seconds, name="Holder"):
    return {"review_editor_id": user, "review_editor_name": name,
            "review_lock_until": utcnow() + dt.timedelta(seconds=seconds)}


def test_confirm_is_refused_while_another_editor_holds_the_review(env):
    c, fake, sf = env
    rid = _review_pending_run(c, fake, sf, **_lock(ADMIN, 60, "Ada"))
    refused = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR))
    assert refused.status_code == 409, refused.get_json()
    assert refused.get_json()["editor"] == {"id": ADMIN, "name": "Ada"}
    with sf() as s:
        run = s.get(Run, rid)
        assert (run.status, run.review_editor_id, run.worker_credential) == (lifecycle.REVIEW_PENDING, ADMIN, None)


@pytest.mark.parametrize("holder", [None, (EDITOR, 60), (ADMIN, -60), (ADMIN, 0)],
                         ids=["free", "own_live", "other_expired", "other_ends_now"])
def test_confirm_starts_answering_and_clears_the_review_lock(env, holder):
    c, fake, sf = env
    rid = _review_pending_run(c, fake, sf, excluded=(True, False), review_revision=4, **(_lock(*holder) if holder else {}))
    started = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR), query_string={"revision": 4})
    assert started.status_code == 202, started.get_json()
    with sf() as s:
        run = s.get(Run, rid)
        assert run.status == lifecycle.CHECKING_CONFIG
        assert (run.review_editor_id, run.review_editor_name, run.review_lock_until) == (None, None, None)
        assert run.review_revision == 4     # Confirm adds nothing: the run leaves review


@pytest.mark.parametrize("seen, status, error", [
    (None, 400, "revision is required: reload the page"), ("²", 400, "revision is required: reload the page"),
    (3, 409, None), (5, 409, None)], ids=["missing", "malformed", "older", "newer"])
def test_confirm_with_a_missing_or_stale_revision_is_refused_and_changes_nothing(env, seen, status, error):
    c, fake, sf = env
    rid = _review_pending_run(c, fake, sf, review_revision=4, **_lock(EDITOR, 60))
    refused = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR), query_string={} if seen is None else {"revision": seen})
    assert refused.status_code == status, refused.get_json()
    if error:
        assert refused.get_json()["error"] == error
    else:
        assert refused.get_json()["revision"] == 4
    with sf() as s:
        run = s.get(Run, rid)
        assert (run.status, run.review_editor_id, run.review_revision) == (lifecycle.REVIEW_PENDING, EDITOR, 4)
        assert run.worker_credential is None


def test_confirm_of_a_run_that_never_changed_accepts_revision_zero_and_refuses_one(env):
    c, fake, sf = env
    rid = _review_pending_run(c, fake, sf)
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR), query_string={"revision": 1}).status_code == 409
    refused = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR), query_string={"revision": 1})
    assert refused.get_json()["revision"] == 0
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR), query_string={"revision": 0}).status_code == 202


def test_a_draft_start_needs_no_revision(env):
    c, fake, sf = env
    rid = _started_run(c, fake)
    with sf() as s:
        assert s.get(Run, rid).status == lifecycle.QUEUED


@pytest.mark.parametrize("excluded", [(), (True,), (True, True)], ids=["no_rows", "one_excluded", "all_excluded"])
def test_confirm_is_refused_when_no_question_is_left_to_answer(env, excluded):
    c, fake, sf = env
    rid = _review_pending_run(c, fake, sf, excluded=excluded, **_lock(EDITOR, 60))
    refused = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR), query_string={"revision": 0})
    assert refused.status_code == 409 and refused.get_json()["error"] == "no question left to answer", refused.get_json()
    with sf() as s:
        run = s.get(Run, rid)
        assert (run.status, run.review_editor_id) == (lifecycle.REVIEW_PENDING, EDITOR)


def test_start_from_review_pending_sets_status_and_stage_and_a_new_credential(env):
    c, fake, sf = env
    rid = _review_pending_run(c, fake, sf)
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(VIEWER)).status_code == 403
    without_session(c)
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR), query_string={"revision": 0}).status_code == 401
    with_session(c)
    started = c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR), query_string={"revision": 0})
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
    for name in ("q.doc", "q.docx.exe", "q.gif", "q.pdf.txt", "q.PDFX"):
        refused = c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": name}]}, headers=hdr(EDITOR))
        assert refused.status_code == 400, refused.get_data(as_text=True)
    fake.upload_artifact(P1, "questionnaire-1-runs", f"runs/{rid}/input/q.docx", b"PK")
    ok = c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": "q.docx"}]}, headers=hdr(EDITOR))
    assert ok.status_code == 201, ok.get_data(as_text=True)
    assert ok.get_json()["files"] == [{"name": "q.docx", "size": 2}]


@pytest.mark.parametrize("name", ["q.pdf", "scan.PDF", "shot.png", "shot.jpg", "Shot.JPEG"])
def test_pdf_and_screenshot_files_are_registered(env, name):
    c, fake, _sf = env
    rid = c.post("/backend/runs", json={"name": "r", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()["id"]
    fake.upload_artifact(P1, "questionnaire-1-runs", f"runs/{rid}/input/{name}", b"data")
    ok = c.post(f"/backend/runs/{rid}/files", json={"files": [{"name": name}]}, headers=hdr(EDITOR))
    assert ok.status_code == 201, ok.get_data(as_text=True)
    assert ok.get_json()["files"] == [{"name": name, "size": 4}]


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
    rid = _extracted_run(sf, status=lifecycle.ANSWERING)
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
    rid = _extracted_run(sf, status=lifecycle.ANSWERING)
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
    rid = _extracted_run(sf, status=lifecycle.ANSWERING, language="de")
    same = c.post(f"/backend/runs/{rid}/language", json={"language": "de"}, headers=hdr(EDITOR))
    assert same.status_code == 200 and same.get_json()["language"] == "de"
    assert "language_changed_at" not in same.get_json()
    assert _language_events(sf, rid) == []


@pytest.mark.parametrize("status", [lifecycle.ANSWERING, lifecycle.PAUSED, lifecycle.FAILED,
                                    lifecycle.WAITING_USER, lifecycle.FINISHED, lifecycle.CANCELLED])
def test_language_can_change_after_extraction_in_every_later_status(env, status):
    c, _fake, sf = env
    rid = _extracted_run(sf, status=status)
    changed = c.post(f"/backend/runs/{rid}/language", json={"language": "nl"}, headers=hdr(EDITOR))
    assert changed.status_code == 200, changed.get_data(as_text=True)
    assert changed.get_json()["language"] == "nl" and changed.get_json()["review_language"] is None


def _post_review_language(c, rid, code, user=EDITOR):
    """The language write of a run in review, with the revision of a read that the page makes just before."""
    revision = c.get(f"/backend/runs/{rid}/review", headers=hdr(user)).get_json()["revision"]
    return c.post(f"/backend/runs/{rid}/language?revision={revision}", json={"language": code}, headers=hdr(user))


def test_language_in_review_changes_only_the_label_of_the_review(env):
    c, _fake, sf = env
    rid = _extracted_run(sf, language="de")
    changed = _post_review_language(c, rid, " FR ")
    assert changed.status_code == 200, changed.get_data(as_text=True)
    body = changed.get_json()
    assert body["language"] == "de" and body["review_language"] == "fr"
    assert "language_changed_at" not in body
    with sf() as s:
        run = s.get(Run, rid)
        assert (run.language, run.review_language) == ("de", "fr")
        events = s.query(RunEvent).filter_by(run_id=rid, stage="review_language").all()
        assert len(events) == 1 and events[0].data["old"] == "de" and events[0].data["new"] == "fr"
    assert _language_events(sf, rid) == []
    summary = c.get(f"/backend/runs/{rid}/review", headers=hdr(VIEWER)).get_json()
    assert summary["summary"]["language"] == "fr"
    same = _post_review_language(c, rid, "fr")
    assert same.status_code == 200
    with sf() as s:
        assert s.query(RunEvent).filter_by(run_id=rid, stage="review_language").count() == 1


def test_a_language_chosen_in_review_leaves_the_excel_header_and_the_answering_language_alone(env):
    import openpyxl
    from plugins.questionnaire_plugin.core.export.service import build_workbook
    c, _fake, sf = env
    rid = _extracted_run(sf, language="de")
    assert _post_review_language(c, rid, "fr").status_code == 200
    with sf() as s:
        run = s.get(Run, rid)
        # The answering reads `run.language` as it is, and the Excel names its language from the same field.
        assert (run.language or "en") == "de"
        sheet = openpyxl.load_workbook(io.BytesIO(build_workbook(s, P1, run).data))["Answers"]
        assert [cell.value for cell in sheet[1]][4:6] == ["Answer (English)", "Answer (German)"]
    assert c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()["language"] == "de"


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


def test_runs_list_leaves_out_the_sheet_names_and_the_detail_has_them(env):
    c, _fake, sf = env
    rid = _extracted_run(sf)
    limits = [{"target": "exclusion", "position": 0, "sheet": "Legacy"}]
    stored = {"version": 2, "sheets": ["Access Control", "Policies"], "limits": limits}
    with sf() as s:
        run = s.get(Run, rid)
        run.progress = {**run.progress, "sheet_check": stored}
        s.commit()
    listed = c.get("/backend/runs", headers=hdr(VIEWER)).get_json()["items"]
    assert next(r for r in listed if r["id"] == rid)["progress"]["sheet_check"] == {"version": 2, "limits": limits}
    assert c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()["progress"]["sheet_check"] == stored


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
    assert page["counts"] == {"answered": 1, "suggested": 0, "not_found": 1, "error": 0, "pending": 1, "excluded": 0}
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


def test_answers_count_excluded_rows_apart_from_pending(env):
    c, _fake, sf = env
    rid = c.post("/backend/runs", json={"name": "r", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()["id"]
    _seed_answers(sf, rid)
    with sf() as s:
        s.add(RunQuestion(project_id=P1, run_id=rid, ordinal=4, client_number="X01", text_original="Skip me?",
                          location={}, excluded_by_user=True, note="Not for us"))
        s.commit()
    page = c.get(f"/backend/runs/{rid}/answers", headers=hdr(VIEWER)).get_json()
    assert page["counts"] == {"answered": 1, "suggested": 0, "not_found": 1, "error": 0, "pending": 1, "excluded": 1}
    assert page["total"] == 4
    row = next(i["question"] for i in page["items"] if i["question"]["client_number"] == "X01")
    assert (row["excluded_by_user"], row["note"], row["review_state"]) == (True, "Not for us", "extracted")
    pending = c.get(f"/backend/runs/{rid}/answers?status=pending", headers=hdr(VIEWER)).get_json()
    assert [i["question"]["client_number"] for i in pending["items"]] == ["A01"]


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


def _waiting_run(c, sf, **entries):
    """A run that the sync stage handed to the user: one snapshot entry per keyword, ``decision`` and fields as given."""
    rid = c.post("/backend/runs", json={"name": "r", "source_ids": [1]}, headers=hdr(EDITOR)).get_json()["id"]
    snapshot = {key: {"name": f"S{key}", "index_name": "idx", "error_code": "sync_failed",
                      "error": "The sync of this source failed. The Sources page shows the details.", **fields}
                for key, fields in entries.items()}
    with sf() as s:
        run = s.get(Run, rid)
        run.status = lifecycle.WAITING_USER; run.stage = "syncing"; run.sources_snapshot = snapshot
        s.commit()
    return rid


def test_continue_keeps_the_last_index_of_a_failed_source_and_leaves_out_one_with_none(env):
    c, _fake, sf = env
    rid = _waiting_run(c, sf, **{"1": {"decision": "sync_failed", "reusable": True},
                                 "2": {"decision": "sync_failed", "reusable": False, "index_name": "stale"},
                                 "3": {"decision": "clean_reindex"}})
    with_session(c)
    body = c.post(f"/backend/runs/{rid}/continue", headers=hdr(EDITOR))
    assert body.status_code == 202 and body.get_json()["status"] == "extracting"
    with sf() as s:
        run = s.get(Run, rid)
        snapshot = run.sources_snapshot
        assert (snapshot["1"]["decision"], snapshot["1"]["index_name"]) == ("last_index", "idx")
        assert (snapshot["2"]["decision"], snapshot["2"]["index_name"]) == ("left_out", None)
        assert snapshot["3"]["decision"] == "clean_reindex"
        assert run.stale_sources is True and run.stage == "extracting" and run.queued_at is not None
        assert run.worker_credential is not None
    warnings = body.get_json()["sources_summary"]["warnings"]
    assert warnings == ["S1: sync failed, last index used", "S2: sync failed, left out"]


@pytest.mark.parametrize("status", [lifecycle.DRAFT, lifecycle.PAUSED, lifecycle.ANSWERING, lifecycle.CANCELLED])
def test_continue_refuses_a_run_that_does_not_wait_for_the_user(env, status):
    c, _fake, sf = env
    rid = _waiting_run(c, sf, **{"1": {"decision": "sync_failed", "reusable": True}})
    with sf() as s:
        s.get(Run, rid).status = status
        s.commit()
    with_session(c)
    assert c.post(f"/backend/runs/{rid}/continue", headers=hdr(EDITOR)).status_code == 409
    with sf() as s:
        assert s.get(Run, rid).status == status


def test_continue_refuses_when_no_source_has_an_index_and_changes_nothing(env):
    c, _fake, sf = env
    rid = _waiting_run(c, sf, **{"1": {"decision": "sync_failed", "reusable": False}})
    with_session(c)
    refused = c.post(f"/backend/runs/{rid}/continue", headers=hdr(EDITOR))
    assert refused.status_code == 409 and "index" in refused.get_json()["error"]
    with sf() as s:
        run = s.get(Run, rid)
        assert run.status == lifecycle.WAITING_USER and run.sources_snapshot["1"]["decision"] == "sync_failed"
        assert run.stale_sources is False


def test_continue_refuses_after_a_cancel_was_requested(env):
    c, _fake, sf = env
    rid = _waiting_run(c, sf, **{"1": {"decision": "clean_reindex"}})
    with sf() as s:
        s.get(Run, rid).cancel_requested = True
        s.commit()
    with_session(c)
    refused = c.post(f"/backend/runs/{rid}/continue", headers=hdr(EDITOR))
    assert refused.status_code == 409 and "cancel" in refused.get_json()["error"]
    with sf() as s:
        assert s.get(Run, rid).status == lifecycle.WAITING_USER


def test_continue_needs_a_platform_session_and_the_run_stays_waiting(env):
    c, _fake, sf = env
    rid = _waiting_run(c, sf, **{"1": {"decision": "clean_reindex"}})
    without_session(c)
    assert c.post(f"/backend/runs/{rid}/continue", headers=hdr(EDITOR)).status_code == 401
    with sf() as s:
        assert s.get(Run, rid).status == lifecycle.WAITING_USER


def test_a_second_continue_is_refused(env):
    c, _fake, sf = env
    rid = _waiting_run(c, sf, **{"1": {"decision": "clean_reindex"}})
    with_session(c)
    assert c.post(f"/backend/runs/{rid}/continue", headers=hdr(EDITOR)).status_code == 202
    assert c.post(f"/backend/runs/{rid}/continue", headers=hdr(EDITOR)).status_code == 409


def test_a_waiting_run_is_cancelled_at_once(env):
    c, _fake, sf = env
    rid = _waiting_run(c, sf, **{"1": {"decision": "sync_failed", "reusable": False}})
    with sf() as s:
        s.get(Run, rid).worker_credential = b"credential"
        s.commit()
    assert c.post(f"/backend/runs/{rid}/cancel", headers=hdr(EDITOR)).get_json()["status"] == "cancelled"
    with sf() as s:
        run = s.get(Run, rid)
        assert run.worker_credential is None and run.finished_at is not None
        assert run.sources_snapshot["1"]["decision"] == "sync_failed"


def _clarification_run(c, fake, sf, *, version_sources=(1,), answer_settings=None):
    """A run that the config check parked: its config has version 1 (pinned) and the latest version 2 holds the answers."""
    rid = _started_run(c, fake)
    with sf() as s:
        config = Config(project_id=P1, name="Standard", current_version=2)
        s.add(config)
        s.flush()
        old = ConfigVersion(project_id=P1, config_id=config.id, version=1, created_at=utcnow(), sources=[1],
                            exclusions=[{"kind": "text", "text": "Statement of Applicability"}])
        s.add(old)
        s.add(ConfigVersion(project_id=P1, config_id=config.id, version=2, created_at=utcnow(),
                            sources=list(version_sources), exclusions=[], answer_settings=answer_settings or {}))
        s.flush()
        run = s.get(Run, rid)
        run.config_id, run.config_version_id = config.id, old.id
        run.status, run.stage, run.worker_credential = lifecycle.WAITING_CLARIFICATION, lifecycle.CHECKING_CONFIG, None
        run.error = "1 exclusions of the config need an answer."
        s.commit()
        return rid, config.id


def test_continue_after_clarifications_pins_the_latest_version_and_returns_to_the_check(env):
    c, _fake, sf = env
    rid, _ = _clarification_run(c, _fake, sf, answer_settings={"max_references": 3, "show_suggestions": False})
    with_session(c)
    body = c.post(f"/backend/runs/{rid}/continue", headers=hdr(EDITOR))
    assert body.status_code == 202 and body.get_json()["status"] == "checking_config"
    with sf() as s:
        run = s.get(Run, rid)
        version = s.get(ConfigVersion, run.config_version_id)
        assert version.version == 2 and (run.status, run.stage) == (lifecycle.CHECKING_CONFIG, lifecycle.CHECKING_CONFIG)
        assert run.worker_credential and b"sess-abc-123" not in run.worker_credential
        assert run.queued_at is not None and run.error is None and run.cancel_requested is False
        assert (run.settings_snapshot["run.max_references"], run.settings_snapshot["run.show_suggestions"]) == (3, False)
        event = s.query(RunEvent).filter_by(run_id=rid).order_by(RunEvent.id.desc()).first()
    assert event.message == "run continued after clarifications" and event.data["config_version"] == 2


def test_continue_after_clarifications_is_refused_twice_and_after_a_cancel_request(env):
    c, _fake, sf = env
    rid, _ = _clarification_run(c, _fake, sf)
    with_session(c)
    assert c.post(f"/backend/runs/{rid}/continue", headers=hdr(EDITOR)).status_code == 202
    assert c.post(f"/backend/runs/{rid}/continue", headers=hdr(EDITOR)).status_code == 409
    other, _ = _clarification_run(c, _fake, sf)
    with sf() as s:
        s.get(Run, other).cancel_requested = True
        s.commit()
    refused = c.post(f"/backend/runs/{other}/continue", headers=hdr(EDITOR))
    assert refused.status_code == 409 and "cancel" in refused.get_json()["error"]
    with sf() as s:
        assert s.get(Run, other).status == lifecycle.WAITING_CLARIFICATION


def test_continue_after_clarifications_needs_an_editor_and_a_session(env):
    c, _fake, sf = env
    rid, _ = _clarification_run(c, _fake, sf)
    with_session(c)
    assert c.post(f"/backend/runs/{rid}/continue", headers=hdr(VIEWER)).status_code == 403
    without_session(c)
    assert c.post(f"/backend/runs/{rid}/continue", headers=hdr(EDITOR)).status_code == 401
    with sf() as s:
        assert s.get(Run, rid).status == lifecycle.WAITING_CLARIFICATION


def test_a_waiting_run_is_cancelled_at_once_and_cannot_continue_after(env):
    c, _fake, sf = env
    rid, _ = _clarification_run(c, _fake, sf)
    assert c.post(f"/backend/runs/{rid}/cancel", headers=hdr(EDITOR)).get_json()["status"] == "cancelled"
    with_session(c)
    assert c.post(f"/backend/runs/{rid}/continue", headers=hdr(EDITOR)).status_code == 409


@pytest.mark.parametrize("change, fragment", [("deleted", "deleted"), ("sources", "sources"), ("no_config", "deleted")])
def test_continue_after_clarifications_is_refused_when_the_config_or_the_sources_changed(env, change, fragment):
    c, _fake, sf = env
    rid, config_id = _clarification_run(c, _fake, sf, version_sources=(1, 2) if change == "sources" else (1,))
    with sf() as s:
        if change == "deleted":
            s.get(Config, config_id).is_deleted = True
        if change == "no_config":
            s.get(Run, rid).config_id = None
        s.commit()
    with_session(c)
    refused = c.post(f"/backend/runs/{rid}/continue", headers=hdr(EDITOR))
    assert refused.status_code == 409 and fragment in refused.get_json()["error"]
    with sf() as s:
        run = s.get(Run, rid)
        assert run.status == lifecycle.WAITING_CLARIFICATION and run.worker_credential is None


def test_confirm_writes_the_hold_marker_and_keeps_the_other_progress_keys(env):
    c, fake, sf = env
    rid = _review_pending_run(c, fake, sf, progress={"review_questions": True, "total": 1})
    assert c.post(f"/backend/runs/{rid}/start", headers=hdr(EDITOR), query_string={"revision": 0}).status_code == 202
    with sf() as s:
        assert s.get(Run, rid).progress == {"review_questions": True, "total": 1, "review_held": True}


def test_a_draft_start_writes_no_hold_marker(env):
    c, fake, sf = env
    rid = _started_run(c, fake)
    with sf() as s:
        assert "review_held" not in (s.get(Run, rid).progress or {})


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


def _settled_run(c, fake, sf, status=lifecycle.FINISHED, **fields):
    """A run that went through its start and now sits in ``status`` without a stored credential."""
    rid = _started_run(c, fake)
    with sf() as s:
        run = s.get(Run, rid)
        run.status, run.worker_credential = status, None
        for key, value in fields.items():
            setattr(run, key, value)
        s.commit()
    return rid


def _config(sf, version=1):
    with sf() as s:
        config = Config(project_id=P1, name="Standard", current_version=version)
        s.add(config)
        s.flush()
        pinned = None
        if version:
            pinned = ConfigVersion(project_id=P1, config_id=config.id, version=version, created_at=utcnow())
            s.add(pinned)
            s.flush()
        ids = (config.id, pinned.id if pinned else None)
        s.commit()
    return ids


MODEL_SETTINGS = {"model.answering": "model-a", "search.results_per_query": 5, "search.cut_off": 0.3,
                  "search.rephrase_retries": 2, "run.questions_per_call": 2, "run.parallel_calls": 3}


def test_clone_copies_files_config_context_and_model_settings_into_a_new_draft(env):
    c, fake, sf = env
    config_id, version_id = _config(sf)
    rid = _settled_run(c, fake, sf, extra_context="ACME is the name of the company.", config_id=config_id,
                       config_version_id=version_id, language="de", error="old failure", stale_sources=True,
                       settings_snapshot={**MODEL_SETTINGS, "prompt.answering_version": 4, "retrieval": "R0 dense top-k"},
                       context_snapshot={"limit": 30000}, sources_snapshot={"1": {"name": "Lib"}},
                       cost={"amount": 1.5, "currency": "USD"}, progress={"total": 3, "review_questions": True})
    with sf() as s:
        s.add(RunQuestion(project_id=P1, run_id=rid, ordinal=1, text_original="Q?", group="G", location={}))
        s.commit()
    before = c.get(f"/backend/runs/{rid}", headers=hdr(EDITOR)).get_json()
    created = c.post(f"/backend/runs/{rid}/clone", headers=hdr(EDITOR))
    assert created.status_code == 201, created.get_json()
    body = created.get_json()
    assert (body["status"], body["name"], body["parent_run_id"], body["relation"]) == ("draft", "Copy of r", rid, "clone")
    assert body["extra_context"] == "ACME is the name of the company." and body["source_ids"] == [1]
    assert (body["config_id"], body["config_version_id"]) == (config_id, version_id)
    assert body["files"] == before["files"] and body["language"] is None and body["cost"]["amount"] == 0.0
    assert body["progress"].get("review_questions") is None and body["queue_position"] is None
    with sf() as s:
        clone, original = s.get(Run, body["id"]), s.get(Run, rid)
        assert clone.files == original.files and clone.files[0]["key"] == f"runs/{rid}/input/a.xlsx"
        assert clone.settings_snapshot == MODEL_SETTINGS
        assert clone.context_snapshot == {} and clone.sources_snapshot == {} and clone.cost == {} and clone.error is None
        assert clone.worker_credential is None and clone.queued_at is None and clone.stale_sources is False
        assert clone.started_by == EDITOR and clone.lease_owner is None
        assert s.query(RunQuestion).filter_by(run_id=clone.id).count() == 0
        assert [e.message for e in s.query(RunEvent).filter_by(run_id=clone.id)] == [f"run created as a clone of #{rid}"]
    assert c.get(f"/backend/runs/{rid}", headers=hdr(EDITOR)).get_json() == before


@pytest.mark.parametrize("status,never_started,source_deleted,expected,fragment", [
    (lifecycle.FINISHED, False, False, 201, None),
    (lifecycle.FAILED, False, False, 201, None),
    (lifecycle.CANCELLED, False, False, 201, None),
    (lifecycle.REVIEW_PENDING, False, False, 201, None),
    (lifecycle.DRAFT, False, False, 409, "finished, failed, cancelled or waiting for review"),
    (lifecycle.QUEUED, False, False, 409, "finished, failed, cancelled or waiting for review"),
    (lifecycle.ANSWERING, False, False, 409, "finished, failed, cancelled or waiting for review"),
    (lifecycle.PAUSED, False, False, 409, "finished, failed, cancelled or waiting for review"),
    (lifecycle.CANCELLED, True, False, 409, "never started"),
    (lifecycle.FINISHED, False, True, 409, "source of this run was deleted"),
], ids=["finished", "failed", "cancelled", "review_pending", "draft", "queued", "answering", "paused",
        "never_started", "deleted_source"])
def test_clone_is_allowed_only_from_settled_states(env, status, never_started, source_deleted, expected, fragment):
    c, fake, sf = env
    rid = _settled_run(c, fake, sf, status=status)
    with sf() as s:
        if never_started:
            s.get(Run, rid).queued_at = None
        if source_deleted:
            s.get(Source, 1).is_deleted = True
        s.commit()
    response = c.post(f"/backend/runs/{rid}/clone", headers=hdr(EDITOR))
    assert response.status_code == expected, response.get_json()
    if fragment:
        assert fragment in response.get_json()["error"]
    with sf() as s:
        assert s.query(Run).count() == (2 if expected == 201 else 1)


@pytest.mark.parametrize("body,expected,review", [
    (None, 201, False),
    ({}, 201, False),
    ({"review_questions": False}, 201, False),
    ({"review_questions": True}, 201, True),
    ({"review_questions": "yes"}, 400, None),
    ({"review_questions": 1}, 400, None),
    ({"name": "other"}, 400, None),
    ([True], 400, None),
], ids=["no_body", "empty", "review_off", "review_on", "string", "number", "unknown_key", "list"])
def test_clone_validates_the_body(env, body, expected, review):
    c, fake, sf = env
    rid = _settled_run(c, fake, sf)
    response = c.post(f"/backend/runs/{rid}/clone", json=body, headers=hdr(EDITOR))
    assert response.status_code == expected, response.get_json()
    if expected == 201:
        assert ("review_questions" in response.get_json()["progress"]) is review
    else:
        assert "review_questions" in response.get_json()["error"] or "body" in response.get_json()["error"]


# The list of a reviewed run: an edit, a merge, an exclusion and a duplicate mark of row 1 (the last entry), with a note, an
# attached context version and non-ASCII text. The last field is the index of the row that a row repeats.
REVIEWED_ROWS = [
    {"client_number": "K1", "text_original": "Is the edited policy signed?", "group": "Vendor", "review_state": "edited",
     "context_version_ids": [11], "note": "kept note", "file_context": "Vendor sheet",
     "location": {"file": "a.xlsx", "sheet": "Vendor", "row": 2}},
    {"client_number": "K2", "text_original": "Merged one?\n\nMerged two?", "group": "Vendor", "review_state": "merged",
     "text_english": "Merged in English", "location": {"file": "a.xlsx", "sheet": "Vendor", "row": 3}},
    {"client_number": "K3", "text_original": "Ist die Frage 数据 beantwortet?", "group": "Site", "excluded_by_user": True,
     "location": {"file": "a.xlsx", "sheet": "Site", "row": 2}},
    {"client_number": "gen-1", "number_generated": True, "text_original": "Is the edited policy signed?", "group": "Site",
     "review_state": "added", "location": {"file": "a.xlsx", "sheet": "Site", "row": None}, "repeats": 0},
]
REVIEWED_PROGRESS = {"review_questions": True, "total": 4, "model_calls": 9, "tokens_in": 100, "answered": 3,
                     "extraction": {"files_done": ["a.xlsx"], "skipped": [{"reason": "heading"}], "skipped_total": 3,
                                    "questions": 4, "model_calls": 9, "tokens_in": 100}}
ROW_FIELDS = ("client_number", "number_generated", "text_original", "text_english", "group", "file_context", "location",
              "excluded_by_user", "context_version_ids", "review_state", "note")


def _reviewed_run(c, fake, sf, *, status=lifecycle.FINISHED, rows=REVIEWED_ROWS, **fields):
    """A settled run whose question list went through the review, with the rows of ``rows``."""
    defaults = {"language": "de", "review_language": "fr", "review_group_contexts": {"Vendor": [11]},
                "progress": REVIEWED_PROGRESS}
    rid = _settled_run(c, fake, sf, status=status, **{**defaults, **fields})
    with sf() as s:
        made = [RunQuestion(project_id=P1, run_id=rid, ordinal=i, **{k: v for k, v in row.items() if k != "repeats"})
                for i, row in enumerate(rows, start=1)]
        s.add_all(made)
        s.flush()
        for row, entry in zip(made, rows):
            if "repeats" in entry:
                row.duplicate_of_id = made[entry["repeats"]].id
        s.commit()
    return rid


def _rows_of(sf, rid):
    """Every copied column of the rows of a run in ordinal order, and each duplicate mark as the ordinal of its target;
    a mark that points into another run shows as ``("foreign", id)``."""
    with sf() as s:
        rows = s.query(RunQuestion).filter_by(run_id=rid).order_by(RunQuestion.ordinal).all()
        ordinal_of = {r.id: r.ordinal for r in rows}
        return [(r.ordinal, *(getattr(r, name) for name in ROW_FIELDS),
                 None if r.duplicate_of_id is None else ordinal_of.get(r.duplicate_of_id, ("foreign", r.duplicate_of_id)))
                for r in rows]


def _run_state(sf, rid):
    with sf() as s:
        run = s.get(Run, rid)
        return (run.status, run.progress, run.language, run.review_language, run.review_group_contexts,
                run.review_editor_id, run.review_editor_name, run.review_lock_until, run.review_revision, run.files)


def _clone(c, rid, body=None):
    created = c.post(f"/backend/runs/{rid}/clone", json=body, headers=hdr(EDITOR))
    assert created.status_code == 201, created.get_json()
    return created.get_json()


def test_clone_of_a_reviewed_run_copies_the_question_list(env):
    c, fake, sf = env
    rid = _reviewed_run(c, fake, sf)
    body = _clone(c, rid)
    assert body["progress"].get("review_questions") is None
    assert body["progress"].get("total", 0) == 0 and body["progress"]["extraction"]["copied_from"] == rid
    assert body["progress"]["extraction"]["questions"] == 4
    assert (body["language"], body["review_language"]) == ("de", "fr")
    assert _rows_of(sf, body["id"]) == _rows_of(sf, rid)
    with sf() as s:
        clone = s.get(Run, body["id"])
        assert clone.progress["extraction"] == {"files_done": ["a.xlsx"], "skipped": [{"reason": "heading"}],
                                                "skipped_total": 3, "questions": 4, "copied_from": rid}
        assert "total" not in clone.progress and "model_calls" not in clone.progress and "answered" not in clone.progress
        assert clone.review_group_contexts == {"Vendor": [11]} and clone.language == "de"
        rows = {r.ordinal: r for r in s.query(RunQuestion).filter_by(run_id=clone.id)}
        assert rows[4].duplicate_of_id == rows[1].id and rows[3].excluded_by_user is True
        assert {r.run_id for r in rows.values()} == {clone.id} and {r.project_id for r in rows.values()} == {P1}
        assert [e.message for e in s.query(RunEvent).filter_by(run_id=clone.id).order_by(RunEvent.id)] == [
            f"run created as a clone of #{rid}", f"4 questions copied from #{rid}"]
        stored = len(rows)
    assert stored == 4 and body["progress"]["extraction"]["questions"] == stored


def test_clone_counts_the_copied_rows_when_the_driver_reports_no_row_count_for_insert_from_select(env, monkeypatch):
    c, fake, sf = env
    rid = _reviewed_run(c, fake, sf)
    run_statement = Session.execute

    def execute_without_insert_count(self, statement, *args, **kwargs):
        result = run_statement(self, statement, *args, **kwargs)
        return SimpleNamespace(rowcount=-1) if isinstance(statement, Insert) else result

    monkeypatch.setattr(Session, "execute", execute_without_insert_count)
    body = _clone(c, rid)
    stored = len(_rows_of(sf, body["id"]))
    assert stored == 4 and body["progress"]["extraction"]["questions"] == stored
    with sf() as s:
        messages = [e.message for e in s.query(RunEvent).filter_by(run_id=body["id"]).order_by(RunEvent.id)]
    assert messages[-1] == f"{stored} questions copied from #{rid}"


def test_clone_with_review_questions_copies_the_list_and_keeps_the_flag(env):
    c, fake, sf = env
    rid = _reviewed_run(c, fake, sf)
    body = _clone(c, rid, {"review_questions": True})
    assert body["progress"]["review_questions"] is True and body["progress"].get("total", 0) == 0
    assert body["progress"]["extraction"]["questions"] == 4
    assert _rows_of(sf, body["id"]) == _rows_of(sf, rid)


@pytest.mark.parametrize("status,held", [(lifecycle.REVIEW_PENDING, True), (lifecycle.FINISHED, False)],
                         ids=["unconfirmed_original", "confirmed_original"])
def test_clone_of_an_unconfirmed_list_is_held_for_review_again(env, status, held):
    c, fake, sf = env
    rid = _reviewed_run(c, fake, sf, status=status)
    body = _clone(c, rid)
    assert (body["progress"].get("review_questions") is True) is held
    assert body["progress"].get("total", 0) == 0 and body["progress"]["extraction"]["questions"] == 4
    assert body["progress"]["extraction"]["copied_from"] == rid
    assert _rows_of(sf, body["id"]) == _rows_of(sf, rid)


def test_clone_of_a_cancelled_original_copies_the_list_and_skips_review(env):
    c, fake, sf = env
    rid = _reviewed_run(c, fake, sf, status=lifecycle.CANCELLED)
    body = _clone(c, rid)
    assert body["progress"].get("review_questions") is None
    assert body["status"] == lifecycle.DRAFT and body["progress"]["extraction"]["copied_from"] == rid
    assert _rows_of(sf, body["id"]) == _rows_of(sf, rid)


def test_clone_leaves_the_original_run_and_its_rows_unchanged(env):
    c, fake, sf = env
    rid = _reviewed_run(c, fake, sf, status=lifecycle.REVIEW_PENDING)
    with sf() as s:
        ids = [r.id for r in s.query(RunQuestion).filter_by(run_id=rid).order_by(RunQuestion.ordinal)]
    rows, state = _rows_of(sf, rid), _run_state(sf, rid)
    body = _clone(c, rid)
    assert len(_rows_of(sf, body["id"])) == len(rows)
    assert _rows_of(sf, rid) == rows and _run_state(sf, rid) == state
    with sf() as s:
        assert [r.id for r in s.query(RunQuestion).filter_by(run_id=rid).order_by(RunQuestion.ordinal)] == ids


@pytest.mark.parametrize("case", ["never_reviewed", "extraction_cut_short", "no_rows", "every_row_excluded"])
def test_clone_without_a_complete_reviewed_list_extracts_again(env, case):
    c, fake, sf = env
    progress = dict(REVIEWED_PROGRESS)
    if case == "never_reviewed":
        progress.pop("review_questions")
    if case == "extraction_cut_short":
        progress["extraction"] = {**progress["extraction"], "files_done": []}
    rows = [] if case == "no_rows" else [{**row, "excluded_by_user": case == "every_row_excluded" or row.get("excluded_by_user", False)}
                                         for row in REVIEWED_ROWS]
    rid = _reviewed_run(c, fake, sf, progress=progress, rows=rows)
    body = _clone(c, rid)
    assert _rows_of(sf, body["id"]) == [] and "extraction" not in body["progress"]
    assert body["language"] is None
    with sf() as s:
        assert [e.message for e in s.query(RunEvent).filter_by(run_id=body["id"])] == [f"run created as a clone of #{rid}"]


def test_copied_list_starts_with_a_free_lock_and_revision_zero(env):
    c, fake, sf = env
    rid = _reviewed_run(c, fake, sf, status=lifecycle.REVIEW_PENDING, review_editor_id=ADMIN, review_editor_name="Ada",
                        review_lock_until=utcnow() + dt.timedelta(seconds=60), review_revision=7)
    body = _clone(c, rid)
    with sf() as s:
        clone, original = s.get(Run, body["id"]), s.get(Run, rid)
        assert _rows_of(sf, clone.id) == _rows_of(sf, rid)
        assert (clone.review_editor_id, clone.review_editor_name, clone.review_lock_until, clone.review_revision) == (
            None, None, None, 0)
        assert (original.review_editor_id, original.review_revision) == (ADMIN, 7)


def test_review_of_a_clone_changes_only_the_clone_rows(env):
    c, fake, sf = env
    rid = _reviewed_run(c, fake, sf, status=lifecycle.REVIEW_PENDING)
    original_rows, original_state = _rows_of(sf, rid), _run_state(sf, rid)
    clone_id = _clone(c, rid, {"review_questions": True})["id"]
    with sf() as s:
        clone = s.get(Run, clone_id)
        clone.status, clone.stage, clone.worker_credential, clone.queued_at = lifecycle.REVIEW_PENDING, None, None, utcnow()
        first = s.query(RunQuestion).filter_by(run_id=clone_id, ordinal=1).one().id
        s.commit()
    edit = f"/backend/runs/{clone_id}/review/questions/{first}"

    stale = c.patch(edit, json={"text": "Changed?"}, query_string={"revision": 5}, headers=hdr(EDITOR))
    assert stale.status_code == 409 and stale.get_json()["revision"] == 0, stale.get_json()
    done = c.patch(edit, json={"text": "Changed?"}, query_string={"revision": 0}, headers=hdr(EDITOR))
    assert done.status_code == 200, done.get_json()
    with sf() as s:
        assert s.get(RunQuestion, first).text_original == "Changed?" and s.get(Run, clone_id).review_revision == 1
        s.get(Run, clone_id).review_editor_id = ADMIN
        s.get(Run, clone_id).review_lock_until = utcnow() + dt.timedelta(seconds=60)
        s.commit()
    held = c.patch(edit, json={"text": "Again?"}, query_string={"revision": 1}, headers=hdr(EDITOR))
    assert held.status_code == 409 and held.get_json()["editor"]["id"] == ADMIN, held.get_json()
    with sf() as s:
        assert s.get(RunQuestion, first).text_original == "Changed?"
        s.get(Run, clone_id).review_editor_id = None
        s.get(Run, clone_id).review_lock_until = None
        s.commit()
    confirmed = c.post(f"/backend/runs/{clone_id}/start", query_string={"revision": 1}, headers=hdr(EDITOR))
    assert confirmed.status_code == 202 and confirmed.get_json()["status"] == lifecycle.CHECKING_CONFIG, confirmed.get_json()
    assert _rows_of(sf, rid) == original_rows and _run_state(sf, rid) == original_state


def test_second_clone_and_clone_of_a_clone_get_the_same_list(env):
    c, fake, sf = env
    rid = _reviewed_run(c, fake, sf)
    first, second = _clone(c, rid)["id"], _clone(c, rid)["id"]
    with sf() as s:
        s.get(Run, first).status, s.get(Run, first).queued_at = lifecycle.FINISHED, utcnow()
        s.commit()
    third = _clone(c, first)
    assert _rows_of(sf, first) == _rows_of(sf, second) == _rows_of(sf, third["id"]) == _rows_of(sf, rid)
    assert third["progress"]["extraction"]["copied_from"] == first


def test_clone_copies_a_long_list_in_order_with_its_links(env):
    c, fake, sf = env
    count = 1200
    rid = _reviewed_run(c, fake, sf, rows=[], progress={**REVIEWED_PROGRESS, "total": count})
    with sf() as s:
        made = [RunQuestion(project_id=P1, run_id=rid, ordinal=i, text_original=f"Q{i}?", location={}) for i in range(1, count + 1)]
        s.add_all(made)
        s.flush()
        for row, earlier in zip(made[1::2], made[0::2]):
            row.duplicate_of_id = earlier.id
        s.commit()
    body = _clone(c, rid)
    copied = _rows_of(sf, body["id"])
    assert len(copied) == count and body["progress"].get("total", 0) == 0
    assert body["progress"]["extraction"]["questions"] == count
    assert copied == _rows_of(sf, rid)
    assert [row[-1] for row in copied[:4]] == [None, 1, None, 3]


def test_clone_skips_a_duplicate_mark_whose_target_is_not_among_the_copied_rows(env):
    c, fake, sf = env
    rid = _reviewed_run(c, fake, sf)
    engine = sf().get_bind()

    def lose_a_target(conn, cursor, statement, parameters, context, executemany):
        # Another writer removes the copy of row 1 between the INSERT and the read of the duplicate marks.
        if statement.lstrip().upper().startswith("INSERT INTO RUN_QUESTION"):
            conn.execute(text("DELETE FROM run_question WHERE ordinal = 1 AND run_id <> :rid"), {"rid": rid})

    event.listen(engine, "after_cursor_execute", lose_a_target)
    try:
        created = c.post(f"/backend/runs/{rid}/clone", headers=hdr(EDITOR))
    finally:
        event.remove(engine, "after_cursor_execute", lose_a_target)
    assert created.status_code == 201, created.get_json()
    with sf() as s:
        rows = {r.ordinal: r for r in s.query(RunQuestion).filter_by(run_id=created.get_json()["id"])}
    assert 1 not in rows and rows[4].duplicate_of_id is None


@pytest.mark.parametrize("case", ["edited", "version_zero", "deleted"])
def test_clone_start_keeps_the_copied_config_version(env, case):
    c, fake, sf = env
    config_id, version_id = _config(sf, version=0 if case == "version_zero" else 1)
    rid = _settled_run(c, fake, sf, config_id=config_id, config_version_id=version_id)
    clone_id = c.post(f"/backend/runs/{rid}/clone", headers=hdr(EDITOR)).get_json()["id"]
    with sf() as s:
        if case == "edited":
            s.add(ConfigVersion(project_id=P1, config_id=config_id, version=2, created_at=utcnow()))
            s.get(Config, config_id).current_version = 2
        if case == "deleted":
            s.get(Config, config_id).is_deleted = True
        s.commit()
    started = c.post(f"/backend/runs/{clone_id}/start", headers=hdr(EDITOR))
    if case == "deleted":
        assert started.status_code == 409 and "config" in started.get_json()["error"]
        return
    assert started.status_code == 202, started.get_json()
    assert started.get_json()["config_version_id"] == version_id
    with sf() as s:
        run = s.get(Run, clone_id)
        assert run.status == lifecycle.QUEUED and run.worker_credential and run.config_version_id == version_id


def _run_with_sources(sf, snapshot, *, source_ids=(1,), items=(), recorded=True, project=P1):
    """A run whose snapshot names sync 1 of source 1; ``items`` are (key, name, version) rows of that sync."""
    with sf() as s:
        sync = SourceSync(project_id=project, source_id=1, trigger="run", decision="up_to_date", started_at=utcnow(),
                          status="finished", report={"items_recorded": True} if recorded else {})
        s.add(sync); s.flush()
        s.add_all([SourceSyncItem(project_id=project, sync_id=sync.id, item_key=key, name=name, version=version,
                                  url=f"https://x/{key}") for key, name, version in items])
        run = Run(project_id=project, name="r", status=lifecycle.ANSWERING, source_ids=list(source_ids),
                  sources_snapshot={k: {**v, "sync_id": sync.id} if v is not None else {} for k, v in snapshot.items()})
        s.add(run); s.commit()
        return run.id, sync.id


def test_run_detail_has_a_summary_with_one_line_per_source(env):
    c, _fake, sf = env
    snapshot = {"1": {"name": "Jira OPS", "decision": "clean_reindex", "added": 12, "changed": 2, "removed": 0},
                "2": {"name": "Wiki", "decision": "add_only", "added": 0, "changed": 0, "removed": 0}}
    rid, _sync = _run_with_sources(sf, snapshot, source_ids=(1, 2))
    summary = c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()["sources_summary"]
    assert summary == {"up_to_date": False, "title": "Sources synced",
                       "lines": ["Jira OPS: 12 added, 2 changed", "Wiki: synced"], "warnings": []}
    listed = next(r for r in c.get("/backend/runs", headers=hdr(VIEWER)).get_json()["items"] if r["id"] == rid)
    assert listed["sources_summary"] == summary


def test_summary_says_sources_up_to_date_only_when_every_source_is(env):
    c, _fake, sf = env
    quiet = {"name": "Jira OPS", "decision": "up_to_date"}
    rid, _sync = _run_with_sources(sf, {"1": quiet, "2": {"name": "Other", "decision": "toolkit_index"}}, source_ids=(1, 2))
    summary = c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()["sources_summary"]
    assert summary["up_to_date"] is True and summary["title"] == "Sources up to date"
    assert summary["lines"] == ["Jira OPS: up to date", "Other: up to date"] and summary["warnings"] == []
    mixed, _sync = _run_with_sources(sf, {"1": quiet, "2": {"name": "Wiki", "decision": "clean_reindex", "changed": 1}},
                                     source_ids=(1, 2))
    assert c.get(f"/backend/runs/{mixed}", headers=hdr(VIEWER)).get_json()["sources_summary"]["up_to_date"] is False


def test_summary_does_not_say_up_to_date_while_a_later_source_is_still_syncing(env):
    c, _fake, sf = env
    rid, _sync = _run_with_sources(sf, {"1": {"name": "Jira OPS", "decision": "up_to_date"}}, source_ids=(1, 2))
    summary = c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()["sources_summary"]
    assert summary["up_to_date"] is False and summary["title"] == "Sources synced"
    assert summary["lines"] == ["Jira OPS: up to date"]
    done, _sync = _run_with_sources(sf, {"1": {"name": "Jira OPS", "decision": "up_to_date"},
                                         "2": {"name": "Wiki", "decision": "up_to_date"}}, source_ids=(1, 2))
    assert c.get(f"/backend/runs/{done}", headers=hdr(VIEWER)).get_json()["sources_summary"]["up_to_date"] is True


def test_summary_shows_a_visible_line_when_the_change_check_failed_or_the_source_was_in_use(env):
    c, _fake, sf = env
    snapshot = {"1": {"name": "Jira OPS", "decision": "check_failed"},
                "2": {"name": "Wiki", "decision": "in_use"}}
    rid, _sync = _run_with_sources(sf, snapshot, source_ids=(1, 2))
    summary = c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()["sources_summary"]
    assert summary["lines"] == ["Jira OPS: change check failed, last index used",
                                "Wiki: another run is using the source, last index used"]
    assert summary["warnings"] == summary["lines"]      # the page shows these two without a click
    assert summary["up_to_date"] is False
    mixed, _sync = _run_with_sources(sf, {"1": snapshot["1"], "2": {"name": "Wiki", "decision": "clean_reindex"}},
                                     source_ids=(1, 2))
    kept = c.get(f"/backend/runs/{mixed}", headers=hdr(VIEWER)).get_json()["sources_summary"]
    assert kept["warnings"] == ["Jira OPS: change check failed, last index used"]


@pytest.mark.parametrize("entry, line", [
    ({"decision": "sync_failed", "error": "The source was deleted or turned off."}, "Wiki: The source was deleted or turned off."),
    ({"decision": "sync_failed"}, "Wiki: the sync failed"),
    ({"decision": "last_index"}, "Wiki: sync failed, last index used"),
    ({"decision": "left_out"}, "Wiki: sync failed, left out")])
def test_summary_shows_a_failed_source_as_a_warning(env, entry, line):
    c, _fake, sf = env
    rid, _sync = _run_with_sources(sf, {"1": {"name": "Wiki", **entry}})
    summary = c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()["sources_summary"]
    assert summary["lines"] == [line] and summary["warnings"] == [line] and summary["up_to_date"] is False


def test_summary_of_a_run_with_no_synced_source_has_no_lines(env):
    c, _fake, sf = env
    with sf() as s:
        run = Run(project_id=P1, name="fresh", status=lifecycle.DRAFT, source_ids=[1])
        s.add(run); s.commit()
        rid = run.id
    summary = c.get(f"/backend/runs/{rid}", headers=hdr(VIEWER)).get_json()["sources_summary"]
    assert summary == {"up_to_date": False, "title": "Sources synced", "lines": [], "warnings": []}


def test_items_route_pages_the_items_and_versions_the_run_used(env):
    c, _fake, sf = env
    items = [(f"K-{n:02d}", f"Item {n:02d}", f"v{n}") for n in range(5)]
    rid, sync_id = _run_with_sources(sf, {"1": {"name": "Lib", "decision": "up_to_date"}}, items=items)
    first = c.get(f"/backend/runs/{rid}/sources/1/items?limit=2", headers=hdr(VIEWER)).get_json()
    assert first["listed"] is True and first["sync_id"] == sync_id and first["decision"] == "up_to_date"
    assert (first["total"], first["limit"], first["offset"]) == (5, 2, 0)
    assert first["items"][0] == {"key": "K-00", "name": "Item 00", "version": "v0", "url": "https://x/K-00"}
    last = c.get(f"/backend/runs/{rid}/sources/1/items?limit=2&offset=4", headers=hdr(VIEWER)).get_json()
    assert [i["key"] for i in last["items"]] == ["K-04"]
    past = c.get(f"/backend/runs/{rid}/sources/1/items?limit=2&offset=5", headers=hdr(VIEWER)).get_json()
    assert past["items"] == [] and past["total"] == 5 and past["listed"] is True
    capped = c.get(f"/backend/runs/{rid}/sources/1/items?limit=100000&offset=-3", headers=hdr(VIEWER)).get_json()
    assert capped["limit"] == 200 and capped["offset"] == 0 and len(capped["items"]) == 5


def test_items_route_does_not_see_the_items_of_a_later_sync(env):
    c, _fake, sf = env
    rid, sync_id = _run_with_sources(sf, {"1": {"name": "Lib", "decision": "up_to_date"}}, items=[("A", "A", "1")])
    with sf() as s:
        later = SourceSync(project_id=P1, source_id=1, trigger="manual", started_at=utcnow(), status="finished",
                           report={"items_recorded": True})
        s.add(later); s.flush()
        s.add(SourceSyncItem(project_id=P1, sync_id=later.id, item_key="B", name="B", version="2"))
        s.commit()
    body = c.get(f"/backend/runs/{rid}/sources/1/items", headers=hdr(VIEWER)).get_json()
    assert body["sync_id"] == sync_id and [i["key"] for i in body["items"]] == ["A"]


@pytest.mark.parametrize("case", ["no_entry_yet", "other_toolkit", "old_sync", "sync_of_another_source"])
def test_items_route_says_not_listed_when_the_sync_has_no_list(env, case):
    c, _fake, sf = env
    snapshot = {"1": {"name": "Lib", "decision": "toolkit_index"}}
    recorded = case not in ("other_toolkit", "old_sync")
    rid, sync_id = _run_with_sources(sf, {} if case == "no_entry_yet" else snapshot, recorded=recorded,
                                     items=[("A", "A", "1")] if recorded else [])
    if case == "sync_of_another_source":
        with sf() as s:
            s.add(Source(project_id=P1, name="Second", type="uploaded_files", scope={}, status="ok"))
            s.flush()
            s.get(SourceSync, sync_id).source_id = 2
            s.commit()
    body = c.get(f"/backend/runs/{rid}/sources/1/items", headers=hdr(VIEWER))
    assert body.status_code == 200
    assert body.get_json()["listed"] is False and body.get_json()["items"] == [] and body.get_json()["total"] == 0


def test_items_route_refuses_a_source_the_run_does_not_use_and_another_project(env):
    c, _fake, sf = env
    rid, _sync = _run_with_sources(sf, {"1": {"name": "Lib", "decision": "up_to_date"}}, items=[("A", "A", "1")])
    assert c.get(f"/backend/runs/{rid}/sources/1/items", headers=hdr(VIEWER)).get_json()["total"] == 1
    assert c.get(f"/backend/runs/{rid}/sources/7/items", headers=hdr(VIEWER)).status_code == 404
    assert c.get(f"/backend/runs/{rid}/sources/1/items", headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.get("/backend/runs/9999/sources/1/items", headers=hdr(VIEWER)).status_code == 404
