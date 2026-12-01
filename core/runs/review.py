"""Question review of a run in ``review_pending``: the one-editor lock and the changes to the question rows.

The changes act on ``run_question`` directly, because answering and the Excel read those rows. Each write
function validates its JSON body itself, raises ``ReviewRefused`` with the HTTP status for the route, flushes
and never commits; the route commits. A write function expects the caller to hold the review lock (``claim``),
which also checks that the run still waits in review. Answers do not exist yet in review, so a deleted or merged
row takes no answer with it.
"""

from __future__ import annotations

import datetime as dt
import re
import unicodedata
from pathlib import PurePath
from typing import Any

from sqlalchemy import case, delete, distinct, func, select, update
from sqlalchemy.orm import Session

from ..contexts.service import (
    MAX_CONTEXTS_PER_LEVEL,
    MAX_GROUP_CHARS,
    ContextError,
    current_version_ids,
    validate_context_ids,
)
from ..db.base import as_utc
from ..db.models import Run, RunQuestion
from ..db.scoped import new_scoped, scoped_select
from ..extraction.questions import MAX_QUESTION_CHARS
from ..sources.service import MAX_ID, like_pattern
from . import lifecycle
from .serialize import MAX_PAGE_SIZE

REVIEW_LOCK_SECONDS = 120          # lean: one fixed lease; make it a setting when a user asks
MAX_NUMBER_CHARS = 64              # run_question.client_number
# Added to the rows after an anchor first, so the shift never puts two rows on one ordinal for a moment: PostgreSQL
# checks UNIQUE(run_id, ordinal) row by row inside one UPDATE. It stays below the 32-bit limit of the column.
ORDINAL_SHIFT = 1_000_000_000
CONFIRMED = "the questions are confirmed"
HELD = "another editor is reviewing the questions"
NOT_FOUND = "question not found"
_GENERATED = re.compile(r"^gen-(\d{1,9})$")
_TEXT_CONTROLS = frozenset("\t\n\r")


