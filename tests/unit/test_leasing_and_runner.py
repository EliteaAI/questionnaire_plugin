import datetime as dt
import threading
import time

import pytest
from sqlalchemy import event

from plugins.questionnaire_plugin.core.db.base import as_utc, utcnow
from plugins.questionnaire_plugin.core.db.models import Run, RunEvent
from plugins.questionnaire_plugin.core.pipeline.stages import (
    LeaseHandle, NoopStage, RunContext, RunWaitsForUser, StageRunner, noop_stage_set, stage_set_by_name,
)
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.runs.leasing import (
    LeaseLost, cancel_if_unleased, claim_run, count_leased, fenced_update, finalise_orphaned_cancels, heartbeat,
    queue_position, queue_positions,
)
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


def test_queue_position_counts_waiting_runs_ahead(session_factory):
    t0 = utcnow()
    ids = [_add_run(session_factory, project_id=p, status=lifecycle.QUEUED, created_at=t0 + dt.timedelta(seconds=i))
           for i, p in enumerate((1, 2, 1))]
    with session_factory() as s:
        first = claim_run(s, "w1", lease_seconds=60, installation_max_runs=1, clock=lambda: t0)
        assert first.id == ids[0]
        # the limit is reached: the other two wait, in claim order, whatever their project
        assert queue_position(s, s.get(Run, ids[1]), t0) == 1
        assert queue_position(s, s.get(Run, ids[2]), t0) == 2


def test_queue_position_is_null_when_leased_cancelled_or_not_queued(session_factory):
    t0 = utcnow()
    leased = _add_run(session_factory, status=lifecycle.QUEUED, lease_owner="w1", lease_until=t0 + dt.timedelta(seconds=30))
    cancelled = _add_run(session_factory, status=lifecycle.QUEUED, cancel_requested=True)
    draft = _add_run(session_factory, status=lifecycle.DRAFT)
    answering = _add_run(session_factory, status=lifecycle.ANSWERING, stage="answering")
    expired = _add_run(session_factory, status=lifecycle.QUEUED, lease_owner="w1", lease_until=t0 - dt.timedelta(seconds=1))
    with session_factory() as s:
        assert [queue_position(s, s.get(Run, i), t0) for i in (leased, cancelled, draft)] == [None] * 3
        # a run that resumed into a worker stage waits in the same line as a queued run
        assert queue_position(s, s.get(Run, answering), t0) == 1
        assert queue_position(s, s.get(Run, expired), t0) == 2


def test_a_lease_that_ends_exactly_now_counts_as_free_everywhere(session_factory):
    """One instant splits the runs the same way in the claim, the queue position, the
    leased count and the orphan cancel: ``lease_until > now`` is live, anything else is free."""
    t0 = utcnow()
    edge = _add_run(session_factory, status=lifecycle.QUEUED, lease_owner="w1", lease_until=t0)
    orphan = _add_run(session_factory, status=lifecycle.ANSWERING, stage="answering", lease_owner="w1",
                      lease_until=t0, cancel_requested=True)
    with session_factory() as s:
        assert count_leased(s, t0) == 0
        assert queue_position(s, s.get(Run, edge), t0) == 1
        assert finalise_orphaned_cancels(s, t0) == 1 and s.get(Run, orphan).status == lifecycle.CANCELLED
        s.commit()
        assert claim_run(s, "w2", lease_seconds=60, installation_max_runs=4, clock=lambda: t0).id == edge


def test_queue_position_accepts_a_naive_now(session_factory):
    run_id = _add_run(session_factory, status=lifecycle.QUEUED)
    with session_factory() as s:
        assert queue_position(s, s.get(Run, run_id), utcnow().replace(tzinfo=None)) == 1


def test_waiting_runs_are_ordered_by_when_they_joined_the_line(session_factory):
    """A run that is queued again after a pause stands behind runs that queued before it,
    however old its row is."""
    t0 = utcnow()
    old = _add_run(session_factory, status=lifecycle.QUEUED, created_at=t0 - dt.timedelta(days=2),
                   queued_at=t0 + dt.timedelta(seconds=5))
    newer = _add_run(session_factory, status=lifecycle.QUEUED, created_at=t0 - dt.timedelta(days=1),
                     queued_at=t0 + dt.timedelta(seconds=1))
    legacy = _add_run(session_factory, status=lifecycle.QUEUED, created_at=t0 - dt.timedelta(days=3))
    with session_factory() as s:
        assert queue_positions(s, [s.get(Run, i) for i in (legacy, newer, old)], t0) == {legacy: 1, newer: 2, old: 3}
        assert claim_run(s, "w1", lease_seconds=60, installation_max_runs=1, clock=lambda: t0).id == legacy


def test_claim_stamps_queued_at_when_it_queues_a_created_run(session_factory):
    run_id = _add_run(session_factory)
    t0 = utcnow()
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4, clock=lambda: t0)
        run = s.get(Run, run_id)
        assert run.status == lifecycle.QUEUED and as_utc(run.queued_at) == t0


def test_queue_positions_for_a_list_run_in_one_query(session_factory):
    t0 = utcnow()
    ids = [_add_run(session_factory, status=lifecycle.QUEUED, created_at=t0 + dt.timedelta(seconds=i)) for i in range(4)]
    done = _add_run(session_factory, status=lifecycle.FINISHED)
    with session_factory() as s:
        runs = [s.get(Run, i) for i in (*ids, done)]
        statements = []

        def listener(conn, cursor, statement, *rest):
            statements.append(statement)

        event.listen(s.get_bind(), "before_cursor_execute", listener)
        try:
            positions = queue_positions(s, runs, t0)
        finally:
            event.remove(s.get_bind(), "before_cursor_execute", listener)
    assert positions == {ids[0]: 1, ids[1]: 2, ids[2]: 3, ids[3]: 4}
    assert len(statements) == 1


