"""Filters and search of the runs list, and the file-name text that the search reads (pure functions, no Flask).

``parse_run_filters`` turns the query string into a checked ``RunFilters`` or raises ``ValidationFailure`` with a fixed
text. ``run_filter_criteria`` turns that into SQL criteria for ``scoped_select(Run, ...)``, so the count and the page of
the list both run in SQL. The search reads the run name, the input file names, the name of the user who started the
run and the name of its config. It never reads a question or an answer.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import ColumnElement, and_, func, or_, select

from ..db.models import Config, Run
from ..sources.service import MAX_ID, like_pattern
from . import lifecycle
from .review import _has_control
from .serialize import ValidationFailure

MAX_SEARCH_CHARS: Final = 200

# The state filter of the runs list: one key for the statuses that the page shows with one label. A draft is in no
# group, so it shows only when no state is chosen. The UI keeps the same keys in `STATUS_FILTERS` (lib/runs.js).
STATE_GROUPS: Final[dict[str, frozenset[str]]] = {
    "review": frozenset({lifecycle.REVIEW_PENDING}),
    "running": frozenset({lifecycle.CREATED, lifecycle.QUEUED, lifecycle.SYNCING, lifecycle.EXTRACTING,
                          lifecycle.CHECKING_CONFIG, lifecycle.ANSWERING, lifecycle.CHECKING, lifecycle.TRANSLATING,
                          lifecycle.EXPORTING}),
    "paused": frozenset({lifecycle.PAUSED}),
    "waiting": frozenset({lifecycle.WAITING_USER, lifecycle.WAITING_CLARIFICATION}),
    "finished": frozenset({lifecycle.FINISHED}),
    "cancelled": frozenset({lifecycle.CANCELLED}),
    "failed": frozenset({lifecycle.FAILED}),
}

# `YYYY-MM-DD` with ASCII digits only: `date.fromisoformat` also takes forms such as `20261204`.
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_MAX_ID_DIGITS = len(str(MAX_ID))


@dataclass(frozen=True)
class RunFilters:
    """A checked runs-list filter. ``None`` means the key was not sent (or sent empty)."""

    statuses: frozenset[str] | None = None      # from `state`: the statuses of one group
    status: str | None = None                   # the old single `status` key
    config_id: int | None = None
    started_by: int | None = None
    date_from: dt.date | None = None
    date_to: dt.date | None = None
    query: str | None = None


def _id_arg(args: Mapping[str, Any], key: str) -> int | None:
    """``key`` as a whole number from 1 to ``MAX_ID``. The text is cut by length and must be ASCII digits before
    ``int`` runs, because ``int`` accepts a sign, spaces, underscores and other scripts, and raises on a very long
    digit string."""
    raw = args.get(key)
    if raw is None or raw == "":
        return None
    if len(raw) > _MAX_ID_DIGITS or not (raw.isascii() and raw.isdigit()) or not 1 <= int(raw) <= MAX_ID:
        raise ValidationFailure(f"{key} must be a whole number from 1 to {MAX_ID}")
    return int(raw)


def _date_arg(args: Mapping[str, Any], key: str) -> dt.date | None:
    raw = args.get(key)
    if raw is None or raw == "":
        return None
    try:
        if not _DATE.fullmatch(raw):
            raise ValueError(raw)
        return dt.date.fromisoformat(raw)
    except ValueError:
        raise ValidationFailure(f"{key} must be a date as YYYY-MM-DD") from None


def parse_run_filters(args: Mapping[str, Any]) -> RunFilters:
    """Check the query string of ``GET /backend/runs``: ``state``, ``status``, ``config_id``, ``started_by``, ``from``,
    ``to`` and ``q``. A bad value is refused with a fixed text and never guessed; ``limit`` and ``offset`` are
    not read here."""
    state = args.get("state")
    if state and state not in STATE_GROUPS:
        raise ValidationFailure("unknown state")
    status = args.get("status")
    if status and status not in lifecycle.ALL_STATUSES:
        raise ValidationFailure("unknown status")
    date_from, date_to = _date_arg(args, "from"), _date_arg(args, "to")
    if date_from and date_to and date_from > date_to:
        raise ValidationFailure("from must not be after to")
    query = (args.get("q") or "").strip()
    if len(query) > MAX_SEARCH_CHARS:
        raise ValidationFailure(f"the search is at most {MAX_SEARCH_CHARS} characters")
    if _has_control(query):
        raise ValidationFailure("the search must not hold a control character")
    return RunFilters(statuses=STATE_GROUPS[state] if state else None, status=status or None,
                      config_id=_id_arg(args, "config_id"), started_by=_id_arg(args, "started_by"),
                      date_from=date_from, date_to=date_to, query=query or None)


def _day_start(day: dt.date) -> dt.datetime:
    return dt.datetime(day.year, day.month, day.day, tzinfo=dt.UTC)


def run_filter_criteria(filters: RunFilters, project_id: int) -> list[ColumnElement[bool]]:
    """SQL criteria for ``scoped_select(Run, project_id, *criteria)``. ``project_id`` scopes the config-name lookup of
    the search; the run rows are scoped by ``scoped_select`` itself."""
    criteria: list[ColumnElement[bool]] = []
    if filters.statuses is not None:
        criteria.append(Run.status.in_(sorted(filters.statuses)))
    if filters.status:
        criteria.append(Run.status == filters.status)
    if filters.config_id is not None:
        criteria.append(Run.config_id == filters.config_id)
    if filters.started_by is not None:
        criteria.append(Run.started_by == filters.started_by)
    # A run that never started is dated by its creation, so a draft sits in the range of the day it was made.
    when = func.coalesce(Run.started_at, Run.created_at)
    if filters.date_from is not None:
        criteria.append(when >= _day_start(filters.date_from))
    if filters.date_to is not None and filters.date_to < dt.date.max:      # `to` is a whole day, so the end is the next midnight
        criteria.append(when < _day_start(filters.date_to + dt.timedelta(days=1)))
    if filters.query:
        # lean: no index; add a trigram index when a project passes 10,000 runs
        pattern = like_pattern(filters.query)
        config_ids = select(Config.id).where(and_(Config.project_id == project_id,
                                                  func.lower(Config.name).like(pattern, escape="\\")))
        criteria.append(or_(func.lower(Run.name).like(pattern, escape="\\"),
                            Run.file_names.like(pattern, escape="\\"),
                            func.lower(Run.started_by_name).like(pattern, escape="\\"),
                            Run.config_id.in_(config_ids)))
    return criteria


def file_names_of(files: Any) -> str:
    """The text of ``run.file_names``: the lower-case names of the stored input files, one per line. An entry that is
    not an object with a text name is skipped."""
    if not isinstance(files, list):
        return ""
    return "\n".join(item["name"].lower() for item in files if isinstance(item, dict) and isinstance(item.get("name"), str))
