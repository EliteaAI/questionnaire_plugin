"""Claim, heartbeat and release of runs (PLAN.md §4 and §4.1).

* ``claim_run`` picks the oldest claimable run whose lease is free or expired with
  ``FOR UPDATE SKIP LOCKED``, so concurrent workers never claim the same row.
* The installation ceiling counts live leases; on PostgreSQL the whole claim runs
  under a transaction-scoped advisory lock so the count is exact across workers.
* Every later write by the worker is fenced with ``lease_owner = :worker`` (see
  ``fenced_update``): a worker whose lease was taken over cannot overwrite the new
  owner's progress.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Callable

from sqlalchemy import and_, func, select, text, update
from sqlalchemy.orm import Session, aliased

from ..db.base import as_utc, utcnow
from ..db.models import Run
from . import lifecycle

# Any constant; distinct from other advisory locks the installation might use.
CLAIM_ADVISORY_LOCK_KEY = 7351_0001

Clock = Callable[[], dt.datetime]


class LeaseLost(RuntimeError):
    """The worker no longer owns the run's lease; stop touching the run."""


def _advisory_lock(session: Session) -> None:
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": CLAIM_ADVISORY_LOCK_KEY})


def count_leased(session: Session, now: dt.datetime) -> int:
    return int(session.execute(
        select(func.count()).select_from(Run).where(
            Run.status.in_(lifecycle.CLAIMABLE), Run.lease_until.is_not(None), Run.lease_until > now,
        )
    ).scalar_one())


def _waiting(now: dt.datetime, run: Any = Run) -> tuple[Any, ...]:
    """Filter of a run that a worker may claim now; shared by the claim and the queue
    position so the two cannot drift. A lease is live while ``lease_until > now`` (the
    same test as ``count_leased`` and ``heartbeat``), so a lease that ends exactly at
    ``now`` is free: every query splits the runs at the same instant."""
    return (
        run.status.in_(lifecycle.CLAIMABLE),
        run.cancel_requested.is_(False),
        (run.lease_until.is_(None)) | (run.lease_until <= now),
    )


def _claim_order(run: Any = Run) -> Any:
    """Moment a run joined the line. ``queued_at`` is set when the run becomes queued;
    runs that never were queued (and rows from before the column) use ``created_at``."""
    return func.coalesce(run.queued_at, run.created_at)


def _is_waiting(run: Run, now: dt.datetime) -> bool:
    """Python twin of ``_waiting`` for one loaded row."""
    if run.status not in lifecycle.CLAIMABLE or run.cancel_requested:
        return False
    return run.lease_until is None or as_utc(run.lease_until) <= now


def queue_positions(session: Session, runs: list[Run], now: dt.datetime) -> dict[int, int]:
    """Place in the claim order (1 = next) of each run in ``runs`` that is waiting for a
    worker, in one query for the whole list. A run that is not waiting has no entry.

    The count has no project filter on purpose: ``installation_max_runs`` is a limit of the
    whole installation, so runs of every project stand in the same line."""
    now = as_utc(now)
    ids = [run.id for run in runs if _is_waiting(run, now)]
    if not ids:
        return {}
    ahead = aliased(Run)
    stmt = (
        select(Run.id, func.count(ahead.id))
        .select_from(Run)
        .outerjoin(ahead, and_(
            *_waiting(now, ahead),
            (_claim_order(ahead) < _claim_order())
            | ((_claim_order(ahead) == _claim_order()) & (ahead.id < Run.id)),
        ))
        .where(Run.id.in_(ids))
        .group_by(Run.id)
    )
    return {int(run_id): int(count) + 1 for run_id, count in session.execute(stmt)}


def queue_position(session: Session, run: Run, now: dt.datetime) -> int | None:
    """Place of ``run`` in the claim order, or ``None`` when it is not waiting for a worker.
    A resumed run in a worker stage waits in the same line as a queued one."""
    return queue_positions(session, [run], now).get(run.id)


