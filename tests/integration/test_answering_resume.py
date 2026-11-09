"""Real PostgreSQL: a worker SIGKILLed in the middle of answering is replaced by a second
worker that finishes the run, and every question ends with exactly one final answer
(PLAN.md §4 "checkpoint unit = batch", story #7366 AC2). Needs QUESTIONNAIRE_TEST_DATABASE_URL."""

import os
import signal
import subprocess
import sys
import time

import pytest
from sqlalchemy import func, select

from plugins.questionnaire_plugin.core.db.base import make_engine, make_session_factory, utcnow
from plugins.questionnaire_plugin.core.db.migrate import downgrade_base, upgrade_head
from plugins.questionnaire_plugin.core.db.models import Run, RunAnswer, RunQuestion, Source
from plugins.questionnaire_plugin.core.runs import lifecycle

DB_URL = os.environ.get("QUESTIONNAIRE_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.integration
PYLON_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
QUESTIONS = 40

if not DB_URL:
    pytest.skip("QUESTIONNAIRE_TEST_DATABASE_URL not set", allow_module_level=True)


@pytest.fixture
def pg():
    engine = make_engine(DB_URL)
    downgrade_base(DB_URL)
    upgrade_head(DB_URL)
    yield make_session_factory(engine)
    engine.dispose()


def start_worker(worker_tag: str, answer_delay: str = "0.4") -> subprocess.Popen:
    env = {
        **os.environ, "WORKER_MODE": "1", "QUESTIONNAIRE_DATABASE_URL": DB_URL, "QUESTIONNAIRE_STAGE_SET": "m1",
        "QUESTIONNAIRE_SERVICES_FACTORY": "plugins.questionnaire_plugin.tests.fakes:services_from_env",
        "FAKE_ANSWER_DELAY": answer_delay, "QUESTIONNAIRE_LEASE_SECONDS": "3", "QUESTIONNAIRE_HEARTBEAT_SECONDS": "1",
        "QUESTIONNAIRE_POLL_SECONDS": "0.2", "QUESTIONNAIRE_SHUTDOWN_GRACE_SECONDS": "1", "PYTHONPATH": PYLON_ROOT,
    }
    return subprocess.Popen([sys.executable, "-m", "plugins.questionnaire_plugin.worker.main"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def wait_until(predicate, timeout=30.0, step=0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def test_killed_worker_mid_answering_resumes_without_duplicate_answers(pg):
    with pg() as s:
        src = Source(project_id=1, name="Lib", type="uploaded_files", scope={}, status="ok", toolkit_id=1,
                     index_name="qsrc1", last_sync_at=utcnow(), item_count=1)
        s.add(src); s.flush()
        run = Run(project_id=1, name="resume", status=lifecycle.ANSWERING, stage="answering", source_ids=[src.id],
                  worker_credential=b"fake", language="en", progress={"total": QUESTIONS},
                  sources_snapshot={str(src.id): {"name": "Lib", "toolkit_id": 1, "index_name": "qsrc1", "item_count": 1}})
        s.add(run); s.flush()
        for i in range(QUESTIONS):
            s.add(RunQuestion(project_id=1, run_id=run.id, ordinal=i + 1, client_number=f"K{i:03d}",
                              text_original=f"question {i}", group="EPAM" if i % 2 else "AACS", location={}))
        s.commit()
        run_id = run.id

    def answers():
        with pg() as s:
            return s.execute(select(func.count()).select_from(RunAnswer)).scalar_one()

    first = start_worker("first")
    try:
        assert wait_until(lambda: answers() >= 6, timeout=40), (first.stdout.read() if first.poll() is not None else "no answers")
        first.kill()                      # mid-batch: the in-flight batches are never committed
        first.wait(5)
    finally:
        if first.poll() is None:
            first.kill()
    after_kill = answers()
    assert 0 < after_kill < QUESTIONS

    second = start_worker("second", answer_delay="0.05")
    try:
        if not wait_until(lambda: _status(pg, run_id) == lifecycle.FINISHED, timeout=60):
            second.kill(); second.wait(5)
            pytest.fail(f"run did not finish after takeover; status {_status(pg, run_id)}; log:\n{second.stdout.read()}")
        with pg() as s:
            run = s.get(Run, run_id)
            rows = s.execute(select(RunAnswer.run_question_id, func.count()).group_by(RunAnswer.run_question_id)).all()
            assert len(rows) == QUESTIONS, "every question has an answer"
            assert all(n == 1 for _, n in rows), "no question was answered twice"
            assert run.attempt == 2 and run.progress["done"] == QUESTIONS and run.progress["answered"] == QUESTIONS
            assert run.worker_credential is None and run.lease_owner is None
    finally:
        second.send_signal(signal.SIGTERM)
        assert second.wait(10) == 0


def _status(pg, run_id):
    with pg() as s:
        return s.get(Run, run_id).status
