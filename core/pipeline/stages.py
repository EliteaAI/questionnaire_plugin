"""Stage runner (PLAN.md §5 skeleton). Each stage is a class with ``execute(ctx)``;
the runner checkpoints the run's status before and after every stage with a fenced
write, so a run always resumes at the stage it was in when the worker died."""

from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, Sequence

from sqlalchemy.orm import Session, sessionmaker

from ..db.base import utcnow
from ..db.models import Run, RunEvent
from ..runs import lifecycle
from ..platform.errors import BudgetExceeded, CredentialExpired
from ..runs.leasing import LeaseLost, fenced_update, release
from .config_check import REVIEW_HELD, RunWaitsForClarification

log = logging.getLogger(__name__)

ERROR_TEXT_LIMIT = 1000
REVIEW_FLAG = "review_questions"      # key of run.progress: every progress write spreads the old value, so it survives


class RunCancelled(RuntimeError):
    pass


class RunPaused(RuntimeError):
    """The run must stop and wait for the user (PLAN.md §4): ``reason`` is one of
    ``lifecycle.PAUSE_REASONS``; finished batches are kept and the stage resumes later."""

    def __init__(self, reason: str, detail: str = "") -> None:
        if reason not in lifecycle.PAUSE_REASONS:
            raise ValueError(f"unknown pause reason {reason!r}")
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


class RunWaitsForUser(RuntimeError):
    """The stage ended with a choice only the user can make (continue or cancel): the run keeps its stage and the
    worker lets go of it. The text of the run error is fixed, so no source or platform text reaches it."""

    def __init__(self, count: int, total: int) -> None:
        super().__init__(f"{count} of {total} sources failed to sync.")
        self.count = count
        self.total = total


@dataclass
class LeaseHandle:
    """Shared between the heartbeat thread and the stage runner."""

    worker_id: str
    lost: threading.Event = field(default_factory=threading.Event)
    stop: threading.Event = field(default_factory=threading.Event)

    def check(self) -> None:
        if self.lost.is_set():
            raise LeaseLost("lease lost")


@dataclass
class RunContext:
    run_id: int
    project_id: int
    session_factory: sessionmaker
    lease: LeaseHandle
    stage_name: str = ""
    services: Any = None          # RunServices (platform/LLM clients, settings) for the real stages

    def check(self) -> None:
        """Cooperative cancellation point: lease lost or cancel requested."""
        self.lease.check()
        with self.session_factory() as session:
            cancel = session.get(Run, self.run_id)
            if cancel is not None and cancel.cancel_requested:
                raise RunCancelled("cancel requested")

    def event(self, message: str, level: str = "info", **data) -> None:
        with self.session_factory() as session:
            session.add(RunEvent(project_id=self.project_id, run_id=self.run_id, ts=utcnow(), level=level,
                                 stage=self.stage_name or None, message=message[:ERROR_TEXT_LIMIT], data=data))
            session.commit()


class Stage(Protocol):
    name: str          # run.stage while executing
    status: str        # run.status while executing (a lifecycle WORKER_STAGE)

    def execute(self, ctx: RunContext) -> None: ...


@dataclass(frozen=True)
class NoopStage:
    name: str
    status: str

    def execute(self, ctx: RunContext) -> None:
        ctx.check()


@dataclass(frozen=True)
class BlockingStage:
    """Test-only stage: holds the run until the lease is lost or the process dies.
    Used by the integration test that kills a worker and expects a takeover."""

    name: str
    status: str
    tick_seconds: float = 0.1

    def execute(self, ctx: RunContext) -> None:
        while True:
            ctx.lease.check()
            if ctx.lease.stop.is_set():
                raise LeaseLost("worker stopping")
            time.sleep(self.tick_seconds)


def noop_stage_set() -> list[Stage]:
    """M0 scaffold: every worker stage succeeds immediately, so a run moves
    ``created -> ... -> finished`` and exercises leasing, checkpoints and events."""
    return [NoopStage(name=status, status=status) for status in lifecycle.WORKER_STAGES]