def test_cancel_if_unleased_ends_only_a_queued_run_nobody_holds(session_factory):
    t0 = utcnow()
    free = _add_run(session_factory, status=lifecycle.QUEUED, worker_credential=b"x")
    held = _add_run(session_factory, status=lifecycle.QUEUED, lease_owner="w1", lease_until=t0 + dt.timedelta(seconds=30))
    stage = _add_run(session_factory, status=lifecycle.ANSWERING, stage="answering")
    with session_factory() as s:
        assert cancel_if_unleased(s, free, t0) is True
        assert cancel_if_unleased(s, held, t0) is False
        assert cancel_if_unleased(s, stage, t0) is False
        s.commit()
        s.expire_all()
        run = s.get(Run, free)
        assert run.status == lifecycle.CANCELLED and run.worker_credential is None and as_utc(run.finished_at) == t0
        assert s.get(Run, held).status == lifecycle.QUEUED and s.get(Run, stage).status == lifecycle.ANSWERING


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


def test_a_run_held_for_review_is_not_claimed(session_factory):
    run_id = _add_run(session_factory, status=lifecycle.REVIEW_PENDING, worker_credential=None)
    with session_factory() as s:
        assert claim_run(s, "w1", lease_seconds=60, installation_max_runs=4) is None
        run = s.get(Run, run_id)
        assert run.status == lifecycle.REVIEW_PENDING and run.lease_owner is None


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


class _RefusingStage(NoopStage):
    """Raises a platform refusal once, then works (the budget was raised, or the user signed in again)."""

    def __init__(self, name, status, error):
        super().__init__(name, status)
        self.error = error

    def execute(self, ctx):
        if self.error is not None:
            error, self.error = self.error, None
            raise error


@pytest.mark.parametrize("error_name,reason", [("BudgetExceeded", "cost_limit"),
                                               ("CredentialExpired", "credential_expired")])
def test_platform_refusal_in_any_stage_pauses_and_resumes(session_factory, error_name, reason):
    """A used-up budget or an expired session never fails a run: it pauses in its stage and Resume continues."""
    from plugins.questionnaire_plugin.core.platform import errors
    run_id = _add_run(session_factory)
    stages = [NoopStage("syncing", lifecycle.SYNCING),
              _RefusingStage("extracting", lifecycle.EXTRACTING, getattr(errors, error_name)("refused")),
              NoopStage("answering", lifecycle.ANSWERING)]
    runner = StageRunner(stages, session_factory)
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    ctx = RunContext(run_id=run_id, project_id=1, session_factory=session_factory, lease=LeaseHandle("w1"))
    assert runner.run(ctx) == lifecycle.PAUSED
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert (run.status, run.pause_reason, run.stage) == (lifecycle.PAUSED, reason, "extracting")
        assert run.error.endswith("refused") and run.lease_owner is None
        run.status, run.pause_reason = lifecycle.QUEUED, None          # what Resume does
        s.commit()
    with session_factory() as s:
        claim_run(s, "w2", lease_seconds=60, installation_max_runs=4)
    ctx = RunContext(run_id=run_id, project_id=1, session_factory=session_factory, lease=LeaseHandle("w2"))
    assert runner.run(ctx) == lifecycle.FINISHED
    with session_factory() as s:
        messages = [e.message for e in s.query(RunEvent).filter_by(run_id=run_id).order_by(RunEvent.id)]
    assert messages.count("stage syncing started") == 1                   # finished work is not redone
    assert messages.count("stage extracting started") == 2 and messages[-1] == "run finished"


class _WaitingStage(NoopStage):
    """Ends its work with a choice for the user; ``cancel_first`` asks a cancel before it says so."""

    def __init__(self, name, status, cancel_first=False):
        super().__init__(name, status)
        self.cancel_first = cancel_first

    def execute(self, ctx):
        if self.cancel_first:
            with ctx.session_factory() as s:
                s.get(Run, ctx.run_id).cancel_requested = True
                s.commit()
        raise RunWaitsForUser(1, 3)


def _run_waiting_stage(session_factory, cancel_first):
    run_id = _add_run(session_factory, worker_credential=b"x")
    stages = [_WaitingStage("syncing", lifecycle.SYNCING, cancel_first), NoopStage("extracting", lifecycle.EXTRACTING)]
    with session_factory() as s:
        claim_run(s, "w1", lease_seconds=60, installation_max_runs=4)
    ctx = RunContext(run_id=run_id, project_id=1, session_factory=session_factory, lease=LeaseHandle("w1"))
    return run_id, StageRunner(stages, session_factory).run(ctx)


def test_a_stage_that_waits_for_the_user_keeps_its_stage_and_lets_go_of_the_run(session_factory):
    run_id, final = _run_waiting_stage(session_factory, cancel_first=False)
    assert final == lifecycle.WAITING_USER
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert (run.status, run.stage, run.error) == (lifecycle.WAITING_USER, "syncing", "1 of 3 sources failed to sync.")
        assert run.worker_credential is None and run.lease_owner is None and run.pause_reason is None
        events = s.query(RunEvent).filter_by(run_id=run_id).order_by(RunEvent.id).all()
    assert [e.message for e in events] == ["stage syncing started", "1 of 3 sources failed to sync."]
    assert events[-1].level == "warning"           # the extracting stage did not start


def test_a_cancel_asked_before_the_wait_ends_the_run_as_cancelled(session_factory):
    run_id, final = _run_waiting_stage(session_factory, cancel_first=True)
    assert final == lifecycle.CANCELLED
    with session_factory() as s:
        run = s.get(Run, run_id)
        assert run.status == lifecycle.CANCELLED and run.worker_credential is None and run.lease_owner is None
