#!/usr/bin/python3
# coding=utf-8

"""REST API of the M0 slice: me, runs, settings. Every handler takes the project
from the guard's actor (never from the body) and goes through the scoped helpers.

The prefix is ``/backend`` because Pylon routes ``/api/`` to its own API app
(``pylon/core/tools/app.py``); through ui_host the browser still sees
``/app/ui_host/questionnaire/api/<project_id>/...`` (the provided_ui named ``api``)."""

import re
import urllib.parse

import flask
from sqlalchemy import case, func, select

from pylon.core.tools import log, web

from ..core.configs.service import config_labels, get_version
from ..core.contexts.service import get_live_config, latest_config_version
from ..core.db.base import utcnow
from ..core.db.models import Run, RunEvent, RunExport, Source
from ..core.db.scoped import new_scoped, scoped_get, scoped_query, scoped_select
from ..core.pipeline.runtime import runs_bucket
from ..core.pipeline.stages import REVIEW_FLAG
from ..core.platform.errors import NotFound, PlatformError
from ..core.runs import lifecycle
from ..core.runs.history import parse_run_filters, run_filter_criteria
from ..core.runs.leasing import queue_position, queue_positions
from ..core.runs.serialize import ValidationFailure, clamp_page, run_to_dict, validate_new_run
from ..core.runs.settings_store import (
    SettingTooLarge, SettingTypeMismatch, UnknownSetting, effective_settings, reset_setting, set_setting,
)
from ..web.auth import current_actor

MAX_JSON_BYTES = 256 * 1024
MAX_STARTERS = 200
_UNSAFE_NAME_CHARS = re.compile(r"[^A-Za-z0-9._ ()+-]")


def _json_body():
    if flask.request.content_length and flask.request.content_length > MAX_JSON_BYTES:
        flask.abort(_error(413, "body too large"))
    payload = flask.request.get_json(silent=True)
    if payload is None:
        flask.abort(_error(400, "expected a JSON body"))
    return payload


def _error(status: int, message: str, **extra):
    """The error body of every route; ``extra`` adds fields, such as the holder of a review lock on a 409."""
    response = flask.jsonify({"ok": False, "error": message, **extra})
    response.status_code = status
    return response


def add_language_changed_at(session, project_id: int, run_id: int, body: dict) -> None:
    """Put the time of the newest user language change of the run into the run body; no key when the user never changed it."""
    event = session.execute(
        scoped_select(RunEvent, project_id, RunEvent.run_id == run_id, RunEvent.stage == "language")
        .order_by(RunEvent.ts.desc(), RunEvent.id.desc()).limit(1)
    ).scalars().first()
    if event is not None:
        body["language_changed_at"] = event.ts.isoformat()


