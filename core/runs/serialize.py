"""JSON views of runs for the API (pure functions, no Flask)."""

from __future__ import annotations

import datetime as dt
from typing import Any

from ..db.models import Run

MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 50
MAX_NAME_LENGTH = 255


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value else None


def run_to_dict(run: Run, *, config_name: str | None = None, config_version: int | None = None) -> dict[str, Any]:
    progress = dict(run.progress or {})
    progress.setdefault("total", 0)
    for key in ("answered", "suggested", "not_found", "errors"):
        progress.setdefault(key, 0)
    duration = None
    if run.started_at:
        end = run.finished_at or dt.datetime.now(dt.timezone.utc)
        duration = max(0, int((end - run.started_at).total_seconds()))
    return {
        "id": run.id,
        "name": run.name,
        "status": run.status,
        "stage": run.stage,
        "language": run.language,
        "config_id": run.config_id,
        "config_version_id": run.config_version_id,
        "config_name": config_name,
        "config_version": config_version,
        "parent_run_id": run.parent_run_id,
        "relation": run.relation,
        "files_count": len(run.files or []),
        "started_by": run.started_by,
        "created_at": _iso(run.created_at),
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "duration_seconds": duration,
        "progress": progress,
        "cost": {"amount": float((run.cost or {}).get("amount", 0.0)), "currency": (run.cost or {}).get("currency", "USD")},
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
    pass


def validate_new_run(payload: Any) -> dict[str, Any]:
    """Strict body for ``POST /api/runs``: ``{"name": str}``, unknown keys refused."""
    if not isinstance(payload, dict):
        raise ValidationFailure("body must be a JSON object")
    unknown = set(payload) - {"name", "extra_context"}
    if unknown:
        raise ValidationFailure(f"unknown fields: {sorted(unknown)}")
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValidationFailure("name is required")
    if len(name) > MAX_NAME_LENGTH:
        raise ValidationFailure(f"name longer than {MAX_NAME_LENGTH} characters")
    extra = payload.get("extra_context")
    if extra is not None and (not isinstance(extra, str) or len(extra) > 8192):
        raise ValidationFailure("extra_context must be a string of at most 8192 characters")
    return {"name": name.strip(), "extra_context": extra}
