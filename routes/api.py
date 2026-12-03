#!/usr/bin/python3
# coding=utf-8

"""REST API of the M0 slice: me, runs, settings. Every handler takes the project
from the guard's actor (never from the body) and goes through the scoped helpers.

The prefix is ``/backend`` because Pylon routes ``/api/`` to its own API app
(``pylon/core/tools/app.py``); through ui_host the browser still sees
``/app/ui_host/questionnaire/api/<project_id>/...`` (the provided_ui named ``api``)."""

import flask
from sqlalchemy import func, select

from pylon.core.tools import log, web

from ..core.configs.service import config_labels
from ..core.contexts.service import get_live_config, latest_config_version
from ..core.db.base import utcnow
from ..core.db.models import Run, RunEvent, RunExport, Source
from ..core.db.scoped import new_scoped, scoped_get, scoped_query, scoped_select
from ..core.pipeline.runtime import runs_bucket
from ..core.pipeline.stages import REVIEW_FLAG
from ..core.platform.errors import PlatformError
from ..core.runs import lifecycle
from ..core.runs.leasing import queue_position, queue_positions
from ..core.runs.serialize import ValidationFailure, clamp_page, run_to_dict, validate_new_run
from ..core.runs.settings_store import (
    SettingTooLarge, SettingTypeMismatch, UnknownSetting, effective_settings, reset_setting, set_setting,
)
from ..web.auth import current_actor

MAX_JSON_BYTES = 256 * 1024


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
        status = flask.request.args.get("status")
        criteria = []
        if status:
            if status not in lifecycle.ALL_STATUSES:
                return _error(400, "unknown status")
            criteria.append(Run.status == status)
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

    @web.route("/backend/runs", methods=["POST"])
    def api_runs_create(self):
        actor = current_actor()
        try:
            data = validate_new_run(_json_body())
        except ValidationFailure as exc:
            return _error(400, exc.message)
        with self.session_factory() as session:
            source_ids = data["source_ids"]
            if data["config_id"] is not None:
                config = get_live_config(session, actor.project_id, data["config_id"])
                if config is None:
                    return _error(400, "unknown config")
                latest = latest_config_version(session, actor.project_id, config)
                if latest is not None and latest.sources:
                    # The run uses what the config lists; a version with no sources leaves the body sources alone.
                    config_sources = [int(source_id) for source_id in latest.sources]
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
                             config_id=data["config_id"],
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
