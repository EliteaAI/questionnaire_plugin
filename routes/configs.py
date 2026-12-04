"""Configs: the saved setup of a run, kept as read-only versions.

GET  /backend/configs                              list
POST /backend/configs                              create {name, description?, sources?, exclusions?, guidance?, ...}
GET  /backend/configs/defaults                     the admin values a new form starts from
GET  /backend/configs/<id>                         one config with its latest version
PUT  /backend/configs/<id>                         the whole field set and base_version: a new version; only name and/or
                                                   description: a rename, no version
GET  /backend/configs/<id>/versions                list the versions, newest first
GET  /backend/configs/<id>/versions/<n>            one version, with ``missing_exclusions`` (the positions of catalog
                                                   picks that have no live catalog row now)
GET  /backend/configs/<id>/compare?from=<n>&to=<n> the fields that differ between two versions; a context saved at
                                                   another version is "updated", not added and removed
POST /backend/configs/<id>/copy                    copy as a new config
POST /backend/configs/<id>/exclusions/answers      answers to the open questions of the exclusion check: a new version

A version is never edited, so there is no write route on ``/versions``. The contexts of a config
(``/backend/configs/<id>/contexts``) are in ``routes/contexts.py``. Access is decided by ``core/access.py``:
members read, editors write.
"""

import flask
from pylon.core.tools import log, web

from ..core.configs.compare import compare_versions, context_version_ids
from ..core.configs.service import (
    ANSWER_CONFLICT_MESSAGE,
    AnswerConflict,
    answer_exclusions,
    config_detail,
    copy_config,
    create_full_config,
    default_answer_settings,
    get_version,
    list_configs,
    list_versions,
    save_config,
    validate_answers,
    validate_config_body,
    version_detail,
    version_to_dict,
)
from ..core.contexts.service import (
    ContextError,
    VersionConflict,
    context_entries,
    get_live_config,
)
from ..core.runs.serialize import clamp_page
from ..web.auth import MAX_ID, current_actor
from .api import _error, _json_body
from .contexts import CONFLICT_MESSAGE

MAX_VERSION_ARG_CHARS = 10


def _version_arg(name: str) -> int | None:
    """A version number of the query string, or ``None`` when it is missing or not a number from 1 to ``MAX_ID``."""
    raw = flask.request.args.get(name, "")
    if not 0 < len(raw) <= MAX_VERSION_ARG_CHARS:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if 1 <= value <= MAX_ID else None


