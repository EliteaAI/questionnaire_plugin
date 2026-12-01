"""Question review routes: the list of extracted questions of a run in ``review_pending``, the one-editor lock,
and the changes before Confirm (``POST /backend/runs/<id>/start``).

Reads answer in every status and carry the review ``revision``. Each write takes or renews the review lock in its
own transaction and is refused with 409 when the questions are confirmed or another editor holds a live lock. A
change must also send ``?revision=`` from its last read: a missing or malformed value answers 400, a value other
than the current one answers 409, and each accepted change adds 1. The domain rules live in
``core/runs/review.py``."""

import re

import flask
from pylon.core.tools import log, web

from ..core.db.base import utcnow
from ..core.extraction.questions import MAX_GROUP_CHARS
from ..core.runs import review
from ..core.runs.serialize import clamp_page
from ..core.sources.service import MAX_FILE_NAME
from ..web.auth import current_actor
from .api import _error, _json_body
from .runs import (
    MAX_SEARCH_CHARS,
    question_dict,
    review_editor_name,
    review_refusal,
    run_or_404,
)

RUN = "/backend/runs/<int:run_id>/review"


def _seen_revision() -> int | None:
    """The ``revision`` query value as a number, or ``None`` when it is missing or is not one to ten ASCII digits.

    ``re.fullmatch`` with ``[0-9]`` and not ``str.isdigit``: ``isdigit`` accepts characters such as ``²`` that
    ``int`` cannot read, and that would end as a 500. Ten digits keep the number far from any overflow."""
    value = flask.request.args.get("revision", "")
    return int(value) if re.fullmatch(r"[0-9]{1,10}", value) else None


def _write(module, run_id: int, action: str, change, status: int = 200, needs_revision: bool = True):
    """Take or renew the lock, run ``change(session, project_id, run)`` and commit; a refusal rolls back all of it.

    With ``needs_revision`` the revision of the caller's last read is checked after the lock is taken, so a run
    that is confirmed or held by another editor answers 409 before a missing revision answers 400. An accepted
    change adds 1 before the commit; the lock route passes ``False`` and never changes the revision.

    ``change`` shapes the answer body inside the transaction. The caller reads the JSON body first, so a bad body
    costs no platform call."""
    actor = current_actor()
    seen = _seen_revision()
    name = review_editor_name(module, actor, run_id)
    with module.session_factory() as session:
        try:
            run = review.claim(session, actor.project_id, run_id, actor.user_id, name, utcnow())
            if needs_revision:
                review.check_revision(run, seen)
            body = change(session, actor.project_id, run)
            if needs_revision:
                review.bump_revision(run)
        except review.ReviewRefused as exc:
            session.rollback()
            return review_refusal(exc)
        session.commit()
    log.info("project %s: run %s review %s by user %s", actor.project_id, run_id, action, actor.user_id)
    return body, status


