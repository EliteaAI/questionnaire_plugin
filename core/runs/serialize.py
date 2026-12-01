"""JSON views of runs for the API (pure functions, no Flask)."""

from __future__ import annotations

import datetime as dt
from typing import Any

from ..contexts.service import MAX_CONTEXT_CHARS
from ..db.models import Run

MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 50
MAX_NAME_LENGTH = 255


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value else None


def run_to_dict(run: Run, *, config_name: str | None = None, config_version: int | None = None,
                exports: list[dict[str, Any]] | None = None, queue_position: int | None = None,
                with_skipped: bool = False) -> dict[str, Any]:
    progress = dict(run.progress or {})
    extraction = progress.get("extraction")
    if not with_skipped and isinstance(extraction, dict) and "skipped" in extraction:
        # the skipped list can hold 200 entries: the runs list carries the count only
        progress["extraction"] = {k: v for k, v in extraction.items() if k != "skipped"}
    progress.setdefault("total", 0)
    for key in ("answered", "suggested", "not_found", "errors", "done"):
        progress.setdefault(key, 0)
    duration = None
    if run.started_at:
        end = run.finished_at or dt.datetime.now(dt.timezone.utc)
        duration = max(0, int((end - run.started_at).total_seconds()))
    return {
        "id": run.id,
        "name": run.name,
        "status": run.status,
        "queue_position": queue_position,
        "stage": run.stage,
        "language": run.language,
        "review_language": run.review_language,
        "config_id": run.config_id,
        "config_version_id": run.config_version_id,
        "config_name": config_name,
        "config_version": config_version,
        "parent_run_id": run.parent_run_id,
        "relation": run.relation,
        "files": [{"name": f.get("name"), "size": f.get("size")} for f in (run.files or [])],
        "files_count": len(run.files or []),
        "source_ids": list(run.source_ids or []),
        "sources": dict(run.sources_snapshot or {}),
        "extra_context": run.extra_context,
        "exports": exports or [],
        # where the browser uploads questionnaire files (platform artifacts API, same origin as the UI)
        "upload": {"bucket": f"questionnaire-{run.project_id}-runs",
                   "path": f"/api/v2/artifacts/artifacts/default/{run.project_id}/questionnaire-{run.project_id}-runs",
                   "prefix": f"runs/{run.id}/input/", "field": "file"},
        "started_by": run.started_by,
        "created_at": _iso(run.created_at),
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "duration_seconds": duration,
        "progress": progress,
        "cost": {"amount": float((run.cost or {}).get("amount", 0.0)), "currency": (run.cost or {}).get("currency", "USD"),
                 "tokens_in": int((run.cost or {}).get("tokens_in", 0)), "tokens_out": int((run.cost or {}).get("tokens_out", 0))},
        "stale_sources": run.stale_sources,
        "pause_reason": run.pause_reason,
        "error": run.error,
        "attempt": run.attempt,
    }


def clamp_page(limit: Any, offset: Any) -> tuple[int, int]:
    try:
        limit_i = int(limit) if limit is not None else DEFAULT_PAGE_SIZE
        offset_i = int(offset) if offset is not None else 0
    except (TypeError, ValueError):
        return DEFAULT_PAGE_SIZE, 0
    return max(1, min(limit_i, MAX_PAGE_SIZE)), max(0, offset_i)


class ValidationFailure(ValueError):
    """A refused request body; a route answers with ``message``, never with the text of the exception object."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


MAX_SOURCES_PER_RUN = 10


def validate_new_run(payload: Any) -> dict[str, Any]:
    """Strict body for ``POST /backend/runs``: ``{"name", "source_ids", "extra_context"?, "config_id"?,
    "review_questions"?}``, unknown keys refused."""
    if not isinstance(payload, dict):
        raise ValidationFailure("body must be a JSON object")
    unknown = set(payload) - {"name", "extra_context", "source_ids", "config_id", "review_questions"}
    if unknown:
        raise ValidationFailure(f"unknown fields: {sorted(unknown)}")
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValidationFailure("name is required")
    if len(name) > MAX_NAME_LENGTH:
        raise ValidationFailure(f"name longer than {MAX_NAME_LENGTH} characters")
    extra = payload.get("extra_context")
    if extra is not None and (not isinstance(extra, str) or len(extra) > MAX_CONTEXT_CHARS):
        raise ValidationFailure(f"extra_context must be a string of at most {MAX_CONTEXT_CHARS} characters")
    source_ids = payload.get("source_ids", [])
    if (not isinstance(source_ids, list) or len(source_ids) > MAX_SOURCES_PER_RUN
            or any(isinstance(i, bool) or not isinstance(i, int) or i <= 0 for i in source_ids)):
        raise ValidationFailure(f"source_ids must be a list of at most {MAX_SOURCES_PER_RUN} positive integers")
    config_id = payload.get("config_id")
    if config_id is not None and (isinstance(config_id, bool) or not isinstance(config_id, int) or config_id <= 0):
        raise ValidationFailure("config_id must be a positive integer")
    review = payload.get("review_questions", False)
    if not isinstance(review, bool):
        raise ValidationFailure("review_questions must be true or false")
    return {"name": name.strip(), "extra_context": extra, "source_ids": list(dict.fromkeys(source_ids)),
            "config_id": config_id, "review_questions": review}
