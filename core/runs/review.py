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
from types import SimpleNamespace
from typing import Any

from sqlalchemy import (
    case,
    delete,
    distinct,
    func,
    insert,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.orm import Session, aliased

from ..contexts.join import clamp_limit, join_question_context, texts_of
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
from ..extraction.questions import MAX_QUESTION_CHARS, normalise_text
from ..pipeline.runtime import settings_map
from ..pipeline.stages import REVIEW_FLAG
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
# Every column of a question row that a copy carries over as it is. ``duplicate_of_id`` is mapped to the new rows
# afterwards, and ``run_id`` is the new run.
_COPIED_COLUMNS = tuple(c.name for c in RunQuestion.__table__.columns if c.name not in ("id", "run_id", "duplicate_of_id"))


class ReviewRefused(Exception):
    """A review call that changes nothing; ``status`` is the HTTP status, ``editor`` the live holder on a 409 and
    ``revision`` the current review revision on a stale write (0 is a value, so test it with ``is not None``)."""

    def __init__(self, status: int, message: str, editor: dict[str, Any] | None = None, revision: int | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.editor = editor
        self.revision = revision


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


def editor_label(user_id: int) -> str:
    """The name shown for an editor whose platform name is not known."""
    return f"User {user_id}"


def claim(session: Session, project_id: int, run_id: int, user_id: int, name: str | None, now: dt.datetime) -> Run:
    """Take or renew the review lock under a row lock and return the run.

    The caller resolves ``name`` before this call (an RPC must not run while the row is locked) and passes
    ``None`` when it already holds a live lock, which keeps the stored name. A lock that ends up with no name,
    because the run moved to review after the caller read it, stores ``editor_label``, so the page never shows
    a holder without a name.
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
    # A live lock here is the caller's own, so its stored name is kept when the caller passes none.
    run.review_editor_name = name or (run.review_editor_name if live else None) or editor_label(user_id)
    run.review_editor_id = user_id
    run.review_lock_until = now + dt.timedelta(seconds=REVIEW_LOCK_SECONDS)
    session.flush()
    return run


def check_revision(run: Run, seen: int | None) -> None:
    """Refuse a write that was not made on the current list. Call it right after ``claim``, so the run row is
    locked and no second writer can move the revision between this check and ``bump_revision``. ``seen`` is the
    revision of the caller's last read: ``None`` answers 400, any other value than the current one answers 409 with
    the current revision."""
    if seen is None:
        raise ReviewRefused(400, "revision is required: reload the page")
    if seen != run.review_revision:
        raise ReviewRefused(409, "the list changed; read it again", revision=run.review_revision)


def bump_revision(run: Run) -> None:
    """Count one accepted write. The caller calls it after the change and before the commit, so a refused call, a
    lock renewal and Confirm leave the revision as it is."""
    run.review_revision += 1


def release(session: Session, project_id: int, run_id: int, user_id: int) -> bool:
    """Drop the lock when the caller holds it, live or expired; another editor's lock stays."""
    done = session.execute(update(Run).where(
        Run.id == run_id, Run.project_id == project_id, Run.review_editor_id == user_id,
    ).values(review_editor_id=None, review_editor_name=None, review_lock_until=None))
    return done.rowcount == 1


def confirm_check(session: Session, project_id: int, run: Run, user_id: int, now: dt.datetime,
                  seen: int | None) -> None:
    """Refuse the start of answering, or clear the lock. The caller holds ``run`` with ``FOR UPDATE``. The checks
    run in this order: the holder of the lock, the revision of the caller's last read (``seen``), then whether a
    question is left. Confirm never adds to the revision: the run leaves review, so no later write can use it."""
    if lock_live(run, now) and run.review_editor_id != user_id:
        raise ReviewRefused(409, HELD, _holder(run))
    check_revision(run, seen)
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
    """Counts, the group and file names for the filters, and the group contexts of the review: the stored version
    ids per group, and the context ids of those versions, deleted contexts included. The counts ``questions``,
    ``groups`` and ``files`` cover only the questions that will be answered; ``excluded`` and ``duplicates`` cover
    every row. The lists ``groups`` and ``files`` hold every name, so a filter still reaches a group of excluded
    rows."""
    rows = scoped_select(RunQuestion, project_id, RunQuestion.run_id == run.id)
    # One expression object: each new one binds the JSON key again, and PostgreSQL then does not find the ORDER BY
    # expression in a SELECT DISTINCT list.
    file_name = _file_of()
    answered = RunQuestion.excluded_by_user.is_(False)
    questions, group_count, file_count, excluded, duplicates = session.execute(rows.with_only_columns(
        func.coalesce(func.sum(case((answered, 1), else_=0)), 0),
        func.count(distinct(case((answered, RunQuestion.group)))),
        func.count(distinct(case((answered, file_name)))),
        func.coalesce(func.sum(case((RunQuestion.excluded_by_user.is_(True), 1), else_=0)), 0),
        func.coalesce(func.sum(case((RunQuestion.duplicate_of_id.is_not(None), 1), else_=0)), 0),
    )).one()
    groups = session.execute(rows.with_only_columns(distinct(RunQuestion.group))
                             .where(RunQuestion.group.is_not(None)).order_by(RunQuestion.group)).scalars().all()
    files = session.execute(rows.with_only_columns(distinct(file_name))
                            .where(file_name.is_not(None)).order_by(file_name)).scalars().all()
    stored = dict(run.review_group_contexts or {})
    versions = texts_of(session, project_id, {i for ids in stored.values() for i in ids})
    return {
        "summary": {"questions": int(questions), "groups": int(group_count), "files": int(file_count),
                    "excluded": int(excluded), "duplicates": int(duplicates),
                    "language": run.review_language or run.language},
        "groups": list(groups), "files": list(files),
        "group_contexts": stored,
        "group_context_ids": {name: [versions[str(i)]["context_id"] for i in ids if str(i) in versions]
                              for name, ids in stored.items()},
    }


def list_questions(session: Session, project_id: int, run: Run, *, limit: int, offset: int, group: str | None = None,
                   file: str | None = None, duplicates: bool = False, excluded: bool = False,
                   q: str | None = None) -> dict[str, Any]:
    """One page of the rows in ordinal order. The route clamps ``limit`` and ``offset`` and bounds ``q``.
    The search matches the text and the number; the user's ``%``, ``_`` and ``\\`` match themselves.
    Each row also gets ``context_ids``, which is not stored: the context ids of its versions, each once, deleted
    contexts included."""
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
    versions = texts_of(session, project_id, {i for row in items for i in row.context_version_ids or []})
    for row in items:
        row.context_ids = list(dict.fromkeys(versions[str(i)]["context_id"] for i in row.context_version_ids or []
                                             if str(i) in versions))
    return {"items": list(items), "total": int(total)}


# ------------------------------------------------------------------ input


def _body(payload: Any, required: set[str], optional: set[str] = frozenset()) -> dict[str, Any]:
    if not isinstance(payload, dict) or not required <= set(payload) or set(payload) - required - optional:
        keys = ", ".join(sorted(required | optional))
        raise ReviewRefused(400, f"body must be an object with {keys}")
    return payload


def _has_control(value: str, allowed: frozenset[str] = frozenset()) -> bool:
    """A control character outside ``allowed``, or one that the database or the workbook cannot take: a lone
    surrogate, U+FFFE or U+FFFF."""
    return any(ord(c) in (0xFFFE, 0xFFFF) or (unicodedata.category(c) in ("Cc", "Cs") and c not in allowed)
               for c in value)


def _text(value: Any, field: str = "text") -> str:
    """1 to 4,000 characters after the trim; line breaks and tabs stay. Any other control character but NUL becomes a
    space, because extracted text can hold one that the user cannot see and so cannot remove. A NUL, which no stored
    text holds, a lone surrogate, U+FFFE or U+FFFF is refused."""
    if isinstance(value, str):
        value = "".join(" " if c != "\x00" and c not in _TEXT_CONTROLS and unicodedata.category(c) == "Cc" else c
                        for c in value)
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
    """Delete the rows ``ids``. The duplicate marks that point at ``ids`` are cleared first, so no row points at a
    gone row, and a group without a row loses its review contexts. Returns how many rows went."""
    scope = (RunQuestion.project_id == project_id, RunQuestion.run_id == run.id)
    session.execute(update(RunQuestion).where(*scope, RunQuestion.duplicate_of_id.in_(ids)).values(duplicate_of_id=None))
    gone = int(session.execute(delete(RunQuestion).where(*scope, RunQuestion.id.in_(ids))).rowcount or 0)
    stored = run.review_group_contexts or {}
    if stored:
        used = set(session.execute(scoped_select(RunQuestion, project_id, RunQuestion.run_id == run.id,
                                                 RunQuestion.group.in_(list(stored)))
                                   .with_only_columns(RunQuestion.group)).scalars())
        run.review_group_contexts = {name: versions for name, versions in stored.items() if name in used}
        session.flush()
    return gone


def _old_keys(session: Session, project_id: int, run: Run, ids: list[int]) -> set[str]:
    """The normalised texts of the rows ``ids`` and of the rows marked a duplicate of them. Call it before the rows
    change, so a group that loses its original or a member is regrouped from its old text."""
    rows = session.execute(scoped_select(RunQuestion, project_id, RunQuestion.run_id == run.id,
                                         or_(RunQuestion.id.in_(ids), RunQuestion.duplicate_of_id.in_(ids)))).scalars()
    return {normalise_text(r.text_original) for r in rows}


def _regroup_duplicates(session: Session, project_id: int, run: Run, keys: set[str]) -> None:
    """Apply the exact-duplicate rule of extraction to every row of the run whose normalised text is in ``keys``:
    the first row of a key in ordinal order is the original and has no mark, every other row of the key points at it.
    A key of one row leaves that row unmarked. Rows of other keys keep their marks. The texts of the run are read
    once; lean: 4,000 characters a row, so a run of thousands of rows is megabytes; index the normalised text when a
    run needs more."""
    groups: dict[str, list[RunQuestion]] = {}
    for row in session.execute(scoped_select(RunQuestion, project_id, RunQuestion.run_id == run.id)
                               .order_by(RunQuestion.ordinal)).scalars():
        key = normalise_text(row.text_original)
        if key in keys:
            groups.setdefault(key, []).append(row)
    for members in groups.values():
        original = members[0]
        for member in members:
            member.duplicate_of_id = None if member is original else original.id
    session.flush()


# ------------------------------------------------------------------ writes


def edit_question(session: Session, project_id: int, run: Run, question_id: int, payload: Any) -> RunQuestion:
    """``{"text"?, "number"?}``; the group of a row is never edited. Only a field that differs from the stored one
    changes the row: a new text drops the translation, which no longer matches it, and regroups the duplicate marks
    of the old and the new text across the run; a new number is the user's, so it is no longer marked generated.
    A body that changes nothing leaves the row as it is, with its state."""
    body = _body(payload, set(), {"text", "number"})
    if not body:
        raise ReviewRefused(400, "nothing to change")
    text = _text(body["text"]) if "text" in body else None
    number = _number(body["number"]) if "number" in body else None
    [row] = _rows(session, project_id, run, [_id(question_id, "id")])
    reworded = text is not None and text != row.text_original
    renumbered = number is not None and number != row.client_number
    if not (reworded or renumbered):
        return row
    keys: set[str] = set()
    if reworded:
        keys = _old_keys(session, project_id, run, [row.id]) | {normalise_text(text)}
        row.text_original, row.text_english = text, None
    if renumbered:
        row.client_number, row.number_generated = number, False
    row.review_state = "edited"
    session.flush()
    if reworded:
        _regroup_duplicates(session, project_id, run, keys)
    return row


def add_question(session: Session, project_id: int, run: Run, payload: Any) -> RunQuestion:
    """``{"after_id", "text", "number"?}``: a new row after the anchor row, in the group of the anchor; no number
    gives a generated one. A text that equals another question of the run marks the new row as a possible duplicate."""
    body = _body(payload, {"after_id", "text"}, {"number"})
    text = _text(body["text"])
    number = _number(body["number"]) if body.get("number") is not None else None
    [anchor] = _rows(session, project_id, run, [_id(body["after_id"], "after_id")])
    if number is None:
        number, generated = next_generated_number(session, project_id, run), True
    else:
        generated = False
    row = _new_row_after(session, project_id, run, anchor, text_original=text, client_number=number,
                         number_generated=generated, review_state="added")
    _regroup_duplicates(session, project_id, run, {normalise_text(text)})
    return row


def delete_questions(session: Session, project_id: int, run: Run, payload: Any) -> int:
    """``{"ids"}``: delete the rows; returns how many went. A row that was the original of a duplicate group hands
    that part to the next equal row of the run, and the rows marked a duplicate of a deleted row are regrouped."""
    ids = _ids(_body(payload, {"ids"})["ids"])
    _rows(session, project_id, run, ids)
    keys = _old_keys(session, project_id, run, ids)
    gone = _remove(session, project_id, run, ids)
    _regroup_duplicates(session, project_id, run, keys)
    return gone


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
    so a repeated merge keeps the numbers of the earlier one; the other rows are deleted. It takes the distinct file
    contexts of all rows and the newest attached version of each context, within the count limit of one question.
    The size limit refuses only a merge whose question, run and file contexts pass it and are longer than those of
    every merged row, so a row that is already over the limit does not block the merge by itself. The duplicate groups
    of every merged text and of the new text are regrouped across the run: a row that was the original hands that
    part to the next equal row. Excluded and included rows are not merged, so no text changes between answered and
    not answered without the user's choice."""
    ids = _ids(_body(payload, {"ids"})["ids"], minimum=2)
    rows = _rows(session, project_id, run, ids)
    refusal = _merge_refusal(rows)
    if refusal:
        raise ReviewRefused(400, refusal)
    if len({r.excluded_by_user for r in rows}) != 1:
        raise ReviewRefused(400, "include or exclude the rows first: excluded and included rows cannot be merged")
    text = "\n\n".join(r.text_original for r in rows)
    if len(text) > MAX_QUESTION_CHARS:
        raise ReviewRefused(400, "the merged text is too long")
    attached = [int(i) for r in rows for i in r.context_version_ids or []]
    texts = texts_of(session, project_id, set(attached))
    context_of = {int(i): entry["context_id"] for i, entry in texts.items()}
    # A later version has a higher id. An id without a stored version stays as its own entry (the negative key).
    newest = {context_of.get(i, -i): i for i in sorted(attached)}
    contexts = list(dict.fromkeys(newest[context_of.get(i, -i)] for i in attached))
    if len(contexts) > MAX_CONTEXTS_PER_LEVEL:
        raise ReviewRefused(400, f"the merged question would have more than {MAX_CONTEXTS_PER_LEVEL} contexts")
    first, others = rows[0], rows[1:]
    file_context = "\n\n".join(dict.fromkeys(r.file_context for r in rows if (r.file_context or "").strip())) or None
    limit = clamp_limit(settings_map(session, project_id).get("context.max_chars_per_question"))
    snapshot = {"limit": limit, "run": run.extra_context, "texts": texts,
                "questions": {str(r.id): {"ids": r.context_version_ids} for r in rows}}
    longest = max(len(join_question_context(snapshot, r).text) for r in rows)
    # The first row's entry now describes the merged row, so every source is measured before this.
    snapshot["questions"][str(first.id)] = {"ids": contexts}
    # A stand-in for the merged row: the row itself changes only after every check passed.
    merged = SimpleNamespace(id=first.id, group=first.group, file_context=file_context)
    if len(join_question_context(snapshot, merged).text) > max(limit, longest):
        raise ReviewRefused(400, "the question, run and file contexts of the merged question pass the size limit")
    numbers = [r.client_number for r in others if r.client_number]
    note_lines = [r.note for r in rows if r.note and r.note.strip()]
    if numbers:
        note_lines.append("Merged numbers: " + ", ".join(numbers))
    keys = _old_keys(session, project_id, run, ids) | {normalise_text(text)}
    _remove(session, project_id, run, [r.id for r in others])
    first.text_original, first.text_english = text, None
    first.context_version_ids, first.file_context = contexts, file_context
    first.note = "\n".join(note_lines) or None
    first.review_state = "merged"
    session.flush()
    _regroup_duplicates(session, project_id, run, keys)
    return first


def split_question(session: Session, project_id: int, run: Run, payload: Any) -> tuple[RunQuestion, RunQuestion]:
    """``{"id", "texts": [first, second]}``: the row keeps the first text and its number; the second text becomes
    the next row with a generated number. Both keep the contexts and the exclusion of the row they came from. A first
    text other than the old one drops the translation, which no longer matches it, and regroups the duplicate marks of the old and the new first text across the run; the
    second text is always regrouped, so it is marked when it equals another question of the run."""
    body = _body(payload, {"id", "texts"})
    texts = body["texts"]
    if not isinstance(texts, list) or len(texts) != 2:
        raise ReviewRefused(400, "texts is a list of two texts")
    first_text, second_text = _text(texts[0], "each text"), _text(texts[1], "each text")
    [row] = _rows(session, project_id, run, [_id(body["id"], "id")])
    number = next_generated_number(session, project_id, run)
    reworded = first_text != row.text_original
    keys = {normalise_text(second_text)}
    if reworded:
        keys |= _old_keys(session, project_id, run, [row.id]) | {normalise_text(first_text)}
    if reworded:
        row.text_original, row.text_english = first_text, None
    row.review_state = "split"
    second = _new_row_after(session, project_id, run, row, text_original=second_text, client_number=number,
                            number_generated=True, review_state="split", excluded_by_user=row.excluded_by_user,
                            context_version_ids=list(row.context_version_ids or []))
    _regroup_duplicates(session, project_id, run, keys)
    return row, second


def add_row_contexts(session: Session, project_id: int, run: Run, payload: Any) -> int:
    """``{"ids", "context_ids"}``: add the current versions of the contexts to each row; the current version takes
    the place of an older one of the same context. Every row is checked, for the count and for the size limit of one
    question, before any is written, so a row over a limit changes nothing."""
    body = _body(payload, {"ids", "context_ids"})
    ids = _ids(body["ids"])
    version_ids = _version_ids(session, project_id, _context_ids(body["context_ids"]))
    rows = _rows(session, project_id, run, ids)
    held = {r.id: [int(i) for i in r.context_version_ids or []] for r in rows}
    texts = texts_of(session, project_id, {*version_ids, *(i for found in held.values() for i in found)})
    context_of = {int(i): entry["context_id"] for i, entry in texts.items()}
    limit = clamp_limit(settings_map(session, project_id).get("context.max_chars_per_question"))
    wanted: dict[int, list[int]] = {}
    for row in rows:
        attached = [*held[row.id], *version_ids]
        # A later version has a higher id, so the current one wins. An unknown id stays (the negative key).
        newest = {context_of.get(i, -i): i for i in sorted(attached)}
        wanted[row.id] = list(dict.fromkeys(newest[context_of.get(i, -i)] for i in attached))
        if len(wanted[row.id]) > MAX_CONTEXTS_PER_LEVEL:
            raise ReviewRefused(400, f"question {row.client_number or row.id} would have more than "
                                     f"{MAX_CONTEXTS_PER_LEVEL} contexts")
        snapshot = {"limit": limit, "run": run.extra_context, "texts": texts,
                    "questions": {str(row.id): {"ids": wanted[row.id]}}}
        if len(join_question_context(snapshot, row).text) > limit:
            raise ReviewRefused(400, "the question, run and file contexts of question "
                                     f"{row.client_number or row.id} pass the size limit")
    for row in rows:
        row.context_version_ids = wanted[row.id]
    session.flush()
    return len(rows)


def set_group_contexts(session: Session, project_id: int, run: Run, payload: Any) -> dict[str, Any]:
    """``{"group", "context_ids"}``: replace the review contexts of one group of the run; an empty list clears it."""
    body = _body(payload, {"group", "context_ids"})
    group = body["group"]
    # The name is matched as stored: extraction keeps line breaks and edge spaces. The database takes no NUL and no
    # lone surrogate, so no stored name holds one.
    if (not isinstance(group, str) or not 1 <= len(group) <= MAX_GROUP_CHARS
            or any(c == "\x00" or unicodedata.category(c) == "Cs" for c in group)):
        raise ReviewRefused(400, f"group is a group name of 1 to {MAX_GROUP_CHARS} characters")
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


# ------------------------------------------------------------------ copy to a clone


def _reusable_list(session: Session, project_id: int, original: Run) -> bool:
    """The list of ``original`` can be reused when the extraction ran to its end, at least one row is still
    answered, and the list went through the review (the run was held for it, or it is itself a copy)."""
    progress = original.progress or {}
    extraction = progress.get("extraction") or {}
    if not (progress.get(REVIEW_FLAG) or extraction.get("copied_from")):
        return False
    done = set(extraction.get("files_done") or [])
    if not all(f.get("name") in done for f in original.files or []):
        return False
    return session.execute(scoped_select(RunQuestion, project_id, RunQuestion.run_id == original.id,
                                         RunQuestion.excluded_by_user.is_(False)).limit(1)
                           .with_only_columns(RunQuestion.id)).first() is not None


def copy_question_list(session: Session, project_id: int, original: Run, clone: Run) -> int:
    """Give ``clone`` the question rows of ``original`` as they stand, so its extraction has nothing left to do.

    Returns how many rows it copied; 0 means the clone extracts again, which is the case when the extraction of the
    original stopped early, no row is left to answer, or the list was never held for review. ``original`` is only
    read; its row is locked until the caller commits, so a review write waits and the copy sees one list. Each
    row keeps every column but its id, so edits, merges, splits, exclusions, notes and attached contexts stay, and a
    duplicate mark points at the copy of its target (a mark whose target is not among the copied rows stays empty).
    The clone does not set ``total``: the worker sets it when the clone starts. The clone also takes the answer language
    and the group contexts of the review; the lock and the revision start free, at 0. A list that nobody confirmed
    yet (the original still waits in review) is held for review again in the clone, so the clone stops before it
    answers. The caller flushed ``clone`` and commits.

    lean: two statements in the request (one INSERT from SELECT, one bulk UPDATE of the duplicate marks); move to
    the worker when a list passes 20,000 rows.
    """
    # The lock is taken before any read of the list, so an editor of the original cannot change it between the
    # statements below; populate_existing refreshes ``original`` to the state at the lock.
    locked = session.execute(scoped_select(Run, project_id, Run.id == original.id).with_for_update()
                             .execution_options(populate_existing=True)).scalar_one_or_none()
    if locked is None or not _reusable_list(session, project_id, original):
        return 0
    table = RunQuestion.__table__
    wanted = [literal(clone.id), *(table.c[name] for name in _COPIED_COLUMNS)]
    rows = (RunQuestion.project_id == project_id, RunQuestion.run_id == original.id)
    session.execute(insert(RunQuestion).from_select(
        ["run_id", *_COPIED_COLUMNS], select(*wanted).where(*rows).order_by(RunQuestion.ordinal)))
    # The rows are counted, not read from the INSERT: some drivers report -1 as the row count of an INSERT from SELECT.
    copied = int(session.execute(select(func.count()).select_from(RunQuestion).where(
        RunQuestion.project_id == project_id, RunQuestion.run_id == clone.id)).scalar_one())
    if not copied:
        return 0
    target = aliased(RunQuestion)
    links = session.execute(select(RunQuestion.ordinal, target.ordinal).join(
        target, RunQuestion.duplicate_of_id == target.id).where(*rows, target.run_id == original.id)).all()
    if links:
        clone_ids = dict(session.execute(select(RunQuestion.ordinal, RunQuestion.id).where(
            RunQuestion.project_id == project_id, RunQuestion.run_id == clone.id)).all())
        marks = [{"id": clone_ids[ordinal], "duplicate_of_id": clone_ids[of]}
                 for ordinal, of in links if ordinal in clone_ids and of in clone_ids]
        if marks:
            session.execute(update(RunQuestion), marks)
    extraction = original.progress["extraction"]
    # Only review_pending marks a list nobody confirmed yet. A cancelled or failed original keeps the default
    # of a clone: it skips the review, even when the original stopped before its Confirm.
    unconfirmed = {REVIEW_FLAG: True} if original.status == lifecycle.REVIEW_PENDING else {}
    clone.progress = {**(clone.progress or {}), **unconfirmed, "extraction": {
        "files_done": list(extraction["files_done"]), "skipped": list(extraction.get("skipped") or []),
        "skipped_total": int(extraction.get("skipped_total", 0)), "questions": copied, "copied_from": original.id}}
    clone.language, clone.review_language = original.language, original.review_language
    clone.review_group_contexts = dict(original.review_group_contexts or {})
    session.flush()
    return copied
