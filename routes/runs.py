#!/usr/bin/python3
# coding=utf-8

"""Run lifecycle routes (M1): files, start, resume, pause, cancel, answers, exports.

``start`` and ``resume`` capture the caller's platform session and store it encrypted on
the run (PLAN.md §9.6); the worker uses it for every platform call of that run and the
runner deletes it on a terminal state.
"""

import re

import flask
from sqlalchemy import case, func, select

from pylon.core.tools import log, web

from ..core.contexts.join import clamp_limit
from ..core.contexts.service import (
    COPY_PREFIX, AttachRefused, ContextError, config_deleted_contexts, get_live_config, latest_config_version,
    set_question_contexts, validate_context_ids,
)
from ..core.crypto import CredentialError
from ..core.db.base import as_utc, utcnow
from ..core.db.models import ConfigVersion, Run, RunAnswer, RunEvent, RunExport, RunQuestion, Source, SourceSync, SourceSyncItem
from ..core.db.scoped import new_scoped, scoped_get, scoped_select
from ..core.export.service import EXPORT_CONTENT_TYPE, build_workbook, create_export, export_to_dict
from ..core.extraction.questions import LANG_CODE_RE
from ..core.configs.service import config_labels
from ..core.pipeline.answering import CONFIG_SETTING_KEYS, config_answer_settings
from ..core.pipeline.config_check import REVIEW_HELD
from ..core.pipeline.runtime import runs_bucket, settings_map
from ..core.pipeline.stages import REVIEW_FLAG
from ..core.platform.errors import NotFound, PlatformError
from ..core.runs import lifecycle, review
from ..core.runs.history import MAX_SEARCH_CHARS, file_names_of
from ..core.runs.leasing import cancel_if_unleased, queue_position
from ..core.runs.serialize import MAX_NAME_LENGTH, clamp_page, run_to_dict
from ..core.sources.service import DECISION_LAST_INDEX, DECISION_LEFT_OUT, DECISION_SYNC_FAILED
from ..web.auth import current_actor
from ..web.platform import NoSession, current_session_material
from .api import _error, _json_body, add_language_changed_at
from .sources import _platform, _platform_error

MAX_RUN_FILE_BYTES = 50 * 1024 * 1024
MAX_RUN_FILES = 10
# the route checks the name only; the worker checks the bytes of a PDF or screenshot before it reads them
RUN_FILE_EXTENSIONS = (".xlsx", ".docx", ".pdf", ".png", ".jpg", ".jpeg")
# no detected language yet, or the detection may still overwrite the user's choice
LANGUAGE_LOCKED_STATUSES = frozenset({lifecycle.DRAFT, lifecycle.QUEUED, lifecycle.SYNCING, lifecycle.EXTRACTING})
ANSWER_STATUSES = frozenset({"answered", "suggested", "not_found", "error"})


def run_or_404(session, actor, run_id):
    run = scoped_get(session, Run, actor.project_id, run_id)
    if run is None:
        flask.abort(_error(404, "not found"))
    return run


def review_refusal(exc: review.ReviewRefused):
    """The answer to a refused review call; a 409 of another editor's lock names that editor, and a 409 of a stale
    write carries the current revision, which may be 0, so it is tested with ``is not None``."""
    extra = {"editor": exc.editor} if exc.editor else {}
    if exc.revision is not None:
        extra["revision"] = exc.revision
    return _error(exc.status, exc.message, **extra)


def seen_revision() -> int | None:
    """The ``revision`` query value as a number, or ``None`` when it is missing or is not one to ten ASCII digits.

    ``re.fullmatch`` with ``[0-9]`` and not ``str.isdigit``: ``isdigit`` accepts characters such as ``²`` that
    ``int`` cannot read, and that would end as a 500. Ten digits keep the number far from any overflow."""
    value = flask.request.args.get("revision", "")
    return int(value) if re.fullmatch(r"[0-9]{1,10}", value) else None


def review_editor_name(module, actor, run_id) -> str | None:
    """The name to store with the caller's review lock, read before the transaction that takes the lock, so the
    platform call (up to its timeout) never holds the row lock. A live holder keeps its stored name without a call;
    a run that is not in review gets ``None``, because ``review.claim`` refuses it anyway."""
    with module.session_factory() as session:
        run = run_or_404(session, actor, run_id)
        if run.status != lifecycle.REVIEW_PENDING:
            return None
        if review.lock_live(run, utcnow()) and run.review_editor_id == actor.user_id:
            return run.review_editor_name
    return module.user_name_of(actor.user_id) or review.editor_label(actor.user_id)


