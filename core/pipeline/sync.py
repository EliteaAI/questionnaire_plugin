"""Sync stage (PLAN.md §5.1): every source of the run is checked for changes at the start, so the run
answers from an index that matches the source, and the run records which index it used."""

from __future__ import annotations

import time
from dataclasses import dataclass

from ..db.base import utcnow
from ..db.models import Run, Source, SourceSync
from ..db.scoped import scoped_get, scoped_query, scoped_select
from ..runs import lifecycle
from ..runs.leasing import fenced_update
from ..runs.serialize import MAX_SOURCES_PER_RUN
from ..sources.service import (
    DECISION_CHECK_FAILED,
    DECISION_IN_USE,
    DECISION_TOOLKIT_INDEX,
    DECISION_UP_TO_DATE,
    INDEX_OK_STATUSES,
    SOURCE_TYPE_CONFLUENCE,
    SOURCE_TYPE_JIRA,
    SOURCE_TYPE_SHAREPOINT,
    SYNC_STATE_ERROR,
    SYNC_STATE_INDEXING,
    ChangeCheckFailed,
    SourceError,
    SourceInUse,
    SourceService,
    SyncOutcome,
    SyncRunning,
    is_syncing,
)
from .stages import RunContext

SYNC_POLL_SECONDS = 5.0
SYNC_TIMEOUT_SECONDS = 4 * 3600.0
DEFAULT_PARALLEL_SOURCES = 3

# A run that kept the index of an earlier sync because it could not check or take the source.
REUSED_DECISIONS = (DECISION_IN_USE, DECISION_CHECK_FAILED)
# Decisions that mean the run indexed nothing.
UNCHANGED_DECISIONS = (DECISION_UP_TO_DATE, DECISION_TOOLKIT_INDEX)

SAVED, RUNNING, WAIT = "saved", "running", "wait"


class SyncFailed(RuntimeError):
    """A source could not be synced; the run fails with this readable reason (M1: no
    "continue with last good index" choice yet, that is the M3 waiting_user flow)."""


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
                    if outcome.status == "running" and time.monotonic() - running[source_id] > SYNC_TIMEOUT_SECONDS:
                        outcome = service.time_out_sync(ctx.session_factory, ctx.project_id, source_id, outcome,
                                                        timeout_seconds=SYNC_TIMEOUT_SECONDS)
                    if outcome.status == "running":
                        continue
                    del running[source_id]
                    if not self._end(ctx, snapshot, source_id, names[source_id], outcome):
                        todo.append(source_id)
                if todo or running:
                    (self.sleep or time.sleep)(self.poll_seconds)
        finally:
            clients.close()
        self._say_when_unchanged(ctx, snapshot, source_ids)

    def _begin(self, ctx: RunContext, service: SourceService, snapshot: dict, source_id: int, names: dict[int, str],
               told: set[int]) -> str:
        """Check the source and start its sync. Returns SAVED when the snapshot has the source now, RUNNING when a sync
        of it is open, and WAIT when another sync lists it or ``_save`` refused it."""
        with ctx.session_factory() as session:
            source = scoped_get(session, Source, ctx.project_id, source_id)
            if source is None or source.is_deleted or not source.enabled:
                raise SyncFailed(f"source {source_id} is missing or disabled")
            name = names[source_id] = source.name
            if source_id in told and source.sync_state == SYNC_STATE_ERROR:
                # A failed listing leaves no sync row, only this state. The run does not repeat it.
                raise SyncFailed(f"{name}: sync failed: {source.error}")
            open_sync = scoped_query(session, SourceSync, ctx.project_id, SourceSync.source_id == source.id,
                                     SourceSync.status.in_(("running", "finalising"))).first()
            if open_sync is not None:
                ctx.event(f"{name}: waiting for the sync already running", sync_id=open_sync.id)
                return RUNNING
            try:
                outcome = service.start_sync(session, ctx.project_id, source, trigger="run", run_id=ctx.run_id)
            except SourceError as exc:
                session.rollback()
                return self._after_refusal(ctx, snapshot, source, name, exc, told)
            session.commit()
        ctx.event(f"{name}: {outcome.message} ({outcome.decision})", sync_id=outcome.sync_id)
        if outcome.status == "running":
            return RUNNING
        return SAVED if self._save(ctx, snapshot, source_id, outcome.decision, False) else WAIT

    def _after_refusal(self, ctx: RunContext, snapshot: dict, source: Source, name: str, exc: SourceError,
                       told: set[int]) -> str:
        """The sync did not start. A source whose earlier index still answers is reused, with the reason in its
        decision; a Confluence or Jira source that another sync lists is waited for; any other refusal fails the run."""
        listed_type = source.type in (SOURCE_TYPE_CONFLUENCE, SOURCE_TYPE_JIRA)
        # A listing claim is not renewed: that wait ends at its expiry at the latest.
        listing_elsewhere = listed_type and is_syncing(source)
        if isinstance(exc, ChangeCheckFailed):
            decision = DECISION_CHECK_FAILED
        elif isinstance(exc, SourceInUse) or (isinstance(exc, SyncRunning) and source.type == SOURCE_TYPE_SHAREPOINT
                                              and is_syncing(source)):
            decision = DECISION_IN_USE
        else:
            decision = None
        usable = source.last_sync_at is not None and source.status in INDEX_OK_STATUSES
        if decision and usable and not listing_elsewhere:
            # The run page shows this line; the cause stays in the event data.
            reason = ("change check failed" if decision == DECISION_CHECK_FAILED
                      else "another run is using the source")
            ctx.event(f"{name}: {reason}, last index used", level="warning", decision=decision, detail=str(exc))
            return SAVED if self._save(ctx, snapshot, source.id, decision, True) else WAIT
        if not listing_elsewhere:
            raise SyncFailed(f"{name}: {exc}") from exc
        if source.id not in told:
            ctx.event(f"{name}: waiting for the sync already running")
            told.add(source.id)
        return WAIT

    def _end(self, ctx: RunContext, snapshot: dict, source_id: int, name: str, outcome: SyncOutcome) -> bool:
        """Record the end of the sync the run waited for. False: the source goes back to the queue."""
        if outcome.status == "timed_out":
            raise SyncFailed(f"{name}: {outcome.message}")
        if outcome.status != "finished":
            raise SyncFailed(f"{name}: sync failed: {outcome.message}")
        ctx.event(f"{name}: {outcome.message}", sync_id=outcome.sync_id)
        if self._save(ctx, snapshot, source_id, outcome.decision, False):
            return True
        # The Sources list poll can record the end of a sync first, and the wait then reads "already synced". The
        # newest row is the awaited sync or a later one: a failed one is not repeated.
        with ctx.session_factory() as session:
            rows = scoped_query(session, SourceSync, ctx.project_id, SourceSync.source_id == source_id)
            newest = rows.order_by(SourceSync.id.desc()).first()
            if newest is not None and newest.status == "failed":
                raise SyncFailed(f"{name}: sync failed: {newest.report['error']}")
        return False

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