def _file_response(data: bytes, filename: str):
    """An attachment with the headers of ``_xlsx_response`` (routes/runs.py); the type is generic because the file is
    any of the accepted input kinds. The header carries an ASCII fallback and the exact name in the UTF-8 form, so a
    quote, a line break or a non-ASCII letter in the name cannot break out of the header."""
    fallback = _UNSAFE_NAME_CHARS.sub("_", filename) or "file"
    response = flask.make_response(data, 200)
    response.headers["Content-Type"] = "application/octet-stream"
    response.headers["Content-Disposition"] = (
        f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{urllib.parse.quote(filename, safe='')}")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    return response


class Route:
    # ------------------------------------------------------------------ identity

    @web.route("/backend/me", methods=["GET"])
    def api_me(self):
        return current_actor().to_dict()

    # ---------------------------------------------------------------------- runs

    @web.route("/backend/runs", methods=["GET"])
    def api_runs_list(self):
        actor = current_actor()
        limit, offset = clamp_page(flask.request.args.get("limit"), flask.request.args.get("offset"))
        try:
            filters = parse_run_filters(flask.request.args)
        except ValidationFailure as exc:
            return _error(400, exc.message)
        criteria = run_filter_criteria(filters, actor.project_id)
        with self.session_factory() as session:
            base = scoped_select(Run, actor.project_id, *criteria)
            total = session.execute(select(func.count()).select_from(base.subquery())).scalar_one()
            rows = session.execute(
                base.order_by(Run.created_at.desc(), Run.id.desc()).limit(limit).offset(offset)
            ).scalars().all()
            positions = queue_positions(session, list(rows), utcnow())     # one query for the whole page
            labels = config_labels(session, actor.project_id, list(rows))     # one query pair for the whole page
            items = [run_to_dict(run, queue_position=positions.get(run.id), **labels.get(run.id, {})) for run in rows]
        return {"items": items, "total": int(total), "limit": limit, "offset": offset}

    @web.route("/backend/runs/starters", methods=["GET"])
    def api_run_starters(self):
        """The users who started a run of the project, newest first, with the newest name stored for each; ``name`` is
        null when no run of that user has one. Open to every member, like the runs list."""
        actor = current_actor()
        named_run = func.max(case((Run.started_by_name.is_not(None), Run.id)))
        with self.session_factory() as session:
            grouped = session.execute(
                scoped_select(Run, actor.project_id, Run.started_by.is_not(None))
                .with_only_columns(Run.started_by, named_run).group_by(Run.started_by)
                .order_by(func.max(Run.id).desc()).limit(MAX_STARTERS)
            ).all()
            named_ids = [named_id for _user, named_id in grouped if named_id is not None]
            names = dict(session.execute(
                scoped_select(Run, actor.project_id, Run.id.in_(named_ids)).with_only_columns(Run.id, Run.started_by_name)
            ).all()) if named_ids else {}
        return {"items": [{"id": user, "name": names.get(named_id)} for user, named_id in grouped]}

    @web.route("/backend/runs", methods=["POST"])
    def api_runs_create(self):
        actor = current_actor()
        try:
            data = validate_new_run(_json_body())
        except ValidationFailure as exc:
            return _error(400, exc.message)
        # Before the session opens: the lookup is an RPC that can wait for its timeout and must not hold a transaction.
        starter_name = self.user_name_of(actor.user_id)
        with self.session_factory() as session:
            source_ids = data["source_ids"]
            pinned = None
            if data["config_id"] is not None:
                config = get_live_config(session, actor.project_id, data["config_id"])
                if config is None:
                    return _error(400, "unknown config")
                if data["config_version"] is not None:
                    pinned = get_version(session, actor.project_id, config, data["config_version"])
                    if pinned is None:
                        return _error(400, "unknown config version")
                    chosen = pinned
                else:
                    chosen = latest_config_version(session, actor.project_id, config)
                if chosen is not None and chosen.sources:
                    # The run uses what the config version lists; a version with no sources leaves the body sources alone.
                    config_sources = [int(source_id) for source_id in chosen.sources]
                    if source_ids and set(source_ids) != set(config_sources):
                        return _error(400, "the sources come from the config")
                    source_ids = config_sources
            if source_ids:
                found = {s.id for s in session.execute(scoped_select(
                    Source, actor.project_id, Source.id.in_(source_ids), Source.is_deleted.is_(False))).scalars()}
                missing = [i for i in source_ids if i not in found]
                if missing:
                    return _error(400, f"unknown sources: {missing}")
            run = new_scoped(Run, actor.project_id, name=data["name"], extra_context=data["extra_context"],
                             source_ids=source_ids, status=lifecycle.DRAFT, started_by=actor.user_id,
                             config_id=data["config_id"], started_by_name=starter_name,
                             # A version chosen at create stays; with none, the start pins the latest.
                             config_version_id=pinned.id if pinned is not None else None,
                             # Every new run waits for the question review. The body key stays a valid boolean
                             # and is ignored, so an older caller that still sends it gets no 400.
                             progress={REVIEW_FLAG: True})
            session.add(run)
            session.flush()
            session.add(new_scoped(RunEvent, actor.project_id, run_id=run.id, ts=run.created_at,
                                   message="run created", data={"user_id": actor.user_id}))
            try:
                self.platform_client().ensure_bucket(actor.project_id, runs_bucket(actor.project_id))
            except PlatformError as exc:
                session.rollback()
                log.warning("run bucket could not be created: %s", exc.kind)
                return _error(502, f"platform error: {exc.kind}")
            session.commit()
            body = run_to_dict(run, **config_labels(session, actor.project_id, [run]).get(run.id, {}))
        log.info("project %s: run %s created by user %s", actor.project_id, body["id"], actor.user_id)
        return body, 201

    @web.route("/backend/runs/<int:run_id>", methods=["GET"])
    def api_run_get(self, run_id):
        actor = current_actor()
        with self.session_factory() as session:
            run = scoped_get(session, Run, actor.project_id, run_id)
            if run is None:
                return _error(404, "not found")
            events = session.execute(
                scoped_select(RunEvent, actor.project_id, RunEvent.run_id == run.id)
                .order_by(RunEvent.id.desc()).limit(50)
            ).scalars().all()
            exports = session.execute(scoped_select(RunExport, actor.project_id, RunExport.run_id == run.id)
                                      .order_by(RunExport.id.desc())).scalars().all()
            from ..core.export.service import export_to_dict
            body = run_to_dict(run, exports=[export_to_dict(e) for e in exports],
                               queue_position=queue_position(session, run, utcnow()), with_skipped=True,
                               **config_labels(session, actor.project_id, [run]).get(run.id, {}))
            add_language_changed_at(session, actor.project_id, run.id, body)
            body["events"] = [
                {"ts": e.ts.isoformat(), "level": e.level, "stage": e.stage, "message": e.message, "data": e.data}
                for e in reversed(events)
            ]
        return body

    @web.route("/backend/runs/<int:run_id>/files/<int:index>/download", methods=["GET"])
    def api_run_input_download(self, run_id, index):
        """One input file of the run, by its position in ``run.files``. The key comes from the stored entry (an entry
        without one falls back to the input path of its name, as the extract stage does) and the bucket is the
        project's runs bucket, so the request cannot name a path. The files route refuses a file over
        ``MAX_RUN_FILE_BYTES`` (50 MB), so a stored entry is at most that size; the platform client caps any read at
        200 MB."""
        # lean: the file is read into memory, up to 50 MB (MAX_RUN_FILE_BYTES); stream it when the platform client streams
        # A local import: routes/sources.py and routes/runs.py import `_error` from this module.
        from .sources import _platform, _platform_error
        actor = current_actor()
        with self.session_factory() as session:
            run = scoped_get(session, Run, actor.project_id, run_id)
            files = list(run.files or []) if run is not None else []
            entry = files[index] if index < len(files) else None
            if not isinstance(entry, dict):
                return _error(404, "not found")
            name = entry.get("name")
            key = entry.get("key") or (f"runs/{run.id}/input/{name}" if isinstance(name, str) and name else None)
            if not isinstance(key, str):
                return _error(404, "not found")
        filename = name if isinstance(name, str) and name else key.rsplit("/", 1)[-1]
        try:
            data = _platform(self).download_artifact(actor.project_id, runs_bucket(actor.project_id), key)
        except (NotFound, ValueError):      # ValueError: the client refuses a stored key with a `..` segment or a control character
            return _error(404, "input file is gone")
        except PlatformError as exc:
            return _platform_error(exc)
        return _file_response(data, filename)

    @web.route("/backend/runs/<int:run_id>", methods=["DELETE"])
    def api_run_delete(self, run_id):
        actor = current_actor()  # admin-only, enforced by the guard (core/access.py)
        with self.session_factory() as session:
            run = scoped_get(session, Run, actor.project_id, run_id)
            if run is None:
                return _error(404, "not found")
            if (run.lease_until is not None and run.lease_until > utcnow()
                    and run.status in lifecycle.CLAIMABLE):
                return _error(409, "run is in progress; cancel it first")
            session.delete(run)
            session.commit()
        log.info("project %s: run %s deleted by admin %s", actor.project_id, run_id, actor.user_id)
        return {"ok": True}

    # ------------------------------------------------------------------ settings

    @web.route("/backend/settings", methods=["GET"])
    def api_settings_list(self):
        actor = current_actor()
        with self.session_factory() as session:
            return {"items": effective_settings(session, actor.project_id)}

    @web.route("/backend/settings/<key>", methods=["PUT"])
    def api_settings_put(self, key):
        actor = current_actor()
        payload = _json_body()
        if not isinstance(payload, dict) or set(payload) != {"value"}:
            return _error(400, "body must be {\"value\": ...}")
        with self.session_factory() as session:
            try:
                result = set_setting(session, actor.project_id, key, payload["value"], actor.user_id)
            except UnknownSetting:
                return _error(404, "not found")
            except SettingTooLarge:
                return _error(413, "value too large")
            except SettingTypeMismatch:
                return _error(400, "value has the wrong type for this setting")
            session.commit()
        return result

    @web.route("/backend/settings/<key>/reset", methods=["POST"])
    def api_settings_reset(self, key):
        actor = current_actor()
        with self.session_factory() as session:
            try:
                reset_setting(session, actor.project_id, key, actor.user_id)
            except UnknownSetting:
                return _error(404, "not found")
            session.commit()
        return {"ok": True}