def _event(session, actor, run, message, stage=None, **data):
    session.add(new_scoped(RunEvent, actor.project_id, run_id=run.id, ts=utcnow(), message=message, stage=stage,
                           data={"user_id": actor.user_id, **data}))


def _capture_credential(module, actor, run):
    """Store the caller's session for the worker; 401 when the request carries none."""
    box = module.credential_box()
    if box is None:
        flask.abort(_error(503, "run credentials are not configured on this installation"))
    try:
        run.worker_credential = box.seal(current_session_material())
    except NoSession:
        flask.abort(_error(401, "no platform session; sign in to ELITEA again"))
    except CredentialError as exc:
        flask.abort(_error(400, str(exc)))


def _body(session, actor, run):
    exports = session.execute(scoped_select(RunExport, actor.project_id, RunExport.run_id == run.id)
                              .order_by(RunExport.id.desc())).scalars().all()
    body = run_to_dict(run, exports=[export_to_dict(e) for e in exports],
                       queue_position=queue_position(session, run, utcnow()), with_skipped=True,
                       **config_labels(session, actor.project_id, [run]).get(run.id, {}))
    add_language_changed_at(session, actor.project_id, run.id, body)
    return body


def _continue_after_clarification(module, session, actor, run):
    """Continue of a run in ``waiting_clarification``; the row lock is held by the caller. The run pins the latest
    version of its config (the answers live there) and goes back to the config check, which runs again and may ask
    again. 409 for a cancel flag, a deleted config or context, or sources that differ from the run's own."""
    if run.cancel_requested:
        return _error(409, "a cancel was requested for this run")
    config = get_live_config(session, actor.project_id, run.config_id) if run.config_id is not None else None
    if config is None:
        return _error(409, "the config of this run was deleted")
    version = latest_config_version(session, actor.project_id, config)
    if version is None:
        return _error(409, "the config of this run has no version")
    if version.sources and sorted(int(i) for i in version.sources) != sorted(int(i) for i in run.source_ids or []):
        return _error(409, "the sources of the config changed; create a new run")
    if config_deleted_contexts(session, actor.project_id, version):
        return _error(409, "a context of the config was deleted; fix the config first")
    _capture_credential(module, actor, run)
    run.config_version_id = version.id
    run.settings_snapshot = {**(run.settings_snapshot or {}), **config_answer_settings(version.answer_settings)}
    run.status = lifecycle.CHECKING_CONFIG
    run.stage = lifecycle.CHECKING_CONFIG
    run.queued_at = utcnow()
    run.error = None
    _event(session, actor, run, "run continued after clarifications", config_version=version.version)
    session.commit()
    log.info("project %s: run %s continued after clarifications by user %s", actor.project_id, run.id, actor.user_id)
    return _body(session, actor, run), 202


