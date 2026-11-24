"""Build an export for a run, upload it to the run bucket and record it (shared by the
export stage and the ``POST /runs/{id}/exports`` route, so partial exports of running,
paused and cancelled runs use the same code as the final one)."""

from __future__ import annotations

import datetime as dt
from typing import NamedTuple

from sqlalchemy.orm import Session

from ..db.base import utcnow
from ..db.models import Run, RunAnswer, RunExport, RunQuestion
from ..db.scoped import new_scoped, scoped_query
from ..pipeline.runtime import runs_bucket
from ..runs import lifecycle
from .xlsx import build_export, export_filename

EXPORT_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def export_key(run_id: int, filename: str) -> str:
    return f"runs/{run_id}/export/{filename}"


class BuiltWorkbook(NamedTuple):
    data: bytes
    filename: str
    partial: bool
    built_at: dt.datetime
    row_count: int


def build_workbook(session: Session, project_id: int, run: Run) -> BuiltWorkbook:
    """Build the Excel file of the run as it stands now, in memory. Writes nothing."""
    questions = scoped_query(session, RunQuestion, project_id, RunQuestion.run_id == run.id
                             ).order_by(RunQuestion.ordinal).all()
    answers = scoped_query(session, RunAnswer, project_id, RunAnswer.run_id == run.id, RunAnswer.is_final.is_(True)).all()
    by_question = {a.run_question_id: a for a in answers}
    partial = run.status != lifecycle.FINISHED and run.status != lifecycle.EXPORTING
    now = utcnow()
    data = build_export(run, questions, by_question, sources=run.sources_snapshot or {}, exported_at=now, partial=partial)
    return BuiltWorkbook(data, export_filename(run, now, partial), partial, now, len(questions))


def create_export(session: Session, platform, project_id: int, run: Run) -> RunExport:
    """Build, upload and record one export. Caller commits."""
    built = build_workbook(session, project_id, run)
    now, partial, filename, data = built.built_at, built.partial, built.filename, built.data
    bucket = runs_bucket(project_id)
    platform.ensure_bucket(project_id, bucket)
    platform.upload_artifact(project_id, bucket, export_key(run.id, filename), data, EXPORT_CONTENT_TYPE, overwrite=True)
    export = new_scoped(RunExport, project_id, run_id=run.id, kind="partial" if partial else "full",
                        artifact_key=export_key(run.id, filename), created_at=now,
                        row_count=built.row_count)
    session.add(export)
    session.flush()
    return export


def export_to_dict(export: RunExport) -> dict:
    return {"id": export.id, "kind": export.kind, "created_at": export.created_at.isoformat(),
            "row_count": export.row_count, "filename": export.artifact_key.rsplit("/", 1)[-1]}