class Route:
    # ------------------------------------------------------------------ reads

    @web.route(RUN, methods=["GET"])
    def api_review(self, run_id):
        """Counts, the filter values, the group contexts, the lock and the top-level ``revision``; a confirmed run
        still answers. The revision is read before the rows, so a change in between can only make it older than the
        counts, which gives a needless 409 on the next write and never an accepted stale one."""
        actor = current_actor()
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            revision = run.review_revision
            body = review.summary(session, actor.project_id, run)
            body["lock"] = review.lock_view(run, actor.user_id, utcnow())
            body["revision"] = revision
        return body

    @web.route(f"{RUN}/questions", methods=["GET"])
    def api_review_questions(self, run_id):
        """One page of the rows and the top-level ``revision``: ``limit``, ``offset``, ``group``, ``file``,
        ``duplicates=1``, ``excluded=1``, ``q``. A filter over its bound or with a NUL character, which PostgreSQL
        cannot compare, is refused with 400."""
        actor = current_actor()
        args = flask.request.args
        limit, offset = clamp_page(args.get("limit"), args.get("offset"))
        group, file, query = args.get("group") or None, args.get("file") or None, args.get("q") or None
        if any("\x00" in (value or "") for value in (group, file, query)):
            return _error(400, "group, file and the search take no NUL character")
        if len(group or "") > MAX_GROUP_CHARS or len(file or "") > MAX_FILE_NAME:
            return _error(400, f"group and file are at most {MAX_GROUP_CHARS} characters")
        if len(query or "") > MAX_SEARCH_CHARS:
            return _error(400, f"the search is at most {MAX_SEARCH_CHARS} characters")
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            revision = run.review_revision
            page = review.list_questions(session, actor.project_id, run, limit=limit, offset=offset, group=group,
                                         file=file, duplicates=args.get("duplicates") == "1",
                                         excluded=args.get("excluded") == "1", q=query)
            items = [question_dict(q) for q in page["items"]]
        return {"items": items, "total": page["total"], "limit": limit, "offset": offset, "revision": revision}

    # ------------------------------------------------------------------ the lock

    @web.route(f"{RUN}/lock", methods=["POST"])
    def api_review_lock(self, run_id):
        """Take or renew the lock; the page of an editor calls it on open and on a timer."""
        return _write(self, run_id, "lock", lambda session, project_id, run: review.lock_view(
            run, current_actor().user_id, utcnow()), needs_revision=False)

    @web.route(f"{RUN}/unlock", methods=["POST"])
    def api_review_unlock(self, run_id):
        """Drop the caller's own lock in any status; another editor's lock stays."""
        actor = current_actor()
        with self.session_factory() as session:
            run_or_404(session, actor, run_id)
            if review.release(session, actor.project_id, run_id, actor.user_id):
                session.commit()
        return "", 204

    # ------------------------------------------------------------------ the changes

    @web.route(f"{RUN}/questions", methods=["POST"])
    def api_review_add(self, run_id):
        payload = _json_body()
        return _write(self, run_id, "add", lambda session, project_id, run: question_dict(
            review.add_question(session, project_id, run, payload)), status=201)

    @web.route(f"{RUN}/questions/<int:question_id>", methods=["PATCH"])
    def api_review_edit(self, run_id, question_id):
        payload = _json_body()
        return _write(self, run_id, "edit", lambda session, project_id, run: question_dict(
            review.edit_question(session, project_id, run, question_id, payload)))

    @web.route(f"{RUN}/delete", methods=["POST"])
    def api_review_delete(self, run_id):
        """A POST, not an HTTP DELETE: the guard keeps DELETE for admins, and editors delete rows."""
        payload = _json_body()
        return _write(self, run_id, "delete", lambda session, project_id, run: {
            "deleted": review.delete_questions(session, project_id, run, payload)})

    @web.route(f"{RUN}/exclude", methods=["POST"])
    def api_review_exclude(self, run_id):
        payload = _json_body()
        return _write(self, run_id, "exclude", lambda session, project_id, run: {
            "updated": review.set_excluded(session, project_id, run, payload, True)})

    @web.route(f"{RUN}/include", methods=["POST"])
    def api_review_include(self, run_id):
        payload = _json_body()
        return _write(self, run_id, "include", lambda session, project_id, run: {
            "updated": review.set_excluded(session, project_id, run, payload, False)})

    @web.route(f"{RUN}/merge", methods=["POST"])
    def api_review_merge(self, run_id):
        payload = _json_body()
        return _write(self, run_id, "merge", lambda session, project_id, run: question_dict(
            review.merge_questions(session, project_id, run, payload)))

    @web.route(f"{RUN}/split", methods=["POST"])
    def api_review_split(self, run_id):
        payload = _json_body()
        return _write(self, run_id, "split", lambda session, project_id, run: {
            "items": [question_dict(q) for q in review.split_question(session, project_id, run, payload)]})

    @web.route(f"{RUN}/contexts", methods=["POST"])
    def api_review_row_contexts(self, run_id):
        payload = _json_body()
        return _write(self, run_id, "row contexts", lambda session, project_id, run: {
            "updated": review.add_row_contexts(session, project_id, run, payload)})

    @web.route(f"{RUN}/group-contexts", methods=["POST"])
    def api_review_group_contexts(self, run_id):
        payload = _json_body()
        return _write(self, run_id, "group contexts", lambda session, project_id, run: review.set_group_contexts(
            session, project_id, run, payload))
