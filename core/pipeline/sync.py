"""Sync stage (PLAN.md §5.1, M1 minimal): every source of the run has a finished index
before answering starts, and the run records which index it used."""

from __future__ import annotations

from dataclasses import dataclass

from ..db.base import utcnow
from ..db.models import Run, Source, SourceSync
from ..db.scoped import scoped_get, scoped_query, scoped_select
from ..runs import lifecycle
from ..runs.leasing import fenced_update
from ..sources.service import (
    INDEX_OK_STATUSES,
    SOURCE_TYPE_CONFLUENCE,
    SOURCE_TYPE_JIRA,
    SYNC_STATE_INDEXING,
    SourceError,
    SourceService,
)
from .stages import RunContext

SYNC_POLL_SECONDS = 5.0
SYNC_TIMEOUT_SECONDS = 4 * 3600.0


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
        if not source_ids:
            raise SyncFailed("the run has no sources")
        clients = ctx.services.clients(run)
        try:
            service = SourceService(clients.platform)
            for source_id in source_ids:
                # A source in the snapshot is done, also after an interruption. The steps repeat when ``_save`` refuses
                # a source that a sync took after it was read.
                while str(source_id) not in snapshot:
                    ctx.check()
                    with ctx.session_factory() as session:
                        source = scoped_get(session, Source, ctx.project_id, source_id)
                        if source is None or source.is_deleted or not source.enabled:
                            raise SyncFailed(f"source {source_id} is missing or disabled")
                        name = source.name
                        running = scoped_query(session, SourceSync, ctx.project_id, SourceSync.source_id == source.id,
                                               SourceSync.status.in_(("running", "finalising"))).first()
                        if running is None:
                            # A Confluence or Jira sync removes the index after its listing, so a source still marked as
                            # indexing is not reused: start_sync refuses a live lock and takes over an expired one.
                            listing = (source.type in (SOURCE_TYPE_CONFLUENCE, SOURCE_TYPE_JIRA)
                                       and source.sync_state == SYNC_STATE_INDEXING)
                            if source.last_sync_at is not None and source.status in ("ok", "partial") and not listing:
                                if self._save(ctx, snapshot, source_id, "up_to_date"):
                                    ctx.event(f"{name}: index is up to date, reusing it",
                                              sync_id=snapshot[str(source_id)]["sync_id"])
                                continue
                            try:
                                outcome = service.start_sync(session, ctx.project_id, source, trigger="run",
                                                             run_id=ctx.run_id)
                            except SourceError as exc:
                                session.rollback()
                                raise SyncFailed(f"{name}: {exc}") from exc
                            session.commit()
                            ctx.event(f"{name}: {outcome.message} ({outcome.decision})", sync_id=outcome.sync_id)
                        else:
                            ctx.event(f"{name}: waiting for the sync already running", sync_id=running.id)
                    outcome = service.wait_for_sync(ctx.session_factory, ctx.project_id, source_id,
                                                    poll_seconds=self.poll_seconds,
                                                    timeout_seconds=SYNC_TIMEOUT_SECONDS,
                                                    sleep=self.sleep, check=ctx.check)
                    if outcome.status == "timed_out":
                        raise SyncFailed(f"{name}: {outcome.message}")
                    if outcome.status != "finished":
                        raise SyncFailed(f"{name}: sync failed: {outcome.message}")
                    ctx.event(f"{name}: {outcome.message}", sync_id=outcome.sync_id)
                    self._save(ctx, snapshot, source_id, outcome.decision)
        finally:
            clients.close()

    def _save(self, ctx: RunContext, snapshot: dict, source_id: int, decision: str) -> bool:
        """Add the source to the run's snapshot, in ``snapshot`` and in the run row.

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
            fenced_update(session, ctx.run_id, ctx.lease.worker_id, sources_snapshot={**snapshot, **added})
            session.commit()
        snapshot.update(added)
        return True


def _entry(source: Source, decision: str) -> dict:
    report = source.last_sync_report or {}
    return {
        "name": source.name, "toolkit_id": source.toolkit_id, "index_name": source.index_name,
        "sync_id": report.get("sync_id"), "item_count": source.item_count, "decision": decision,
        "synced_at": (source.last_sync_at or utcnow()).isoformat(), "role": source.role,
    }
