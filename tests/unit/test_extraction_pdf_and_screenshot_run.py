"""One run with a text PDF and a screenshot: both files give questions that keep their printed numbers."""

import pytest

from plugins.questionnaire_plugin.core.db.models import Run, RunQuestion, Source
from plugins.questionnaire_plugin.core.pipeline.stages import (
    LeaseHandle, RunContext, StageRunner, stage_set_by_name,
)
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.runs.leasing import claim_run
from plugins.questionnaire_plugin.tests.fakes import jpeg_bytes, pdf_bytes, png_bytes, services

P = 1

PDF_NAME = "autotest_policy.pdf"


def _extract(session_factory, files):
    """Extract a run that holds every file of ``files``; returns the services, the run id and the final status."""
    srv = services(files=files)
    srv.overrides.update({"run.retries": 0, "model.vision": "vision-model"})
    with session_factory() as s:
        src = Source(project_id=P, name="Lib", type="uploaded_files", scope={}, status="new")
        s.add(src)
        s.flush()
        run = Run(project_id=P, name="Sample", status=lifecycle.QUEUED, source_ids=[src.id],
                  files=[{"name": n, "size": len(d), "key": f"runs/1/input/{n}"} for n, d in files.items()],
                  worker_credential=b"fake")
        s.add(run)
        s.commit()
        run_id = run.id
        srv.platform.upload_artifact(P, f"questionnaire-1-src-{src.id}", "Handbook.pdf", b"%PDF")
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    ctx = RunContext(run_id=run_id, project_id=P, session_factory=session_factory, lease=LeaseHandle("w1"), services=srv)
    return srv, run_id, StageRunner(stage_set_by_name("m1")[:2], session_factory).run(ctx)


def _stored(session_factory, run_id):
    with session_factory() as s:
        rows = s.query(RunQuestion).filter_by(run_id=run_id).order_by(RunQuestion.ordinal).all()
        return [(q.location.get("file"), q.client_number, q.text_original) for q in rows]


@pytest.mark.parametrize("shot_name,make", [("autotest_shot.png", png_bytes), ("autotest_shot.jpg", jpeg_bytes)],
                         ids=["png", "jpg"])
def test_a_text_pdf_and_a_screenshot_in_one_run_keep_their_question_numbers(session_factory, shot_name, make):
    pdf = pdf_bytes([{"lines": ["Access control", "1. Is MFA on for every admin account?",
                                "2. Who approves access rights?"]}])
    shot = make(("3.1 Are the access logs kept for a year?", "3.2 Who reviews the logs every week?"))
    srv, run_id, status = _extract(session_factory, {PDF_NAME: pdf, shot_name: shot})
    assert status == lifecycle.FINISHED
    assert _stored(session_factory, run_id) == [
        (PDF_NAME, "1.", "Is MFA on for every admin account?"),
        (PDF_NAME, "2.", "Who approves access rights?"),
        (shot_name, "3.1", "Are the access logs kept for a year?"),
        (shot_name, "3.2", "Who reviews the logs every week?")]
    # the text PDF needs no model for reading; the screenshot is read through the vision model exactly once
    vision = [c for c in srv.llm.calls if isinstance(c[-1]["content"], list)]
    assert len(vision) == 1
    with session_factory() as s:
        progress = s.get(Run, run_id).progress["extraction"]
    assert sorted(progress["files_done"]) == sorted([PDF_NAME, shot_name])
    assert progress["vision_pages"] == 1


def test_a_screenshot_next_to_a_text_pdf_is_not_lost_when_the_pdf_has_no_text_layer(session_factory):
    scanned = pdf_bytes([{"jpeg": jpeg_bytes(("1. Is there a policy?", "2. Who approves it?"))}])
    shot = png_bytes(("3. Is it reviewed every year?",))
    srv, run_id, status = _extract(session_factory, {PDF_NAME: scanned, "autotest_shot.png": shot})
    assert status == lifecycle.FINISHED
    assert _stored(session_factory, run_id) == [
        (PDF_NAME, "1.", "Is there a policy?"), (PDF_NAME, "2.", "Who approves it?"),
        ("autotest_shot.png", "3.", "Is it reviewed every year?")]
    assert len([c for c in srv.llm.calls if isinstance(c[-1]["content"], list)]) == 2
