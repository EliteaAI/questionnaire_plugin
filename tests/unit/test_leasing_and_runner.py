import datetime as dt
import threading
import time

import pytest

from plugins.questionnaire_plugin.core.db.base import utcnow
from plugins.questionnaire_plugin.core.db.models import Run, RunEvent
from plugins.questionnaire_plugin.core.pipeline.stages import (
    LeaseHandle, NoopStage, RunContext, StageRunner, noop_stage_set, stage_set_by_name,
)
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.runs.leasing import LeaseLost, claim_run, fenced_update, heartbeat
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.worker.main import Worker


def _add_run(sf, project_id=1, **kw):
    with sf() as s:
        run = Run(project_id=project_id, name=kw.pop("name", "r"), status=kw.pop("status", "created"), **kw)
        s.add(run); s.commit()
        return run.id


def test_claim_is_exclusive_and_respects_installation_cap(session_factory):
    for _ in range(3):
        _add_run(session_factory)
    with session_factory() as s:
        a = claim_run(s, "w1", lease_seconds=60, installation_max_runs=2)
        b = claim_run(s, "w2", lease_seconds=60, installation_max_runs=2)
        c = claim_run(s, "w3", lease_seconds=60, installation_max_runs=2)
    assert a.id != b.id and c is None            # third run waits: installation ceiling
    assert a.status == lifecycle.QUEUED and a.lease_owner == "w1" and a.attempt == 1


def test_expired_lease_is_reclaimed_and_heartbeat_fences(session_factory):
    run_id = _add_run(session_factory)
    t0 = utcnow()
    with session_factory() as s:
        first = claim_run(s, "w1", lease_seconds=60, installation_max_runs=4, clock=lambda: t0)
        assert first.id == run_id
        assert claim_run(s, "w2", lease_seconds=60, installation_max_runs=4, clock=lambda: t0) is None
        later = t0 + dt.timedelta(seconds=61)
        second = claim_run(s, "w2", lease_seconds=60, installation_max_runs=4, clock=lambda: later)
        assert second.id == run_id and second.lease_owner == "w2" and second.attempt == 2
        # the old owner's heartbeat and writes are refused
        assert heartbeat(s, "w1", [run_id], lease_seconds=60, clock=lambda: later) == set()
        with pytest.raises(LeaseLost):
            fenced_update(s, run_id, "w1", status="answering")
        assert heartbeat(s, "w2", [run_id], lease_seconds=60, clock=lambda: later) == {run_id}


def test_cancel_requested_runs_are_not_claimed(session_factory):
    _add_run(session_factory, cancel_requested=True)
    with session_factory() as s:
        assert claim_run(s, "w1", lease_seconds=60, installation_max_runs=4) is None


def test_cancel_of_a_run_whose_worker_died_is_finalised(session_factory):
    """Cancel requested while a worker held the run, then the worker died: the next claim
    pass finishes the run as cancelled instead of leaving it in its stage forever."""
    t0 = utcnow()
    run_id = _add_run(session_factory, status=lifecycle.ANSWERING, stage="answering", lease_owner="dead",
                      lease_until=t0 + dt.timedelta(seconds=30), cancel_requested=True, worker_credential=b"x")
    with session_factory() as s:
        assert claim_run(s, "w1", lease_seconds=60, installation_max_runs=4, clock=lambda: t0) is None
        assert s.get(Run, run_id).status == lifecycle.ANSWERING          # lease still live: its owner decides
    later = t0 + dt.timedelta(seconds=31)
    with session_factory() as s:
        assert claim_run(s, "w1", lease_seconds=60, installation_max_runs=4, clock=lambda: later) is None
        run = s.get(Run, run_id)
        assert run.status == lifecycle.CANCELLED and run.lease_owner is None and run.worker_credential is None


