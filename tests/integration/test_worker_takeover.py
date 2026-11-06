"""Real PostgreSQL: a killed worker's run is re-claimed and finished by another worker
(PLAN.md §4 "Lease + heartbeat", §10.5). Needs QUESTIONNAIRE_TEST_DATABASE_URL."""

import os
import signal
import subprocess
import sys
import time

import pytest
from sqlalchemy import text

from plugins.questionnaire_plugin.core.db.base import make_engine, make_session_factory
from plugins.questionnaire_plugin.core.db.migrate import downgrade_base, upgrade_head
from plugins.questionnaire_plugin.core.db.models import Run, RunEvent
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.runs.leasing import claim_run

DB_URL = os.environ.get("QUESTIONNAIRE_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.integration
PYLON_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))

if not DB_URL:
    pytest.skip("QUESTIONNAIRE_TEST_DATABASE_URL not set", allow_module_level=True)


@pytest.fixture
def pg():
    engine = make_engine(DB_URL)
    downgrade_base(DB_URL)
    upgrade_head(DB_URL)
    yield make_session_factory(engine)
    engine.dispose()


def start_worker(stage_set: str, worker_id: str, lease: int = 3, heartbeat: int = 1) -> subprocess.Popen:
    env = {
        **os.environ,
        "WORKER_MODE": "1",
        "QUESTIONNAIRE_DATABASE_URL": DB_URL,
        "QUESTIONNAIRE_STAGE_SET": stage_set,
        "QUESTIONNAIRE_LEASE_SECONDS": str(lease),
        "QUESTIONNAIRE_HEARTBEAT_SECONDS": str(heartbeat),
        "QUESTIONNAIRE_POLL_SECONDS": "0.2",
        "QUESTIONNAIRE_SHUTDOWN_GRACE_SECONDS": "1",
        "PYTHONPATH": PYLON_ROOT,
    }
    return subprocess.Popen([sys.executable, "-m", "plugins.questionnaire_plugin.worker.main"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def wait_until(predicate, timeout=20.0, step=0.2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def test_killed_worker_run_is_reclaimed_and_finished(pg):
    with pg() as s:
        s.add(Run(project_id=1, name="takeover")); s.commit()

    blocker = start_worker("block_forever", "blocker")
    try:
        def claimed():
            with pg() as s:
                run = s.query(Run).one()
                return run.lease_owner is not None and run.status == lifecycle.SYNCING
        assert wait_until(claimed), blocker.stdout.read() if blocker.poll() is not None else "not claimed in time"
        with pg() as s:
            first_owner = s.query(Run).one().lease_owner
        blocker.kill()           # SIGKILL: no shutdown hook, the lease simply stops being renewed
        blocker.wait(5)
    finally:
        if blocker.poll() is None:
            blocker.kill()

    finisher = start_worker("noop", "finisher")
    try:
        def finished():
            with pg() as s:
                return s.query(Run).one().status == lifecycle.FINISHED
        if not wait_until(finished, timeout=30):
            finisher.kill(); finisher.wait(5)
            with pg() as s:
                run = s.query(Run).one()
                state = (run.status, run.lease_owner, run.lease_until, run.attempt)
            pytest.fail(f"run was not re-claimed after the lease expired: {state}; worker log:\n{finisher.stdout.read()}")
        with pg() as s:
            run = s.query(Run).one()
            assert run.attempt == 2 and run.lease_owner is None and run.finished_at is not None
            stages = [e.stage for e in s.query(RunEvent).order_by(RunEvent.id) if e.stage]
        assert stages[0] == "syncing" and stages[-1] == "exporting"
        assert first_owner != run.lease_owner
    finally:
        finisher.send_signal(signal.SIGTERM)
        assert finisher.wait(10) == 0


def test_concurrent_claims_never_share_a_run(pg):
    import threading
    with pg() as s:
        for i in range(6):
            s.add(Run(project_id=1, name=f"r{i}"))
        s.commit()
    claimed: list[int] = []
    lock = threading.Lock()

    def worker(name):
        with pg() as s:
            while True:
                run = claim_run(s, name, lease_seconds=60, installation_max_runs=4)
                if run is None:
                    return
                with lock:
                    claimed.append(run.id)

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(4)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert len(claimed) == 4 and len(set(claimed)) == 4      # installation ceiling, no duplicates
    with pg() as s:
        assert s.execute(text("select count(*) from run where lease_owner is not null")).scalar_one() == 4
