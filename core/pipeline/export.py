"""Export stage (PLAN.md §5.8): the final Excel of a finished run."""

from __future__ import annotations

from dataclasses import dataclass

from ..db.models import Run
from ..export.service import create_export
from ..runs import lifecycle
from .stages import RunContext


@dataclass
class ExportStage:
    name: str = "exporting"
    status: str = lifecycle.EXPORTING

    def execute(self, ctx: RunContext) -> None:
        with ctx.session_factory() as session:
            run = session.get(Run, ctx.run_id)
            clients = ctx.services.clients(run)
            try:
                export = create_export(session, clients.platform, ctx.project_id, run)
                session.commit()
            finally:
                clients.close()
        ctx.event(f"Excel export created: {export.artifact_key.rsplit('/', 1)[-1]}", export_id=export.id,
                  rows=export.row_count)
