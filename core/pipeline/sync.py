"""Sync stage (PLAN.md §5.1): every source of the run is checked for changes at the start, so the run
answers from an index that matches the source, and the run records which index it used."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from ..db.base import utcnow
from ..db.models import Run, Source, SourceSync
from ..db.scoped import scoped_get, scoped_query, scoped_select
from ..platform.errors import PlatformError
from ..runs import lifecycle
from ..runs.leasing import fenced_update
from ..runs.serialize import MAX_SOURCES_PER_RUN, UNCHANGED_DECISIONS
from ..sources.service import (
    DECISION_ADD_ONLY,
    DECISION_CHECK_FAILED,
    DECISION_IN_USE,
    DECISION_SYNC_FAILED,
    INDEX_OK_STATUSES,
    SIGN_IN_HINT,
    SOURCE_TYPE_CONFLUENCE,
    SOURCE_TYPE_JIRA,
    SYNC_STATE_ERROR,
    SYNC_STATE_INDEXING,
    ChangeCheckFailed,
    SourceError,
    SourceInUse,
    SourceService,
    SyncOutcome,
    SyncRunning,
    is_check_trouble,
    is_syncing,
)
from .stages import RunContext, RunWaitsForUser

log = logging.getLogger(__name__)

SYNC_POLL_SECONDS = 5.0
SYNC_TIMEOUT_SECONDS = 4 * 3600.0
DEFAULT_PARALLEL_SOURCES = 3

# Entries that hold no change of their own: the run kept the index of an earlier sync, or the sync failed.
REUSED_DECISIONS = (DECISION_IN_USE, DECISION_CHECK_FAILED, DECISION_SYNC_FAILED)
SAVED, RUNNING, WAIT = "saved", "running", "wait"

# The only failure text a run, its events and the API carry: the platform and the source texts stay on the Sources page
# and in the log.
CODE_UNAVAILABLE, CODE_SIGN_IN, CODE_TIMED_OUT, CODE_IN_USE, CODE_FAILED = (
    "source_unavailable", "needs_sign_in", "timed_out", "in_use", "sync_failed")
FAILURE_TEXTS = {
    CODE_UNAVAILABLE: "The source was deleted or turned off.",
    CODE_SIGN_IN: "The source needs a new sign-in to its credential in ELITEA.",
    CODE_TIMED_OUT: "The sync took longer than 4 hours and was stopped.",
    CODE_IN_USE: "Another run is using this source, and it has no index to use.",
    CODE_FAILED: "The sync of this source failed. The Sources page shows the details.",
}


class SyncFailed(RuntimeError):
    """The sync stage cannot start: the run has no sources. A source that fails to sync is not an error of the stage:
    it is saved as ``sync_failed`` and the user chooses (``RunWaitsForUser``)."""


def _code_of(text: object) -> str:
    """The failure code of a stored sync error: only the sign-in hint has a code of its own."""
    return CODE_SIGN_IN if text == SIGN_IN_HINT else CODE_FAILED


def _reusable(source: Source, *, after_sync_row: bool, sync_decision: str | None) -> bool:
    """Whether the old index of a source that failed to sync still answers.

    With no sync row of this run (the claim, the listing or the check failed) the status says so after the claim was
    freed. After a failed sync row the status is ``error`` whatever the index is, so the decision decides: only an
    ``add_only`` sync leaves the old index in place, a clean rebuild removes it first.
    """
    if source.last_sync_at is None:
        return False
    if after_sync_row:
        return sync_decision == DECISION_ADD_ONLY
    return source.status in INDEX_OK_STATUSES


@dataclass
class SyncStage:
    name: str = "syncing"
    status: str = lifecycle.SYNCING
    poll_seconds: float = SYNC_POLL_SECONDS
    sleep: object = None

    def execute(self, ctx: RunContext) -> None:
        with ctx.session_factory() as session:
            run = session.get(Run, ctx.run_id)
            source_ids = [int(s) for s in (run.source_ids or [])]
            snapshot = dict(run.sources_snapshot or {})
            settings = ctx.services.settings(session, ctx.project_id)
        if not source_ids:
            raise SyncFailed("the run has no sources")
        parallel = max(1, min(int(settings.get("sync.parallel_sources", DEFAULT_PARALLEL_SOURCES)),
                              MAX_SOURCES_PER_RUN))
        clients = ctx.services.clients(run)
        try:
            service = SourceService(clients.platform)
            # A source in the snapshot is done, also after an interruption. A source stays in ``todo`` while another
            # sync lists it, while the slots are full, and when ``_save`` refuses it because a sync took it after it
            # was read.
            todo = [source_id for source_id in dict.fromkeys(source_ids) if str(source_id) not in snapshot]
            running: dict[int, float] = {}   # source id -> the time its sync began, for the timeout
            names: dict[int, str] = {}
            told: set[int] = set()   # a wait for a listing is logged once, not on every poll
            while todo or running:
                ctx.check()
                for source_id in list(todo):
                    if len(running) >= parallel:
                        break
                    state = self._begin(ctx, service, snapshot, source_id, names, told)
                    if state != WAIT:
                        todo.remove(source_id)
                    if state == RUNNING:
                        running[source_id] = time.monotonic()
                for source_id in list(running):
                    outcome = service.poll_sync(ctx.session_factory, ctx.project_id, source_id)
                    too_long = outcome.status == "running" and time.monotonic() - running[source_id] > SYNC_TIMEOUT_SECONDS
                    if too_long:
                        outcome = service.time_out_sync(ctx.session_factory, ctx.project_id, source_id, outcome,
                                                        timeout_seconds=SYNC_TIMEOUT_SECONDS)
                    if outcome.status == "running":
                        continue
                    del running[source_id]
                    if not self._end(ctx, snapshot, source_id, names[source_id], outcome, timed_out=too_long):
                        todo.append(source_id)
                if todo or running:
                    (self.sleep or time.sleep)(self.poll_seconds)
        finally:
            clients.close()
        wanted = list(dict.fromkeys(source_ids))
        failed = [source_id for source_id in wanted if snapshot[str(source_id)]["decision"] == DECISION_SYNC_FAILED]
        if failed:
            # The sources that did sync keep their result; the user decides about the others.
            raise RunWaitsForUser(len(failed), len(wanted))
        self._say_when_unchanged(ctx, snapshot, source_ids)

    def _begin(self, ctx: RunContext, service: SourceService, snapshot: dict, source_id: int, names: dict[int, str],
               told: set[int]) -> str:
        """Check the source and start its sync. Returns SAVED when the snapshot has the source now (a failure too),
        RUNNING when a sync of it is open, and WAIT when another sync lists it or ``_save`` refused it."""
        with ctx.session_factory() as session:
            source = scoped_get(session, Source, ctx.project_id, source_id)
            if source is None or source.is_deleted or not source.enabled:
                name = names[source_id] = source.name if source is not None else f"Source {source_id}"
                return self._fail_source(ctx, snapshot, source_id, name, CODE_UNAVAILABLE)
            name = names[source_id] = source.name
            if source_id in told and source.sync_state == SYNC_STATE_ERROR:
                # A failed listing leaves no sync row, only this state. The run does not repeat it.
                return self._fail_source(ctx, snapshot, source_id, name, _code_of(source.error))
            open_sync = scoped_query(session, SourceSync, ctx.project_id, SourceSync.source_id == source.id,
                                     SourceSync.status.in_(("running", "finalising"))).first()
            if open_sync is not None:
                ctx.event(f"{name}: waiting for the sync already running", sync_id=open_sync.id)
                return RUNNING
            try:
                run = scoped_get(session, Run, ctx.project_id, ctx.run_id)
                # The run's sealed session goes with the sync, for the map refresh the sync may ask for.
                outcome = service.start_sync(session, ctx.project_id, source, trigger="run", run_id=ctx.run_id,
                                             map_credential=run.worker_credential)
            except (SourceError, PlatformError) as exc:
                # An expired credential or a used-up budget is no failure of the source: it pauses the run.
                if not isinstance(exc, SourceError) and not is_check_trouble(exc):
                    raise
                session.rollback()
                return self._after_refusal(ctx, snapshot, source, name, exc, told)
            session.commit()
        ctx.event(f"{name}: {outcome.message} ({outcome.decision})", sync_id=outcome.sync_id)
        if outcome.status == "running":
            return RUNNING
        return SAVED if self._save(ctx, snapshot, source_id, outcome.decision, False) else WAIT

    def _after_refusal(self, ctx: RunContext, snapshot: dict, source: Source, name: str, exc: Exception,
                       told: set[int]) -> str:
        """The sync did not start. Another sync of the source (a claim of any type) is waited for; a source whose
        earlier index still answers is reused, with the reason in its decision; any other refusal is saved as a failed
        source, and the run asks the user at the end of the stage."""
        listing_elsewhere = source.type in (SOURCE_TYPE_CONFLUENCE, SOURCE_TYPE_JIRA) and is_syncing(source)
        # A claim is not renewed: that wait ends at its expiry at the latest, or at the end of the sync it guards.
        if (isinstance(exc, SyncRunning) and not isinstance(exc, SourceInUse)) or listing_elsewhere:
            if source.id not in told:
                ctx.event(f"{name}: waiting for the sync already running")
                told.add(source.id)
            return WAIT
        if isinstance(exc, ChangeCheckFailed):
            decision = DECISION_CHECK_FAILED
        elif isinstance(exc, SourceInUse):
            decision = DECISION_IN_USE
        else:
            decision = None
        usable = source.last_sync_at is not None and source.status in INDEX_OK_STATUSES
        if decision and usable:
            # The run page shows this line; the cause stays in the log, not in the event.
            reason = ("change check failed" if decision == DECISION_CHECK_FAILED
                      else "another run is using the source")
            ctx.event(f"{name}: {reason}, last index used", level="warning", decision=decision)
            return SAVED if self._save(ctx, snapshot, source.id, decision, True) else WAIT
        if isinstance(exc, SourceInUse):
            code = CODE_IN_USE
        else:
            code = _code_of(str(exc)) if isinstance(exc, SourceError) else CODE_FAILED
        log.warning("source %s: sync of the run refused: %s", source.id, type(exc).__name__)
        return self._fail_source(ctx, snapshot, source.id, name, code)

    def _end(self, ctx: RunContext, snapshot: dict, source_id: int, name: str, outcome: SyncOutcome, *,
             timed_out: bool = False) -> bool:
        """Record the end of the sync the run waited for; ``timed_out`` is set when the run gave up waiting.
        False: the source goes back to the queue."""
        if outcome.status != "finished":
            log.warning("source %s: sync ended as %s: %s", source_id, outcome.status, outcome.message)
            code = CODE_TIMED_OUT if timed_out else CODE_FAILED
            self._fail_source(ctx, snapshot, source_id, name, code, sync_decision=outcome.decision, after_sync_row=True)
            return True
        ctx.event(f"{name}: {outcome.message}", sync_id=outcome.sync_id)
        if self._save(ctx, snapshot, source_id, outcome.decision, False):
            return True
        # The Sources list poll can record the end of a sync first, and the wait then reads "already synced". The
        # newest row is the awaited sync or a later one: a failed one is not repeated.
        with ctx.session_factory() as session:
            rows = scoped_query(session, SourceSync, ctx.project_id, SourceSync.source_id == source_id)
            newest = rows.order_by(SourceSync.id.desc()).first()
            if newest is not None and newest.status == "failed":
                log.warning("source %s: sync %s failed: %s", source_id, newest.id, (newest.report or {}).get("error"))
                self._fail_source(ctx, snapshot, source_id, name, CODE_FAILED, sync_decision=newest.decision,
                                  after_sync_row=True)
                return True
        return False

    def _fail_source(self, ctx: RunContext, snapshot: dict, source_id: int, name: str, code: str, *,
                     sync_decision: str | None = None, after_sync_row: bool = False) -> str:
        """Save the source as ``sync_failed`` with the fixed text of ``code`` and say so on the run page."""
        self._save_failed(ctx, snapshot, source_id, code, sync_decision=sync_decision, after_sync_row=after_sync_row)
        ctx.event(f"{name}: {FAILURE_TEXTS[code]}", level="warning", decision=DECISION_SYNC_FAILED, error_code=code)
        return SAVED

    @staticmethod
    def _say_when_unchanged(ctx: RunContext, snapshot: dict, source_ids: list[int]) -> None:
        if all(snapshot[str(source_id)]["decision"] in UNCHANGED_DECISIONS for source_id in source_ids):
            ctx.event("Sources up to date")

    def _save(self, ctx: RunContext, snapshot: dict, source_id: int, decision: str, stale: bool) -> bool:
        """Add the source to the run's snapshot, in ``snapshot`` and in the run row. ``stale`` marks the run: it
        answers from an index that was not checked against the source.

        Returns False, with nothing written, for a Confluence or Jira source that is marked as indexing or has no
        usable index. The source row stays locked from this check to the commit, so a sync claims the source either
        before the check or after the run holds it.
        """
        with ctx.session_factory() as session:
            source = session.execute(scoped_select(Source, ctx.project_id, Source.id == source_id)
                                     .with_for_update()).scalar_one()
            if source.type in (SOURCE_TYPE_CONFLUENCE, SOURCE_TYPE_JIRA) and (
                    source.sync_state == SYNC_STATE_INDEXING or source.status not in INDEX_OK_STATUSES):
                return False
            added = {str(source_id): _entry(source, decision)}
            marks = {"stale_sources": True} if stale else {}
            fenced_update(session, ctx.run_id, ctx.lease.worker_id, sources_snapshot={**snapshot, **added}, **marks)
            session.commit()
        snapshot.update(added)
        return True

    def _save_failed(self, ctx: RunContext, snapshot: dict, source_id: int, code: str, *, sync_decision: str | None,
                     after_sync_row: bool) -> None:
        """Add the source to the snapshot as ``sync_failed``. No index check: a failed source has status ``error``,
        which ``_save`` refuses for Confluence and Jira. The entry keeps the last good sync of the source."""
        with ctx.session_factory() as session:
            source = session.execute(scoped_select(Source, ctx.project_id, Source.id == source_id)
                                     .with_for_update()).scalar_one_or_none()
            if source is None:
                entry = {"name": f"Source {source_id}", "toolkit_id": None, "index_name": None, "sync_id": None,
                         "item_count": 0, "decision": DECISION_SYNC_FAILED, "synced_at": utcnow().isoformat(),
                         "role": None, "added": 0, "changed": 0, "removed": 0, "index_updated_at": None}
                reusable = False
            else:
                entry = _entry(source, DECISION_SYNC_FAILED)
                reusable = code != CODE_UNAVAILABLE and _reusable(source, after_sync_row=after_sync_row,
                                                                  sync_decision=sync_decision)
            added = {str(source_id): {**entry, "error_code": code, "error": FAILURE_TEXTS[code], "reusable": reusable}}
            fenced_update(session, ctx.run_id, ctx.lease.worker_id, sources_snapshot={**snapshot, **added})
            session.commit()
        snapshot.update(added)


def _entry(source: Source, decision: str) -> dict:
    report = source.last_sync_report or {}
    # A reused index has no change of its own: the counts of the earlier sync must not read as news of this run.
    changes = {key: 0 if decision in REUSED_DECISIONS else int(report.get(key) or 0)
               for key in ("added", "changed", "removed")}
    return {
        "name": source.name, "toolkit_id": source.toolkit_id, "index_name": source.index_name,
        "sync_id": report.get("sync_id"), "item_count": source.item_count, "decision": decision,
        "synced_at": (source.last_sync_at or utcnow()).isoformat(), "role": source.role, **changes,
        "index_updated_at": report.get("index_updated_at"),
    }