def cancel_if_unleased(session: Session, run_id: int, now: dt.datetime) -> bool:
    """Cancel a queued run that no worker has leased, at once. The test and the write are one
    UPDATE, so a worker that claims the run first wins and the caller falls back to a cancel
    request. Does not commit."""
    result = session.execute(
        update(Run)
        .where(Run.id == run_id, Run.status == lifecycle.QUEUED, Run.lease_until.is_(None))
        .values(status=lifecycle.CANCELLED, finished_at=now, worker_credential=None, updated_at=now)
    )
    return bool(result.rowcount)


def claim_run(session: Session, worker_id: str, *, lease_seconds: int, installation_max_runs: int,
              clock: Clock = utcnow) -> Run | None:
    """Lease one run for ``worker_id`` and commit; ``None`` when nothing is claimable or
    the installation ceiling is reached. The caller must not hold an open transaction."""
    now = clock()
    _advisory_lock(session)
    finalise_orphaned_cancels(session, now)
    if count_leased(session, now) >= installation_max_runs:
        session.commit()   # end the (read-only) transaction without expiring loaded rows
        return None
    stmt = (
        select(Run)
        .where(*_waiting(now))
        .order_by(_claim_order(), Run.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    run = session.execute(stmt).scalar_one_or_none()
    if run is None:
        session.commit()
        return None
    run.lease_owner = worker_id
    run.lease_until = now + dt.timedelta(seconds=lease_seconds)
    run.attempt = (run.attempt or 0) + 1
    if run.status == lifecycle.CREATED:
        run.status = lifecycle.QUEUED
        run.queued_at = run.queued_at or now
    session.commit()
    return run


def finalise_orphaned_cancels(session: Session, now: dt.datetime) -> int:
    """A cancel requested while a worker held the run is honoured by that worker at its next
    checkpoint. If the worker died first, nobody owns the run any more and the claim query
    skips it, so it would stay in its stage forever: finish it here as cancelled (finished
    answers are kept, the stored credential is dropped). Does not commit."""
    result = session.execute(
        update(Run)
        .where(Run.cancel_requested.is_(True), Run.status.in_(lifecycle.CLAIMABLE),
               (Run.lease_until.is_(None)) | (Run.lease_until <= now))
        .values(status=lifecycle.CANCELLED, finished_at=now, lease_owner=None, lease_until=None,
                worker_credential=None, updated_at=now)
    )
    return int(result.rowcount or 0)


def heartbeat(session: Session, worker_id: str, run_ids: list[int], *, lease_seconds: int,
              clock: Clock = utcnow) -> set[int]:
    """Extend the leases this worker still owns; returns the ids that were extended.
    An id missing from the result means the lease was lost (taken over or finished)."""
    if not run_ids:
        return set()
    now = clock()
    result = session.execute(
        update(Run)
        .where(Run.id.in_(run_ids), Run.lease_owner == worker_id, Run.lease_until > now)
        .values(lease_until=now + dt.timedelta(seconds=lease_seconds))
        .returning(Run.id)
    )
    kept = {int(row[0]) for row in result}
    session.commit()
    return kept


def fenced_update(session: Session, run_id: int, worker_id: str, **values: Any) -> None:
    """``UPDATE run SET ... WHERE id = :id AND lease_owner = :worker``; raises
    ``LeaseLost`` when the row is no longer ours. Does not commit."""
    values.setdefault("updated_at", utcnow())
    result = session.execute(
        update(Run).where(Run.id == run_id, Run.lease_owner == worker_id).values(**values)
    )
    if result.rowcount != 1:
        raise LeaseLost(f"run {run_id} is not leased by {worker_id}")


def release(session: Session, run_id: int, worker_id: str) -> None:
    """Drop the lease (terminal or user-driven state reached). Commits."""
    session.execute(
        update(Run).where(Run.id == run_id, Run.lease_owner == worker_id)
        .values(lease_owner=None, lease_until=None)
    )
    session.commit()