class Route:
    @web.route("/backend/runs/<int:run_id>/files", methods=["POST"])
    def api_run_files(self, run_id):
        """Register questionnaire files the browser uploaded to the run bucket (see routes/sources.py
        for why uploads do not pass through this API): ``{"files": [{"name", "size"}]}``."""
        actor = current_actor()
        payload = _json_body()
        if (not isinstance(payload, dict) or set(payload) != {"files"} or not isinstance(payload["files"], list)
                or not payload["files"]):
            return _error(400, 'body must be {"files": [{"name": ...}]}')
        names = []
        for item in payload["files"]:
            name = item.get("name") if isinstance(item, dict) else None
            if (not isinstance(name, str) or not name.strip() or not name.lower().endswith(RUN_FILE_EXTENSIONS)
                    or "/" in name or "\\" in name or ".." in name or len(name) > 255):
                return _error(400, f"{name!r}: only plain .xlsx, .docx, .pdf, .png, .jpg and .jpeg file names are accepted")
            names.append(name.strip())
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            if run.status != lifecycle.DRAFT:
                return _error(409, "files can only be added to a draft run")
            existing = [f for f in (run.files or []) if f.get("name") not in names]
            if len(existing) + len(names) > MAX_RUN_FILES:
                return _error(400, f"at most {MAX_RUN_FILES} files per run")
            bucket = runs_bucket(actor.project_id)
            try:
                present = {f.get("name"): f for f in _platform(self).list_artifacts(actor.project_id, bucket)}
            except NotFound:
                present = {}
            except PlatformError as exc:
                return _platform_error(exc)
            for name in names:
                key = f"runs/{run.id}/input/{name}"
                if key not in present:
                    return _error(400, f"{name} was not uploaded to the run bucket")
                size = present[key].get("size")
                if isinstance(size, (int, float)) and size > MAX_RUN_FILE_BYTES:
                    return _error(413, f"{name} is larger than {MAX_RUN_FILE_BYTES // (1024 * 1024)} MB")
                existing.append({"name": name, "size": size, "key": key, "bucket": bucket})
                _event(session, actor, run, f"file added: {name}", size=size)
            run.files = existing
            run.file_names = file_names_of(existing) or None
            session.commit()
            body = _body(session, actor, run)
        return body, 201

    @web.route("/backend/runs/<int:run_id>/start", methods=["POST"])
    def api_run_start(self, run_id):
        """Start a draft run, or confirm the questions of a run in review. Confirm needs the ``revision`` of the
        caller's last read of the review, like a review write, but does not add to it. A draft start ignores it."""
        actor = current_actor()
        # Before the session opens: the lookup is an RPC that can wait for its timeout and must not hold a transaction.
        starter_name = self.user_name_of(actor.user_id)
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            if run.status == lifecycle.REVIEW_PENDING:
                # The row lock orders Confirm against a review write that takes the review lock at the same moment.
                session.refresh(run, with_for_update=True)
            after_review = run.status == lifecycle.REVIEW_PENDING
            if run.status != lifecycle.DRAFT and not after_review:
                return _error(409, f"run is {run.status}")
            if after_review:
                try:
                    review.confirm_check(session, actor.project_id, run, actor.user_id, utcnow(), seen_revision())
                except review.ReviewRefused as exc:
                    return review_refusal(exc)
            if not after_review and not run.files:
                return _error(400, "add at least one file first")
            config_version = None
            if not after_review:
                # The first start pins the config version; a later config edit does not move the run.
                # The pin comes first because the sources of the version decide the source checks below.
                if run.config_id is not None:
                    config = get_live_config(session, actor.project_id, run.config_id)
                    if config is None:
                        return _error(409, "the config of this run was deleted")
                    if run.relation != lifecycle.CLONE_RELATION and run.config_version_id is None:
                        # A clone keeps the version of its original (also an empty pin: version 0 has no row), and a
                        # run made from a chosen version keeps that one.
                        pinned = latest_config_version(session, actor.project_id, config)
                        run.config_version_id = pinned.id if pinned else None
                        if pinned is not None and pinned.sources:
                            run.source_ids = [int(source_id) for source_id in pinned.sources]
                if run.config_version_id is not None:
                    config_version = scoped_get(session, ConfigVersion, actor.project_id, run.config_version_id)
                    if config_deleted_contexts(session, actor.project_id, config_version):
                        return _error(409, "a context of the config was deleted; fix the config first")
            if not run.source_ids:
                return _error(400, "pick at least one source")
            sources = session.execute(scoped_select(Source, actor.project_id, Source.id.in_(run.source_ids),
                                                    Source.is_deleted.is_(False))).scalars().all()
            if len(sources) != len(run.source_ids):
                return _error(400, "one of the sources no longer exists")
            if config_version is not None:
                # A value the version holds wins; a clone keeps the value its original froze for a key the version lacks.
                run.settings_snapshot = {**(run.settings_snapshot or {}), **config_answer_settings(config_version.answer_settings)}
            _capture_credential(self, actor, run)
            if after_review:
                # Both fields: the stage runner resumes at the stage named in run.stage, not at the status alone.
                run.status = lifecycle.CHECKING_CONFIG
                run.stage = lifecycle.CHECKING_CONFIG
                # Confirm was given: the check lets the run through, also when the catalog changed since the hold.
                # A new dict, so the JSON column sees the change.
                run.progress = {**(run.progress or {}), REVIEW_HELD: True}
            else:
                run.status = lifecycle.QUEUED
            run.queued_at = utcnow()
            # A failed lookup (None) keeps the name stored for the same user; another user gets the new value, also None.
            if starter_name is not None or run.started_by != actor.user_id:
                run.started_by_name = starter_name
            run.started_by = actor.user_id
            run.pause_reason = None
            run.error = None
            _event(session, actor, run, "answering started after review" if after_review else "run started")
            session.commit()
            body = _body(session, actor, run)
        log.info("project %s: run %s started by user %s", actor.project_id, run_id, actor.user_id)
        return body, 202

    @web.route("/backend/runs/<int:run_id>/clone", methods=["POST"])
    def api_run_clone(self, run_id):
        """A new draft run with the files, sources, extra context, config version, model settings and answer settings
        of a settled run: ``{"review_questions"?: bool}``, no body allowed. The original is only read. The new run points to the
        stored input objects of the original, so no platform call runs here. A reviewed list of the original is copied
        into the clone (``review.copy_question_list``), so the clone does not extract again. The clone stops in review
        before it answers when the body asks for it, or when the original still waits in review (its list was never
        confirmed)."""
        actor = current_actor()
        payload = _json_body() if flask.request.content_length else {}
        if not isinstance(payload, dict) or set(payload) - {"review_questions"} or not isinstance(
                payload.get("review_questions", False), bool):
            return _error(400, 'body must be empty or {"review_questions": true|false}')
        # Before the session opens: the lookup is an RPC that can wait for its timeout and must not hold a transaction.
        starter_name = self.user_name_of(actor.user_id)
        with self.session_factory() as session:
            original = run_or_404(session, actor, run_id)
            if original.status not in lifecycle.CLONABLE:
                return _error(409, "a run can be cloned only when it is finished, failed, cancelled or waiting for review")
            if original.queued_at is None:
                return _error(409, "a run that never started cannot be cloned")
            sources = session.execute(scoped_select(Source, actor.project_id, Source.id.in_(original.source_ids or []),
                                                    Source.is_deleted.is_(False))).scalars().all()
            if len(sources) != len(original.source_ids or []):
                return _error(409, "a source of this run was deleted; create a new run")
            recorded = original.settings_snapshot or {}
            clone = new_scoped(
                Run, actor.project_id, name=(COPY_PREFIX + original.name)[:MAX_NAME_LENGTH], status=lifecycle.DRAFT,
                parent_run_id=original.id, cloned_from_id=original.id, relation=lifecycle.CLONE_RELATION,
                started_by=actor.user_id, started_by_name=starter_name,
                files=[dict(item) for item in original.files or []], file_names=original.file_names,
                source_ids=list(original.source_ids or []),
                extra_context=original.extra_context, config_id=original.config_id,
                config_version_id=original.config_version_id,
                # The two answer settings too: a version that holds none was answered with the live values of that
                # time, and a later admin change must not move the clone.
                settings_snapshot={key: recorded[key] for key in (*lifecycle.CLONED_SETTING_KEYS, *CONFIG_SETTING_KEYS)
                                   if key in recorded},
                progress={REVIEW_FLAG: True} if payload.get("review_questions") else {})
            session.add(clone)
            session.flush()
            _event(session, actor, clone, f"run created as a clone of #{original.id}", parent_run_id=original.id)
            copied = review.copy_question_list(session, actor.project_id, original, clone)
            if copied:
                _event(session, actor, clone, f"{copied} questions copied from #{original.id}", parent_run_id=original.id)
            session.commit()
            body = _body(session, actor, clone)
        log.info("project %s: run %s cloned from run %s by user %s", actor.project_id, body["id"], run_id, actor.user_id)
        return body, 201

    @web.route("/backend/runs/<int:run_id>/resume", methods=["POST"])
    def api_run_resume(self, run_id):
        actor = current_actor()
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            if run.status not in (lifecycle.PAUSED, lifecycle.FAILED):
                return _error(409, f"run is {run.status}, only paused or failed runs resume")
            if run.lease_until is not None and as_utc(run.lease_until) > utcnow():
                return _error(409, "the run is still held by a worker; try again in a minute")
            if run.cancel_requested:
                # A cancel requested earlier wins over Resume: finish the run as cancelled (answers kept).
                run.status = lifecycle.CANCELLED
                run.finished_at = utcnow()
                run.worker_credential = None
                _event(session, actor, run, "resume refused: a cancel was requested; run cancelled")
                session.commit()
                return _error(409, "a cancel was requested for this run; it is now cancelled")
            _capture_credential(self, actor, run)
            target = run.stage if run.stage in lifecycle.WORKER_STAGES else lifecycle.QUEUED
            run.status = target
            run.queued_at = utcnow()        # a resumed run takes its place at the end of the line
            run.pause_reason = None
            run.error = None
            _event(session, actor, run, f"run resumed at {run.stage or 'start'}")
            session.commit()
            body = _body(session, actor, run)
        return body, 202

    @web.route("/backend/runs/<int:run_id>/continue", methods=["POST"])
    def api_run_continue(self, run_id):
        """Go on after a source failed to sync: each failed source keeps its last index (``last_index``) or, with no
        usable index, is left out (``left_out``), and the run answers from the rest. The run is marked stale.
        A run that waits for clarification goes on at the config check with the latest version of its config, where
        the answers are saved; the check runs again and may ask again."""
        actor = current_actor()
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            # The row lock orders Continue against a Cancel that arrives at the same moment.
            session.refresh(run, with_for_update=True)
            if run.status == lifecycle.WAITING_CLARIFICATION:
                return _continue_after_clarification(self, session, actor, run)
            if run.status != lifecycle.WAITING_USER:
                return _error(409, f"run is {run.status}, only a run that waits for you continues")
            if run.cancel_requested:
                return _error(409, "a cancel was requested for this run")
            snapshot = {key: dict(entry) if isinstance(entry, dict) else entry
                        for key, entry in (run.sources_snapshot or {}).items()}
            for entry in snapshot.values():
                if isinstance(entry, dict) and entry.get("decision") == DECISION_SYNC_FAILED:
                    if entry.get("reusable"):
                        entry["decision"] = DECISION_LAST_INDEX
                    else:
                        entry.update(decision=DECISION_LEFT_OUT, index_name=None)
            if not any(isinstance(entry, dict) and entry.get("index_name")
                       and entry.get("decision") not in (DECISION_SYNC_FAILED, DECISION_LEFT_OUT)
                       for entry in snapshot.values()):
                return _error(409, "no source of this run has an index to answer from")
            _capture_credential(self, actor, run)
            run.sources_snapshot = snapshot
            run.stale_sources = True
            run.status = lifecycle.EXTRACTING
            run.stage = lifecycle.EXTRACTING
            run.queued_at = utcnow()
            run.error = None
            _event(session, actor, run, "run continued with the sources that have an index")
            session.commit()
            body = _body(session, actor, run)
        log.info("project %s: run %s continued by user %s", actor.project_id, run_id, actor.user_id)
        return body, 202

    @web.route("/backend/runs/<int:run_id>/pause", methods=["POST"])
    def api_run_pause(self, run_id):
        actor = current_actor()
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            if run.status not in lifecycle.WORKER_STAGES and run.status != lifecycle.QUEUED:
                return _error(409, f"run is {run.status}")
            if run.status == lifecycle.QUEUED:
                run.status = lifecycle.PAUSED
            run.pause_reason = "user"       # the answering stage checks this flag between batches
            _event(session, actor, run, "pause requested")
            session.commit()
            body = _body(session, actor, run)
        return body, 202

    @web.route("/backend/runs/<int:run_id>/cancel", methods=["POST"])
    def api_run_cancel(self, run_id):
        actor = current_actor()
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            if lifecycle.is_terminal(run.status):
                return _error(409, f"run is {run.status}")
            if run.status in lifecycle.USER_DRIVEN:
                run.status = lifecycle.CANCELLED
                run.finished_at = utcnow()
                run.worker_credential = None
            elif run.status == lifecycle.QUEUED and cancel_if_unleased(session, run.id, utcnow()):
                # No worker holds the run, so nobody is left to honour a cancel request: it ends now.
                session.refresh(run)
            else:
                run.cancel_requested = True      # the worker cancels at the next checkpoint
            _event(session, actor, run, "cancel requested")
            session.commit()
            body = _body(session, actor, run)
        return body, 202

    @web.route("/backend/runs/<int:run_id>/questions/<int:question_id>/contexts", methods=["PUT"])
    def api_run_question_contexts(self, run_id, question_id):
        """Attach contexts to one question before answering starts: ``{"context_ids": [id]}``. While the questions
        are in review the call takes the review lock and needs the ``revision`` of the caller's last read like every
        review write, so the one-editor rule has no side door; an accepted change adds 1 to the revision. Outside
        review it needs no revision. The run row is locked before the status decides which of the two applies, so
        the worker that parks the run in review cannot slip in between."""
        actor = current_actor()
        try:
            context_ids = validate_context_ids(_json_body())
        except ContextError as exc:
            return _error(400, str(exc))
        seen = seen_revision()
        name = review_editor_name(self, actor, run_id)
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            session.refresh(run, with_for_update=True)
            in_review = run.status == lifecycle.REVIEW_PENDING
            if in_review:
                try:
                    review.claim(session, actor.project_id, run.id, actor.user_id, name, utcnow())
                    review.check_revision(run, seen)
                except review.ReviewRefused as exc:
                    session.rollback()
                    return review_refusal(exc)
            question = scoped_get(session, RunQuestion, actor.project_id, question_id)
            if question is None or question.run_id != run.id:
                return _error(404, "not found")
            limit = clamp_limit(settings_map(session, actor.project_id).get("context.max_chars_per_question"))
            try:
                set_question_contexts(session, actor.project_id, run, question, context_ids, limit)
            except ContextError as exc:
                session.rollback()
                return _error(400, str(exc))
            except AttachRefused:
                session.rollback()
                return _error(409, "answering has started")
            if in_review:
                review.bump_revision(run)
            session.commit()
            session.refresh(question)
            body = question_dict(question)
        return body

    @web.route("/backend/runs/<int:run_id>/contexts", methods=["GET"])
    def api_run_contexts(self, run_id):
        """The context texts the run used; empty until answering starts."""
        actor = current_actor()
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            return dict(run.context_snapshot or {})

    @web.route("/backend/runs/<int:run_id>/sources/<int:source_id>/items", methods=["GET"])
    def api_run_source_items(self, run_id, source_id):
        """The items and versions one source had in the sync the run used, one page at a time.

        ``listed`` is false when no list exists for that sync: the source is not synced into the run yet, it is an
        Other toolkit source (no catalog), or its sync is older than the item lists. The page is then empty.
        """
        actor = current_actor()
        limit, offset = clamp_page(flask.request.args.get("limit"), flask.request.args.get("offset"))
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            if source_id not in {int(s) for s in run.source_ids or []}:
                return _error(404, "the run does not use this source")
            entry = (run.sources_snapshot or {}).get(str(source_id)) or {}
            sync_id = entry.get("sync_id")
            body = {"sync_id": sync_id, "decision": entry.get("decision"), "listed": False, "total": 0,
                    "limit": limit, "offset": offset, "items": []}
            sync = scoped_get(session, SourceSync, actor.project_id, sync_id) if isinstance(sync_id, int) else None
            if sync is None or sync.source_id != source_id or not (sync.report or {}).get("items_recorded"):
                return body
            stmt = scoped_select(SourceSyncItem, actor.project_id, SourceSyncItem.sync_id == sync.id)
            total = session.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
            rows = session.execute(stmt.order_by(SourceSyncItem.name, SourceSyncItem.id).limit(limit).offset(offset)
                                   ).scalars().all()
            body.update(listed=True, total=int(total),
                        items=[{"key": r.item_key, "name": r.name, "version": r.version, "url": r.url} for r in rows])
        return body

    @web.route("/backend/runs/<int:run_id>/language", methods=["POST"])
    def api_run_language(self, run_id):
        """Change the run language after extraction. It writes ``run.language`` and one run event only:
        ``run.progress`` has one writer (the worker that holds the lease), so the route never touches it.

        While the questions are in review it writes ``run.review_language`` only, so the label of the review changes
        and the Excel and the answering keep the language that extraction found. It is a review write like the
        others: it takes the review lock, needs the ``revision`` of the caller's last read and adds 1 to the revision,
        also for the code that is already set. The lock comes first, so another editor's lock answers 409 with the
        editor even when the revision is missing. Outside review it needs neither. The run row is locked before the
        status decides which of the two applies."""
        actor = current_actor()
        payload = _json_body()
        code = payload.get("language") if isinstance(payload, dict) and set(payload) == {"language"} else None
        code = code.strip().lower() if isinstance(code, str) else ""
        if not LANG_CODE_RE.match(code):
            return _error(400, 'body must be {"language": "<2 or 3 letter language code>"}')
        seen = seen_revision()
        name = review_editor_name(self, actor, run_id)
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            session.refresh(run, with_for_update=True)
            if run.status in LANGUAGE_LOCKED_STATUSES or not (run.progress or {}).get("total"):
                return _error(409, "the language can be changed after the questions are extracted")
            in_review = run.status == lifecycle.REVIEW_PENDING
            if in_review:
                try:
                    review.claim(session, actor.project_id, run.id, actor.user_id, name, utcnow())
                    review.check_revision(run, seen)
                except review.ReviewRefused as exc:
                    session.rollback()
                    return review_refusal(exc)
            shown = (run.review_language or run.language) if in_review else run.language
            if shown != code:
                _event(session, actor, run, f"language changed from {shown or 'unknown'} to {code}",
                       stage="review_language" if in_review else "language", old=shown, new=code)
                if in_review:
                    run.review_language = code
                else:
                    run.language = code
            if in_review:
                review.bump_revision(run)
            if in_review or shown != code:
                session.commit()
            body = _body(session, actor, run)
        log.info("project %s: run %s language set to %s by user %s", actor.project_id, run_id, code, actor.user_id)
        return body

    @web.route("/backend/runs/<int:run_id>/answers", methods=["GET"])
    def api_run_answers(self, run_id):
        actor = current_actor()
        args = flask.request.args
        limit, offset = clamp_page(args.get("limit"), args.get("offset"))
        status = args.get("status")
        if status and status not in ANSWER_STATUSES | {"pending"}:
            return _error(400, "unknown status")
        group = args.get("group") or None
        query = (args.get("q") or "").strip()[:MAX_SEARCH_CHARS] or None
        order = args.get("order") or "question"
        if order not in ("question", "recent"):
            return _error(400, "order must be question or recent")
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            base = (scoped_select(RunQuestion, actor.project_id, RunQuestion.run_id == run.id)
                    .outerjoin(RunAnswer, (RunAnswer.run_question_id == RunQuestion.id) & RunAnswer.is_final.is_(True)))
            criteria = []
            if group:
                criteria.append(RunQuestion.group == group)
            if query:
                like = f"%{query}%"
                criteria.append(RunQuestion.text_original.ilike(like) | RunAnswer.answer_en.ilike(like)
                                | RunQuestion.client_number.ilike(like))
            if status == "pending":
                # An excluded row is never answered, so it is not waiting for an answer either.
                criteria.extend((RunAnswer.id.is_(None), RunQuestion.excluded_by_user.is_(False)))
            elif status:
                criteria.append(RunAnswer.status == status)
            if order == "recent":
                criteria.append(RunAnswer.id.is_not(None))      # newest answers first; pending rows have none
            stmt = base.where(*criteria) if criteria else base
            total = session.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
            ordering = (RunAnswer.created_at.desc(), RunAnswer.id.desc()) if order == "recent" else (RunQuestion.ordinal,)
            rows = session.execute(stmt.order_by(*ordering).limit(limit).offset(offset)).scalars().all()
            answers = {a.run_question_id: a for a in session.execute(
                select(RunAnswer).where(RunAnswer.run_question_id.in_([r.id for r in rows]), RunAnswer.is_final.is_(True))
            ).scalars()} if rows else {}
            counts = {k: 0 for k in ("answered", "suggested", "not_found", "error", "pending")}
            for st, n in session.execute(
                select(RunAnswer.status, func.count()).where(RunAnswer.run_id == run.id, RunAnswer.is_final.is_(True))
                .group_by(RunAnswer.status)):
                counts[st] = int(n)
            total_questions, excluded = session.execute(
                scoped_select(RunQuestion, actor.project_id, RunQuestion.run_id == run.id).with_only_columns(
                    func.count(),
                    func.coalesce(func.sum(case((RunQuestion.excluded_by_user.is_(True), 1), else_=0)), 0))).one()
            answered = sum(v for k, v in counts.items() if k != "pending")
            counts["excluded"] = int(excluded)
            counts["pending"] = max(0, int(total_questions) - int(excluded) - answered)
            groups = [g for (g,) in session.execute(
                select(RunQuestion.group).where(RunQuestion.run_id == run.id, RunQuestion.project_id == actor.project_id)
                .distinct().order_by(RunQuestion.group)) if g]
            items = [{"question": question_dict(r), "answer": _answer_dict(answers.get(r.id))} for r in rows]
        return {"items": items, "total": int(total), "limit": limit, "offset": offset, "counts": counts, "groups": groups}

    @web.route("/backend/runs/<int:run_id>/exports", methods=["GET"])
    def api_run_exports(self, run_id):
        actor = current_actor()
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            rows = session.execute(scoped_select(RunExport, actor.project_id, RunExport.run_id == run.id)
                                   .order_by(RunExport.id.desc())).scalars().all()
            return {"items": [export_to_dict(e) for e in rows]}

    @web.route("/backend/runs/<int:run_id>/exports", methods=["POST"])
    def api_run_export_create(self, run_id):
        actor = current_actor()
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            if run.status == lifecycle.DRAFT:
                return _error(409, "the run has not started")
            try:
                export = create_export(session, _platform(self), actor.project_id, run)
                _event(session, actor, run, "export created", export_id=export.id)
                session.commit()
            except PlatformError as exc:
                session.rollback()
                return _platform_error(exc)
            body = export_to_dict(export)
        return body, 201

    @web.route("/backend/runs/<int:run_id>/exports/<int:export_id>/download", methods=["GET"])
    def api_run_export_download(self, run_id, export_id):
        actor = current_actor()
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            export = scoped_get(session, RunExport, actor.project_id, export_id)
            if export is None or export.run_id != run.id:
                return _error(404, "not found")
            key = export.artifact_key
        try:
            data = _platform(self).download_artifact(actor.project_id, runs_bucket(actor.project_id), key)
        except NotFound:
            return _error(404, "export file is gone")
        except PlatformError as exc:
            return _platform_error(exc)
        return _xlsx_response(data, key.rsplit("/", 1)[-1])

    @web.route("/backend/runs/<int:run_id>/workbook", methods=["GET"])
    def api_run_workbook(self, run_id):
        """Excel file of the run as it stands now, built in memory and never stored. A viewer
        uses it when no export exists: the platform refuses a file write to that role."""
        actor = current_actor()
        with self.session_factory() as session:
            run = run_or_404(session, actor, run_id)
            if run.status == lifecycle.DRAFT:
                return _error(409, "the run has not started")
            built = build_workbook(session, actor.project_id, run)
        if not built.row_count:
            return _error(409, "the run has no questions yet")
        return _xlsx_response(built.data, built.filename)


