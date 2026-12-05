"""JSON views of runs for the API (pure functions, no Flask)."""

from __future__ import annotations

import datetime as dt
from typing import Any

from ..contexts.service import MAX_CONTEXT_CHARS
from ..db.models import Run
from ..sources.service import (
    DECISION_CHECK_FAILED,
    DECISION_IN_USE,
    DECISION_LAST_INDEX,
    DECISION_LEFT_OUT,
    DECISION_SYNC_FAILED,
    DECISION_TOOLKIT_INDEX,
    DECISION_UP_TO_DATE,
    MAX_ID,
)

MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 50
MAX_NAME_LENGTH = 255


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value else None


# Decisions that mean the run indexed nothing.
UNCHANGED_DECISIONS = (DECISION_UP_TO_DATE, DECISION_TOOLKIT_INDEX)

_REUSE_LINES = {DECISION_IN_USE: "another run is using the source, last index used",
                DECISION_CHECK_FAILED: "change check failed, last index used",
                DECISION_LAST_INDEX: "sync failed, last index used",
                DECISION_LEFT_OUT: "sync failed, left out"}


def _source_line(entry: dict[str, Any]) -> str:
    """One line per source of the run, built here so the runs list and the run page read the same words."""
    name = str(entry.get("name") or "Source")
    decision = entry.get("decision")
    if decision == DECISION_SYNC_FAILED:
        # The text is one of the fixed FAILURE_TEXTS the stage saved, never the platform's own words.
        return f"{name}: {entry.get('error') or 'the sync failed'}"
    if decision in _REUSE_LINES:
        return f"{name}: {_REUSE_LINES[decision]}"
    if decision in UNCHANGED_DECISIONS:
        return f"{name}: up to date"
    counts = [f"{entry[key]} {key}" for key in ("added", "changed", "removed") if isinstance(entry.get(key), int) and entry[key]]
    return f"{name}: {', '.join(counts) if counts else 'synced'}"


def sources_summary(snapshot: dict[str, Any] | None, source_ids: list[int] | None) -> dict[str, Any]:
    """What the run did with its sources: a title, ``up_to_date`` when it indexed nothing, one line per source,
    and ``warnings``: the lines of the sources that kept their last index (the page shows these without a click).

    The stage saves a source when its sync ends, so ``up_to_date`` holds only when every source of the run
    (``source_ids``) is in the snapshot and none of them indexed anything. A run with no source in its
    snapshot yet has no lines.
    """
    snapshot = snapshot or {}
    entries = [entry for entry in snapshot.values() if isinstance(entry, dict)]
    complete = all(str(source_id) in snapshot for source_id in source_ids or ())
    unchanged = bool(entries) and complete and all(entry.get("decision") in UNCHANGED_DECISIONS for entry in entries)
    return {"up_to_date": unchanged, "title": "Sources up to date" if unchanged else "Sources synced",
            "lines": [_source_line(entry) for entry in entries],
            "warnings": [_source_line(entry) for entry in entries
                         if entry.get("decision") in _REUSE_LINES or entry.get("decision") == DECISION_SYNC_FAILED]}


def run_to_dict(run: Run, *, config_name: str | None = None, config_version: int | None = None,
                exports: list[dict[str, Any]] | None = None, queue_position: int | None = None,
                with_skipped: bool = False) -> dict[str, Any]:
    progress = dict(run.progress or {})
    extraction = progress.get("extraction")
    if not with_skipped and isinstance(extraction, dict) and "skipped" in extraction:
        # the skipped list can hold 200 entries: the runs list carries the count only
        progress["extraction"] = {k: v for k, v in extraction.items() if k != "skipped"}
    sheet_check = progress.get("sheet_check")
    if not with_skipped and isinstance(sheet_check, dict):
        # the same for the sheet names of a long file
        progress["sheet_check"] = {k: v for k, v in sheet_check.items() if k != "sheets"}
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
        "cloned_from_id": run.cloned_from_id,
        # The delete of the original sets parent_run_id to null; cloned_from_id stays, so this tells a deleted original.
        "parent_deleted": run.cloned_from_id is not None and run.parent_run_id is None,
        "relation": run.relation,
        "files": [{"name": f.get("name"), "size": f.get("size")} for f in (run.files or [])],
        "files_count": len(run.files or []),
        "source_ids": list(run.source_ids or []),
        "sources": dict(run.sources_snapshot or {}),
        "sources_summary": sources_summary(run.sources_snapshot, run.source_ids),
        "extra_context": run.extra_context,
        "exports": exports or [],
        # where the browser uploads questionnaire files (platform artifacts API, same origin as the UI)
        "upload": {"bucket": f"questionnaire-{run.project_id}-runs",
                   "path": f"/api/v2/artifacts/artifacts/default/{run.project_id}/questionnaire-{run.project_id}-runs",
                   "prefix": f"runs/{run.id}/input/", "field": "file"},
        "started_by": run.started_by,
        "started_by_name": run.started_by_name,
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
    "config_version"?, "review_questions"?}``, unknown keys refused. ``config_version`` is a whole number from 1 to
    ``MAX_ID`` and needs ``config_id``; the route checks that the version exists."""
    if not isinstance(payload, dict):
        raise ValidationFailure("body must be a JSON object")
    unknown = set(payload) - {"name", "extra_context", "source_ids", "config_id", "config_version", "review_questions"}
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
    config_version = payload.get("config_version")
    if config_version is not None:
        if isinstance(config_version, bool) or not isinstance(config_version, int) or not 1 <= config_version <= MAX_ID:
            raise ValidationFailure(f"config_version must be a whole number from 1 to {MAX_ID}")
        if config_id is None:
            raise ValidationFailure("config_version needs config_id")
    review = payload.get("review_questions", False)
    if not isinstance(review, bool):
        raise ValidationFailure("review_questions must be true or false")
    return {"name": name.strip(), "extra_context": extra, "source_ids": list(dict.fromkeys(source_ids)),
            "config_id": config_id, "config_version": config_version, "review_questions": review}