class ReviewRefused(Exception):
    """A review call that changes nothing; ``status`` is the HTTP status, ``editor`` the live holder on a 409."""

    def __init__(self, status: int, message: str, editor: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.editor = editor


# ------------------------------------------------------------------ lock


def lock_live(run: Run, now: dt.datetime) -> bool:
    """The only test of the lock deadline: a lock that ends exactly at ``now`` is free."""
    return run.review_lock_until is not None and as_utc(run.review_lock_until) > now


def _holder(run: Run) -> dict[str, Any]:
    return {"id": run.review_editor_id, "name": run.review_editor_name}


def lock_view(run: Run, user_id: int, now: dt.datetime) -> dict[str, Any]:
    """The lock as the page shows it; every field is null when no lock is live, so the browser never reads a deadline."""
    if not lock_live(run, now):
        return {"editor_id": None, "editor_name": None, "until": None, "mine": False}
    return {"editor_id": run.review_editor_id, "editor_name": run.review_editor_name,
            "until": as_utc(run.review_lock_until).isoformat(), "mine": run.review_editor_id == user_id}


def claim(session: Session, project_id: int, run_id: int, user_id: int, name: str | None, now: dt.datetime) -> Run:
    """Take or renew the review lock under a row lock and return the run.

    The caller resolves ``name`` before this call (an RPC must not run while the row is locked) and passes
    ``None`` when it already holds a live lock, which keeps the stored name.
    """
    run = session.execute(scoped_select(Run, project_id, Run.id == run_id).with_for_update()
                          .execution_options(populate_existing=True)).scalar_one_or_none()
    if run is None:
        raise ReviewRefused(404, "not found")
    if run.status != lifecycle.REVIEW_PENDING:
        raise ReviewRefused(409, CONFIRMED)
    live = lock_live(run, now)
    if live and run.review_editor_id != user_id:
        raise ReviewRefused(409, HELD, _holder(run))
    if not live or name is not None:
        run.review_editor_name = name
    run.review_editor_id = user_id
    run.review_lock_until = now + dt.timedelta(seconds=REVIEW_LOCK_SECONDS)
    session.flush()
    return run


def release(session: Session, project_id: int, run_id: int, user_id: int) -> bool:
    """Drop the lock when the caller holds it, live or expired; another editor's lock stays."""
    done = session.execute(update(Run).where(
        Run.id == run_id, Run.project_id == project_id, Run.review_editor_id == user_id,
    ).values(review_editor_id=None, review_editor_name=None, review_lock_until=None))
    return done.rowcount == 1


def confirm_check(session: Session, project_id: int, run: Run, user_id: int, now: dt.datetime) -> None:
    """Refuse the start of answering, or clear the lock. The caller holds ``run`` with ``FOR UPDATE``."""
    if lock_live(run, now) and run.review_editor_id != user_id:
        raise ReviewRefused(409, HELD, _holder(run))
    left = session.execute(scoped_select(RunQuestion, project_id, RunQuestion.run_id == run.id,
                                         RunQuestion.excluded_by_user.is_(False))
                           .with_only_columns(func.count())).scalar_one()
    if not left:
        raise ReviewRefused(409, "no question left to answer")
    run.review_editor_id = None
    run.review_editor_name = None
    run.review_lock_until = None
    session.flush()


# ------------------------------------------------------------------ reads


def _file_of() -> Any:
    return RunQuestion.location["file"].as_string()


def summary(session: Session, project_id: int, run: Run) -> dict[str, Any]:
    """Counts, the group and file names for the filters, and the group contexts of the review."""
    rows = scoped_select(RunQuestion, project_id, RunQuestion.run_id == run.id)
    questions, excluded, duplicates = session.execute(rows.with_only_columns(
        func.count(),
        func.coalesce(func.sum(case((RunQuestion.excluded_by_user.is_(True), 1), else_=0)), 0),
        func.coalesce(func.sum(case((RunQuestion.duplicate_of_id.is_not(None), 1), else_=0)), 0),
    )).one()
    groups = session.execute(rows.with_only_columns(distinct(RunQuestion.group))
                             .where(RunQuestion.group.is_not(None)).order_by(RunQuestion.group)).scalars().all()
    files = session.execute(rows.with_only_columns(distinct(_file_of()))
                            .where(_file_of().is_not(None)).order_by(_file_of())).scalars().all()
    return {
        "summary": {"questions": int(questions), "groups": len(groups), "files": len(files),
                    "excluded": int(excluded), "duplicates": int(duplicates), "language": run.language},
        "groups": list(groups), "files": list(files),
        "group_contexts": dict(run.review_group_contexts or {}),
    }


def list_questions(session: Session, project_id: int, run: Run, *, limit: int, offset: int, group: str | None = None,
                   file: str | None = None, duplicates: bool = False, excluded: bool = False,
                   q: str | None = None) -> dict[str, Any]:
    """One page of the rows in ordinal order. The route clamps ``limit`` and ``offset`` and bounds ``q``.
    The search matches the text and the number; the user's ``%``, ``_`` and ``\\`` match themselves."""
    found = scoped_select(RunQuestion, project_id, RunQuestion.run_id == run.id)
    if group:
        found = found.where(RunQuestion.group == group)
    if file:
        found = found.where(_file_of() == file)
    if duplicates:
        found = found.where(RunQuestion.duplicate_of_id.is_not(None))
    if excluded:
        found = found.where(RunQuestion.excluded_by_user.is_(True))
    if q:
        pattern = like_pattern(q)
        found = found.where(func.lower(RunQuestion.text_original).like(pattern, escape="\\")
                            | func.lower(RunQuestion.client_number).like(pattern, escape="\\"))
    total = session.execute(select(func.count()).select_from(found.subquery())).scalar_one()
    items = session.execute(found.order_by(RunQuestion.ordinal).limit(limit).offset(offset)).scalars().all()
    return {"items": list(items), "total": int(total)}


# ------------------------------------------------------------------ input


def _body(payload: Any, required: set[str], optional: set[str] = frozenset()) -> dict[str, Any]:
    if not isinstance(payload, dict) or not required <= set(payload) or set(payload) - required - optional:
        keys = ", ".join(sorted(required | optional))
        raise ReviewRefused(400, f"body must be an object with {keys}")
    return payload


def _has_control(value: str, allowed: frozenset[str] = frozenset()) -> bool:
    return any(unicodedata.category(c) == "Cc" and c not in allowed for c in value)


def _text(value: Any, field: str = "text") -> str:
    """1 to 4,000 characters after the trim; line breaks and tabs stay, a NUL or another control character is refused."""
    if not isinstance(value, str) or _has_control(value, _TEXT_CONTROLS):
        raise ReviewRefused(400, f"{field} is text without control characters")
    value = value.strip()
    if not 1 <= len(value) <= MAX_QUESTION_CHARS:
        raise ReviewRefused(400, f"{field} is 1 to {MAX_QUESTION_CHARS} characters")
    return value


def _number(value: Any) -> str:
    if not isinstance(value, str) or _has_control(value):
        raise ReviewRefused(400, "number is text without control characters")
    value = value.strip()
    if not 1 <= len(value) <= MAX_NUMBER_CHARS:
        raise ReviewRefused(400, f"number is 1 to {MAX_NUMBER_CHARS} characters")
    return value


def _group(value: Any) -> str | None:
    """A group name, or ``None`` for a row without a group."""
    if value is None:
        return None
    if not isinstance(value, str) or _has_control(value):
        raise ReviewRefused(400, "group is text without control characters")
    value = value.strip()
    if not 1 <= len(value) <= MAX_GROUP_CHARS:
        raise ReviewRefused(400, f"group is 1 to {MAX_GROUP_CHARS} characters")
    return value


def _id(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= MAX_ID:
        raise ReviewRefused(400, f"{field} is a question id")
    return value


def _ids(value: Any, minimum: int = 1) -> list[int]:
    """Unique ids in the given order; at most ``MAX_PAGE_SIZE``, the size of one page of the table."""
    if not isinstance(value, list) or not minimum <= len(value) <= MAX_PAGE_SIZE:
        raise ReviewRefused(400, f"ids is a list of {minimum} to {MAX_PAGE_SIZE} question ids")
    ids = [_id(i, "each id") for i in value]
    if len(set(ids)) != len(ids):
        raise ReviewRefused(400, "an id appears once")
    return ids


def _context_ids(value: Any) -> list[int]:
    try:
        return validate_context_ids({"context_ids": value})
    except ContextError as exc:
        raise ReviewRefused(400, str(exc)) from exc


def _version_ids(session: Session, project_id: int, context_ids: list[int]) -> list[int]:
    try:
        current = current_version_ids(session, project_id, context_ids)
    except ContextError as exc:
        raise ReviewRefused(400, str(exc)) from exc
    return [current[i] for i in context_ids]


def _rows(session: Session, project_id: int, run: Run, ids: list[int]) -> list[RunQuestion]:
    """The rows of this run in ordinal order; one unknown id, or an id of another run, refuses the whole call."""
    rows = session.execute(scoped_select(RunQuestion, project_id, RunQuestion.run_id == run.id,
                                         RunQuestion.id.in_(ids)).order_by(RunQuestion.ordinal)).scalars().all()
    if len(rows) != len(ids):
        raise ReviewRefused(404, NOT_FOUND)
    return list(rows)


# ------------------------------------------------------------------ numbers and order


def next_generated_number(session: Session, project_id: int, run: Run) -> str:
    """``gen-<n>``, the form of ``assign_numbers``, with n one past the highest ``gen-`` number of the run."""
    numbers = session.execute(scoped_select(RunQuestion, project_id, RunQuestion.run_id == run.id,
                                            RunQuestion.client_number.like("gen-%"))
                              .with_only_columns(RunQuestion.client_number)).scalars()
    found = [int(m.group(1)) for m in (_GENERATED.match(n or "") for n in numbers) if m]
    return f"gen-{max(found, default=0) + 1}"


def shift_ordinals(session: Session, project_id: int, run: Run, after: int, step: int = 1) -> None:
    """Move every row after ordinal ``after`` down by ``step``, so ``step`` new rows fit right after it."""
    later = (RunQuestion.project_id == project_id, RunQuestion.run_id == run.id)
    session.execute(update(RunQuestion).where(*later, RunQuestion.ordinal > after)
                    .values(ordinal=RunQuestion.ordinal + ORDINAL_SHIFT))
    session.execute(update(RunQuestion).where(*later, RunQuestion.ordinal > after + ORDINAL_SHIFT)
                    .values(ordinal=RunQuestion.ordinal - (ORDINAL_SHIFT - step)))


def _new_row_after(session: Session, project_id: int, run: Run, anchor: RunQuestion, **values: Any) -> RunQuestion:
    """A row right after ``anchor`` in its file and sheet, with the anchor's file context; the row number is unknown."""
    shift_ordinals(session, project_id, run, anchor.ordinal)
    location = {"file": (anchor.location or {}).get("file"), "sheet": (anchor.location or {}).get("sheet"), "row": None}
    values.setdefault("group", anchor.group)
    row = new_scoped(RunQuestion, project_id, run_id=run.id, ordinal=anchor.ordinal + 1, location=location,
                     file_context=anchor.file_context, **values)
    session.add(row)
    session.flush()
    return row


def _remove(session: Session, project_id: int, run: Run, ids: list[int]) -> int:
    """Delete rows; a duplicate mark that points at one of them is cleared first, so no row points at a gone row."""
    scope = (RunQuestion.project_id == project_id, RunQuestion.run_id == run.id)
    session.execute(update(RunQuestion).where(*scope, RunQuestion.duplicate_of_id.in_(ids)).values(duplicate_of_id=None))
    done = session.execute(delete(RunQuestion).where(*scope, RunQuestion.id.in_(ids)))
    return int(done.rowcount or 0)


# ------------------------------------------------------------------ writes


def edit_question(session: Session, project_id: int, run: Run, question_id: int, payload: Any) -> RunQuestion:
    """``{"text"?, "number"?, "group"?}``. A new text drops the translation, which no longer matches it;
    a typed number is the user's, so it is no longer marked generated."""
    body = _body(payload, set(), {"text", "number", "group"})
    if not body:
        raise ReviewRefused(400, "nothing to change")
    changes: dict[str, Any] = {}
    if "text" in body:
        changes.update(text_original=_text(body["text"]), text_english=None)
    if "number" in body:
        changes.update(client_number=_number(body["number"]), number_generated=False)
    if "group" in body:
        changes["group"] = _group(body["group"])
    [row] = _rows(session, project_id, run, [_id(question_id, "id")])
    for key, value in changes.items():
        setattr(row, key, value)
    row.review_state = "edited"
    session.flush()
    return row


def add_question(session: Session, project_id: int, run: Run, payload: Any) -> RunQuestion:
    """``{"after_id", "text", "number"?, "group"?}``: a new row after the anchor row; no number gives a generated one."""
    body = _body(payload, {"after_id", "text"}, {"number", "group"})
    text = _text(body["text"])
    number = _number(body["number"]) if body.get("number") is not None else None
    values: dict[str, Any] = {"group": _group(body["group"])} if "group" in body else {}
    [anchor] = _rows(session, project_id, run, [_id(body["after_id"], "after_id")])
    if number is None:
        number, generated = next_generated_number(session, project_id, run), True
    else:
        generated = False
    return _new_row_after(session, project_id, run, anchor, text_original=text, client_number=number,
                          number_generated=generated, review_state="added", **values)


def delete_questions(session: Session, project_id: int, run: Run, payload: Any) -> int:
    """``{"ids"}``: delete the rows; returns how many went."""
    ids = _ids(_body(payload, {"ids"})["ids"])
    _rows(session, project_id, run, ids)
    return _remove(session, project_id, run, ids)


def set_excluded(session: Session, project_id: int, run: Run, payload: Any, excluded: bool) -> int:
    """``{"ids"}``: keep the rows in the list and the Excel, but answer them (``False``) or not (``True``)."""
    ids = _ids(_body(payload, {"ids"})["ids"])
    rows = _rows(session, project_id, run, ids)
    for row in rows:
        row.excluded_by_user = excluded
    session.flush()
    return len(rows)


def _merge_refusal(rows: list[RunQuestion]) -> str | None:
    """Why the rows cannot be one question, or ``None``. Excel rows stay in one sheet; Word extraction names each
    table and the plain text as a sheet of its own, so Word rows are held together by their group instead."""
    files = {(r.location or {}).get("file") for r in rows}
    suffix = PurePath(str((rows[0].location or {}).get("file") or "").lower()).suffix
    if suffix == ".xlsx":
        if len(files) != 1 or len({(r.location or {}).get("sheet") for r in rows}) != 1:
            return "rows must be in one file and sheet"
        return None
    if suffix == ".docx":
        if len(files) != 1 or len({r.group for r in rows}) != 1:
            return "rows must be in one file and group"
        return None
    return "these rows cannot be merged"


def merge_questions(session: Session, project_id: int, run: Run, payload: Any) -> RunQuestion:
    """``{"ids"}`` (2 to 200): the first row in ordinal order takes the texts of all, joined by a blank line, and
    keeps its number. Its note keeps the old notes of all rows in ordinal order, then a line with the other numbers,
    so a repeated merge keeps the numbers of the earlier one; the other rows are deleted."""
    ids = _ids(_body(payload, {"ids"})["ids"], minimum=2)
    rows = _rows(session, project_id, run, ids)
    refusal = _merge_refusal(rows)
    if refusal:
        raise ReviewRefused(400, refusal)
    text = "\n\n".join(r.text_original for r in rows)
    if len(text) > MAX_QUESTION_CHARS:
        raise ReviewRefused(400, "the merged text is too long")
    contexts = list(dict.fromkeys(int(i) for r in rows for i in r.context_version_ids or []))
    if len(contexts) > MAX_CONTEXTS_PER_LEVEL:
        raise ReviewRefused(400, f"the merged question would have more than {MAX_CONTEXTS_PER_LEVEL} contexts")
    first, others = rows[0], rows[1:]
    numbers = [r.client_number for r in others if r.client_number]
    note_lines = [r.note for r in rows if r.note and r.note.strip()]
    if numbers:
        note_lines.append("Merged numbers: " + ", ".join(numbers))
    _remove(session, project_id, run, [r.id for r in others])
    first.text_original, first.text_english = text, None
    first.context_version_ids = contexts
    first.note = "\n".join(note_lines) or None
    first.review_state = "merged"
    session.flush()
    return first


def split_question(session: Session, project_id: int, run: Run, payload: Any) -> tuple[RunQuestion, RunQuestion]:
    """``{"id", "texts": [first, second]}``: the row keeps the first text and its number; the second text becomes
    the next row with a generated number. Both keep the contexts and the exclusion of the row they came from."""
    body = _body(payload, {"id", "texts"})
    texts = body["texts"]
    if not isinstance(texts, list) or len(texts) != 2:
        raise ReviewRefused(400, "texts is a list of two texts")
    first_text, second_text = _text(texts[0], "each text"), _text(texts[1], "each text")
    [row] = _rows(session, project_id, run, [_id(body["id"], "id")])
    number = next_generated_number(session, project_id, run)
    row.text_original, row.text_english, row.review_state = first_text, None, "split"
    second = _new_row_after(session, project_id, run, row, text_original=second_text, client_number=number,
                            number_generated=True, review_state="split", excluded_by_user=row.excluded_by_user,
                            context_version_ids=list(row.context_version_ids or []))
    return row, second


def add_row_contexts(session: Session, project_id: int, run: Run, payload: Any) -> int:
    """``{"ids", "context_ids"}``: add the current versions of the contexts to each row. Every row is checked
    before any is written, so a row over the limit changes nothing."""
    body = _body(payload, {"ids", "context_ids"})
    ids = _ids(body["ids"])
    version_ids = _version_ids(session, project_id, _context_ids(body["context_ids"]))
    rows = _rows(session, project_id, run, ids)
    wanted = {r.id: list(dict.fromkeys([*(int(i) for i in r.context_version_ids or []), *version_ids])) for r in rows}
    for row in rows:
        if len(wanted[row.id]) > MAX_CONTEXTS_PER_LEVEL:
            raise ReviewRefused(400, f"question {row.client_number or row.id} would have more than "
                                     f"{MAX_CONTEXTS_PER_LEVEL} contexts")
    for row in rows:
        row.context_version_ids = wanted[row.id]
    session.flush()
    return len(rows)


def set_group_contexts(session: Session, project_id: int, run: Run, payload: Any) -> dict[str, Any]:
    """``{"group", "context_ids"}``: replace the review contexts of one group of the run; an empty list clears it."""
    body = _body(payload, {"group", "context_ids"})
    group = _group(body["group"])
    if group is None:
        raise ReviewRefused(400, f"group is 1 to {MAX_GROUP_CHARS} characters")
    version_ids = _version_ids(session, project_id, _context_ids(body["context_ids"]))
    known = session.execute(scoped_select(RunQuestion, project_id, RunQuestion.run_id == run.id,
                                          RunQuestion.group == group).with_only_columns(RunQuestion.id).limit(1)).first()
    if known is None:
        raise ReviewRefused(404, "group not found")
    groups = dict(run.review_group_contexts or {})
    if version_ids:
        groups[group] = version_ids
    else:
        groups.pop(group, None)
    run.review_group_contexts = groups      # a new dict: a change inside the stored one is not saved
    session.flush()
    return {"group": group, "context_version_ids": version_ids}
