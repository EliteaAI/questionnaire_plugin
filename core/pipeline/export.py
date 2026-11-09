"""Export stage (PLAN.md §5.8): the final Excel of a finished run.

Fenced like every other worker write: the stage checks the lease and cancellation first,
then takes a fenced (lease-owner) update on the run row in the same transaction that
uploads the file and records the RunExport, so a worker that lost its lease writes
nothing; on PostgreSQL the row lock also keeps a new owner out until this commit.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..db.base import utcnow
from ..db.models import Run
from ..export.service import create_export
from ..runs import lifecycle
from ..runs.leasing import fenced_update
from .stages import RunContext


@dataclass
class ExportStage:
    name: str = "exporting"
    status: str = lifecycle.EXPORTING

    def execute(self, ctx: RunContext) -> None:
        ctx.check()
        with ctx.session_factory() as session:
            fenced_update(session, ctx.run_id, ctx.lease.worker_id, updated_at=utcnow())   # raises LeaseLost
            run = session.get(Run, ctx.run_id)
            clients = ctx.services.clients(run)
            try:
                export = create_export(session, clients.platform, ctx.project_id, run)
                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                clients.close()
        ctx.event(f"Excel export created: {export.artifact_key.rsplit('/', 1)[-1]}", export_id=export.id,
                  rows=export.row_count)