class Route:
    @web.route("/backend/configs", methods=["GET"])
    def api_configs_list(self):
        actor = current_actor()
        limit, offset = clamp_page(flask.request.args.get("limit"), flask.request.args.get("offset"))
        with self.session_factory() as session:
            return list_configs(session, actor.project_id, limit, offset)

    @web.route("/backend/configs", methods=["POST"])
    def api_config_create(self):
        """A config with name and description keeps version 0; a body with any other field also writes version 1."""
        actor = current_actor()
        try:
            data = validate_config_body(_json_body(), create=True)
        except ContextError as exc:
            return _error(400, str(exc))
        with self.session_factory() as session:
            try:
                config = create_full_config(session, actor.project_id, actor.user_id, data)
            except ContextError as exc:
                session.rollback()
                return _error(400, str(exc))
            session.commit()
            body = config_detail(session, actor.project_id, config)
        log.info("project %s: config %s created by user %s", actor.project_id, body["id"], actor.user_id)
        return body, 201

    @web.route("/backend/configs/defaults", methods=["GET"])
    def api_configs_defaults(self):
        """``run.max_references`` and ``run.show_suggestions`` of the project; no other setting leaves here."""
        actor = current_actor()
        with self.session_factory() as session:
            return default_answer_settings(session, actor.project_id)

    @web.route("/backend/configs/<int:config_id>", methods=["GET"])
    def api_config_get(self, config_id):
        actor = current_actor()
        with self.session_factory() as session:
            config = get_live_config(session, actor.project_id, config_id)
            if config is None:
                return _error(404, "not found")
            return config_detail(session, actor.project_id, config)

    @web.route("/backend/configs/<int:config_id>", methods=["PUT"])
    def api_config_save(self, config_id):
        """A body with version fields (or ``base_version``) writes the next version; ``base_version`` must be the
        current one, else 409. A body with only ``name`` and/or ``description`` renames the config and writes no version."""
        actor = current_actor()
        try:
            data = validate_config_body(_json_body(), create=False)
        except ContextError as exc:
            return _error(400, str(exc))
        with self.session_factory() as session:
            config = get_live_config(session, actor.project_id, config_id)
            if config is None:
                return _error(404, "not found")
            try:
                save_config(session, actor.project_id, actor.user_id, config, data)
            except VersionConflict:
                return _error(409, CONFLICT_MESSAGE)
            except ContextError as exc:
                session.rollback()
                return _error(400, str(exc))
            session.commit()
            body = config_detail(session, actor.project_id, config)
        if data["versioned"]:
            log.info("project %s: config %s saved as version %s by user %s", actor.project_id, config_id,
                     body["current_version"], actor.user_id)
        else:
            log.info("project %s: config %s renamed by user %s", actor.project_id, config_id, actor.user_id)
        return body

    @web.route("/backend/configs/<int:config_id>/exclusions/answers", methods=["POST"])
    def api_config_answers(self, config_id):
        """Answers to the open questions of the latest version: one new version where each answered line is replaced by
        catalog picks, removed or rephrased (``answers``), each chosen conflict with the guidance is resolved
        (``conflicts``) and each chosen sheet limit is replaced or removed (``limits``). 409 when the base version, a
        text, a written sheet, a conflict or an offered option changed."""
        actor = current_actor()
        try:
            data = validate_answers(_json_body())
        except ContextError as exc:
            return _error(400, str(exc))
        with self.session_factory() as session:
            config = get_live_config(session, actor.project_id, config_id)
            if config is None:
                return _error(404, "not found")
            try:
                answer_exclusions(session, actor.project_id, actor.user_id, config, data)
            except VersionConflict:
                return _error(409, CONFLICT_MESSAGE)
            except AnswerConflict:
                session.rollback()
                return _error(409, ANSWER_CONFLICT_MESSAGE)
            except ContextError as exc:
                session.rollback()
                return _error(400, str(exc))
            session.commit()
            body = config_detail(session, actor.project_id, config)
        log.info("project %s: config %s answered %s lines, %s conflicts and %s sheet limits as version %s by user %s",
                 actor.project_id, config_id, len(data["answers"]), len(data["conflicts"]), len(data["limits"]),
                 body["current_version"], actor.user_id)
        return body

    @web.route("/backend/configs/<int:config_id>/versions", methods=["GET"])
    def api_config_versions(self, config_id):
        actor = current_actor()
        limit, offset = clamp_page(flask.request.args.get("limit"), flask.request.args.get("offset"))
        with self.session_factory() as session:
            config = get_live_config(session, actor.project_id, config_id)
            if config is None:
                return _error(404, "not found")
            return list_versions(session, actor.project_id, config, limit, offset)

    @web.route("/backend/configs/<int:config_id>/versions/<int:number>", methods=["GET"])
    def api_config_version(self, config_id, number):
        actor = current_actor()
        if number > MAX_ID:
            return _error(400, f"version is a number up to {MAX_ID}")
        with self.session_factory() as session:
            config = get_live_config(session, actor.project_id, config_id)
            version = get_version(session, actor.project_id, config, number) if config is not None else None
            if version is None:
                return _error(404, "not found")
            return version_detail(session, actor.project_id, version)

    @web.route("/backend/configs/<int:config_id>/compare", methods=["GET"])
    def api_config_compare(self, config_id):
        actor = current_actor()
        before, after = _version_arg("from"), _version_arg("to")
        if before is None or after is None:
            return _error(400, "from and to are version numbers from 1")
        with self.session_factory() as session:
            config = get_live_config(session, actor.project_id, config_id)
            old = get_version(session, actor.project_id, config, before) if config is not None else None
            new = get_version(session, actor.project_id, config, after) if config is not None else None
            if old is None or new is None:
                return _error(404, "not found")
            old_body, new_body = version_to_dict(old), version_to_dict(new)
            entries = context_entries(session, actor.project_id, context_version_ids(old_body, new_body))
            context_of = {e["version_id"]: e["context_id"] for e in entries if e["context_id"] is not None}
            changes = compare_versions(old_body, new_body, context_of)
        return {"config_id": config_id, "from": before, "to": after, "changes": changes}

    @web.route("/backend/configs/<int:config_id>/copy", methods=["POST"])
    def api_config_copy(self, config_id):
        actor = current_actor()
        with self.session_factory() as session:
            source = get_live_config(session, actor.project_id, config_id)
            if source is None:
                return _error(404, "not found")
            copy = copy_config(session, actor.project_id, actor.user_id, source)
            session.commit()
            body = config_detail(session, actor.project_id, copy)
        log.info("project %s: config %s copied to %s by user %s", actor.project_id, config_id, body["id"], actor.user_id)
        return body, 201