def test_runner_drives_run_to_finished_with_events(session_factory):
    run_id = _add_run(session_factory)
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    runner = StageRunner(noop_stage_set(), session_factory)
    ctx = RunContext(run_id=run_id, project_id=1, session_factory=session_factory, lease=LeaseHandle("w1"))
    assert runner.run(ctx) == lifecycle.FINISHED
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert run.status == lifecycle.FINISHED and run.lease_owner is None and run.finished_at is not None
        messages = [e.message for e in s.query(RunEvent).filter_by(run_id=run_id).order_by(RunEvent.id)]
    assert messages[0] == "stage syncing started" and messages[-1] == "run finished"
    assert len(messages) == 2 * len(lifecycle.WORKER_STAGES) + 1


def test_runner_resumes_at_the_interrupted_stage(session_factory):
    run_id = _add_run(session_factory, status=lifecycle.ANSWERING, stage="answering")
    with session_factory() as s:
        claim_run(s, "w2", lease_seconds=60, installation_max_runs=4)
    runner = StageRunner(noop_stage_set(), session_factory)
    ctx = RunContext(run_id=run_id, project_id=1, session_factory=session_factory, lease=LeaseHandle("w2"))
    assert runner.run(ctx) == lifecycle.FINISHED
    with session_factory() as s:
        stages = [e.stage for e in s.query(RunEvent).filter_by(run_id=run_id).order_by(RunEvent.id) if e.stage]
    assert stages[0] == "answering" and "syncing" not in stages    # earlier stages are not re-run


class FailingStage(NoopStage):
    def execute(self, ctx):
        raise RuntimeError("boom with secret=abc")


def test_runner_failure_is_typed_and_lease_released(session_factory):
    run_id = _add_run(session_factory)
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    runner = StageRunner([FailingStage("syncing", lifecycle.SYNCING)], session_factory)
    ctx = RunContext(run_id=run_id, project_id=1, session_factory=session_factory, lease=LeaseHandle("w1"))
    assert runner.run(ctx) == lifecycle.FAILED
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert run.status == lifecycle.FAILED and run.error.startswith("RuntimeError") and run.lease_owner is None


def test_runner_stops_silently_when_lease_lost(session_factory):
    run_id = _add_run(session_factory)
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    handle = LeaseHandle("w1"); handle.lost.set()
    runner = StageRunner(noop_stage_set(), session_factory)
    ctx = RunContext(run_id=run_id, project_id=1, session_factory=session_factory, lease=handle)
    assert runner.run(ctx) == "lease_lost"
    with session_factory() as s:
        assert s.get(Run, run_id).lease_owner == "w1"     # untouched: the new owner's writes win


def test_cancel_between_stages(session_factory):
    run_id = _add_run(session_factory)
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
        s.get(Run, run_id).cancel_requested = True; s.commit()
    runner = StageRunner(noop_stage_set(), session_factory)
    ctx = RunContext(run_id=run_id, project_id=1, session_factory=session_factory, lease=LeaseHandle("w1"))
    assert runner.run(ctx) == lifecycle.CANCELLED


def test_unknown_stage_set():
    with pytest.raises(ValueError):
        stage_set_by_name("nope")


def test_worker_loop_claims_up_to_its_ceiling_and_finishes(session_factory, sqlite_url):
    for _ in range(3):
        _add_run(session_factory)
    settings = Settings(database_url=sqlite_url, worker_max_runs=2, lease_seconds=5, heartbeat_seconds=1,
                        poll_seconds=0.05, stage_set="noop")
    worker = Worker(settings, session_factory, worker_id="wA", shutdown_grace_seconds=5)
    thread = threading.Thread(target=worker.serve_forever); thread.start()
    deadline = time.time() + 10
    while time.time() < deadline:
        with session_factory() as s:
            if s.query(Run).filter(Run.status == lifecycle.FINISHED).count() == 3:
                break
        time.sleep(0.05)
    worker.request_stop(); thread.join(10)
    with session_factory() as s:
        assert s.query(Run).filter(Run.status == lifecycle.FINISHED).count() == 3
        assert s.query(Run).filter(Run.lease_owner.is_not(None)).count() == 0
    assert worker.claimed_total == 3