def blocking_stage_set() -> list[Stage]:
    return [BlockingStage(name="syncing", status=lifecycle.SYNCING)]


def m1_stage_set() -> list[Stage]:
    """M1 walking skeleton: sync, extract, config check, answer (R0), export; answer
    checks and translation are no-ops until M3/M4."""
    from .answering import AnsweringStage
    from .config_check import ConfigCheckStage
    from .export import ExportStage
    from .extract import ExtractStage
    from .sync import SyncStage
    return [
        SyncStage(), ExtractStage(),
        ConfigCheckStage(),
        AnsweringStage(),
        NoopStage(name="checking", status=lifecycle.CHECKING),
        NoopStage(name="translating", status=lifecycle.TRANSLATING),
        ExportStage(),
    ]


STAGE_SETS: dict[str, Callable[[], list[Stage]]] = {
    "noop": noop_stage_set,
    "block_forever": blocking_stage_set,
    "m1": m1_stage_set,
}


def stage_set_by_name(name: str) -> list[Stage]:
    try:
        return STAGE_SETS[name]()
    except KeyError as exc:
        raise ValueError(f"unknown stage set {name!r}; known: {sorted(STAGE_SETS)}") from exc


class StageRunner:
    def __init__(self, stages: Sequence[Stage], session_factory: sessionmaker) -> None:
        if not stages:
            raise ValueError("at least one stage is required")
        self.stages = list(stages)
        self.session_factory = session_factory

    def _checkpoint(self, ctx: RunContext, **values) -> None:
        with self.session_factory() as session:
            fenced_update(session, ctx.run_id, ctx.lease.worker_id, **values)
            session.commit()

    def _resume_index(self, run: Run) -> int:
        """Index of the stage to (re)start: the stage the run was in, else the first."""
        for index, stage in enumerate(self.stages):
            if run.status == stage.status or run.stage == stage.name:
                return index
        return 0

    def _review_requested(self, ctx: RunContext) -> bool:
        """The run asked to stop before answering so the user can read the questions, and was not held yet."""
        with self.session_factory() as session:
            run = session.get(Run, ctx.run_id)
            progress = (run.progress or {}) if run is not None else {}
            return bool(progress.get(REVIEW_FLAG) and not progress.get(REVIEW_HELD))

    def _held_progress(self, ctx: RunContext) -> dict:
        """The progress of the run with the hold marker; a new dict, so the JSON column sees the change."""
        with self.session_factory() as session:
            run = session.get(Run, ctx.run_id)
            return {**((run.progress or {}) if run is not None else {}), REVIEW_HELD: True}

    def run(self, ctx: RunContext) -> str:
        """Drive the run to a terminal or user-driven state; returns the final status."""
        with self.session_factory() as session:
            run = session.get(Run, ctx.run_id)
            if run is None:
                raise LeaseLost(f"run {ctx.run_id} vanished")
            start = self._resume_index(run)
            started_at = run.started_at or utcnow()
        self._checkpoint(ctx, started_at=started_at)
        try:
            for stage in self.stages[start:]:
                ctx.stage_name = stage.name
                ctx.check()
                with self.session_factory() as session:
                    current = session.get(Run, ctx.run_id)
                    user_pause = current is not None and current.pause_reason == "user"
                if user_pause:
                    # A pause asked while the previous stage ran stays: the run enters this stage and pauses in it, so
                    # Resume continues here. Clearing the flag would lose the pause.
                    self._checkpoint(ctx, status=stage.status, stage=stage.name, error=None)
                    raise RunPaused("user", "paused by the user")
                self._checkpoint(ctx, status=stage.status, stage=stage.name, error=None, pause_reason=None)
                ctx.event(f"stage {stage.name} started")
                began = time.monotonic()
                try:
                    stage.execute(ctx)
                except BudgetExceeded as exc:
                    # A used-up budget or an expired session never fails a run, in any stage: the run
                    # pauses, keeps its stage and finished work, and Resume continues from there.
                    raise RunPaused("cost_limit", str(exc)) from exc
                except CredentialExpired as exc:
                    raise RunPaused("credential_expired", str(exc)) from exc
                except RunWaitsForClarification as waits:
                    ctx.check()     # a cancel asked during the check ends the run, not the wait
                    # Keep run.stage so Continue and the run page know where it stopped; Continue captures a new credential.
                    self._checkpoint(ctx, status=lifecycle.WAITING_CLARIFICATION, stage=stage.name,
                                     worker_credential=None, error=str(waits), pause_reason=None)
                    ctx.event(str(waits), level="warning")
                    final = lifecycle.WAITING_CLARIFICATION
                    break
                except RunWaitsForUser as waits:
                    ctx.check()     # a cancel asked during the stage ends the run, not the wait
                    # Keep run.stage so the run page and Continue know where it stopped; no worker needs the credential
                    # while the user chooses, and Continue captures a new one.
                    self._checkpoint(ctx, status=lifecycle.WAITING_USER, stage=stage.name, worker_credential=None,
                                     error=str(waits), pause_reason=None)
                    ctx.event(str(waits), level="warning")
                    final = lifecycle.WAITING_USER
                    break
                ctx.event(f"stage {stage.name} finished", duration_ms=int((time.monotonic() - began) * 1000))
                if stage.status == lifecycle.CHECKING_CONFIG and self._review_requested(ctx):
                    ctx.check()     # a cancel asked during the check ends the run, not the hold
                    # No worker needs the credential while the user reads the questions; Start answering captures a new
                    # one. The marker keeps the run from holding or asking again after Confirm.
                    self._checkpoint(ctx, status=lifecycle.REVIEW_PENDING, stage=None, worker_credential=None,
                                     progress=self._held_progress(ctx))
                    ctx.event("questions ready for review")
                    final = lifecycle.REVIEW_PENDING
                    break
            else:
                self._checkpoint(ctx, status=lifecycle.FINISHED, stage=None, finished_at=utcnow(),
                                 worker_credential=None)
                ctx.event("run finished")
                final = lifecycle.FINISHED
        except RunCancelled:
            self._checkpoint(ctx, status=lifecycle.CANCELLED, finished_at=utcnow(), worker_credential=None)
            ctx.event("run cancelled", level="warning")
            final = lifecycle.CANCELLED
        except RunPaused as paused:
            # Keep run.stage so Resume re-enters the same stage; drop the credential when it expired.
            values = {"status": lifecycle.PAUSED, "pause_reason": paused.reason,
                      "error": (paused.detail or paused.reason)[:ERROR_TEXT_LIMIT]}
            if paused.reason == "credential_expired":
                values["worker_credential"] = None
            try:
                self._checkpoint(ctx, **values)
                ctx.event(f"run paused: {paused.reason}", level="warning", detail=paused.detail[:ERROR_TEXT_LIMIT])
            except LeaseLost:
                return "lease_lost"
            final = lifecycle.PAUSED
        except LeaseLost:
            # Another worker owns the run now (or we are shutting down). Say nothing to
            # the run row: the new owner's writes must win.
            log.warning("run %s: lease lost in stage %s", ctx.run_id, ctx.stage_name)
            return "lease_lost"
        except Exception as exc:  # pylint: disable=W0703
            message = f"{exc.__class__.__name__}: {exc}"[:ERROR_TEXT_LIMIT]
            log.exception("run %s failed in stage %s", ctx.run_id, ctx.stage_name)
            try:
                self._checkpoint(ctx, status=lifecycle.FAILED, error=message)
                ctx.event("run failed", level="error", error=message)
            except LeaseLost:
                return "lease_lost"
            final = lifecycle.FAILED
        with self.session_factory() as session:
            release(session, ctx.run_id, ctx.lease.worker_id)
        return final