def _xlsx_response(data: bytes, filename: str):
    response = flask.make_response(data, 200)
    response.headers["Content-Type"] = EXPORT_CONTENT_TYPE
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    return response


def question_dict(q: RunQuestion) -> dict:
    """The JSON of a question. A row of the review list also names the contexts of its versions (``context_ids``);
    a row that was read another way does not have them, so the key is left out instead of being sent empty."""
    row = {"id": q.id, "ordinal": q.ordinal, "client_number": q.client_number, "number_generated": q.number_generated,
           "text_original": q.text_original, "text_english": q.text_english, "group": q.group,
           "file_context": q.file_context, "location": q.location, "excluded_by_user": q.excluded_by_user,
           "duplicate_of_id": q.duplicate_of_id, "context_version_ids": list(q.context_version_ids or []),
           "note": q.note, "review_state": q.review_state}
    if hasattr(q, "context_ids"):
        row["context_ids"] = q.context_ids
    return row


def _answer_dict(a: RunAnswer | None) -> dict | None:
    if a is None:
        return None
    return {"id": a.id, "attempt": a.attempt, "status": a.status, "answer_en": a.answer_en, "answer_local": a.answer_local,
            "not_found_reason": a.not_found_reason, "references": a.references, "flags": a.flags,
            "search_step": a.search_step, "queries": a.queries, "model": a.model, "error": a.error,
            "duration_ms": a.duration_ms, "created_at": a.created_at.isoformat() if a.created_at else None}
