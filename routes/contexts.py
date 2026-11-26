#!/usr/bin/python3
# coding=utf-8

"""Reusable contexts: named, versioned background texts of a project, and their attachment to configs.

GET    /backend/contexts                       list
POST   /backend/contexts                       create {name, text, description?, tags?}
GET    /backend/contexts/<id>                  one context with the configs that use it
PUT    /backend/contexts/<id>                  edit; a text change adds a version
POST   /backend/contexts/<id>/copy             copy as a new context
DELETE /backend/contexts/<id>                  admin: soft delete; ?confirm=true when a config uses it
GET    /backend/configs/<id>/contexts          overall and group contexts of the latest config version
POST   /backend/configs                        create a config {name, description?}; version 0 until the first attach
PUT    /backend/configs/<id>/contexts          attach {overall_context_ids?, group_contexts?}; new config version

Access is decided by ``core/access.py``: members read, editors write, admins delete.
"""

import flask
from sqlalchemy import func, select

from pylon.core.tools import log, web

from ..core.contexts.service import (
    ContextError, VersionConflict, config_contexts_view, contexts_used_by, context_to_dict, copy_context,
    create_config, create_context, get_live_config, get_live_context, set_config_contexts, soft_delete_context,
    update_context, validate_config_contexts, validate_context, validate_new_config,
)
from ..core.db.models import Context
from ..core.db.scoped import scoped_select
from ..core.runs.serialize import clamp_page
from ..web.auth import current_actor
from .api import _error, _json_body

CONFLICT_MESSAGE = "changed by someone else, reload"


class Route:
    @web.route("/backend/contexts", methods=["GET"])
    def api_contexts_list(self):
        actor = current_actor()
        limit, offset = clamp_page(flask.request.args.get("limit"), flask.request.args.get("offset"))
        with self.session_factory() as session:
            base = scoped_select(Context, actor.project_id, Context.is_deleted.is_(False))
            total = session.execute(select(func.count()).select_from(base.subquery())).scalar_one()
            rows = session.execute(base.order_by(Context.updated_at.desc(), Context.id.desc())
                                   .limit(limit).offset(offset)).scalars().all()
            items = [context_to_dict(c) for c in rows]
        return {"items": items, "total": int(total), "limit": limit, "offset": offset}

    @web.route("/backend/contexts", methods=["POST"])
    def api_contexts_create(self):
        actor = current_actor()
        try:
            data = validate_context(_json_body())
        except ContextError as exc:
            return _error(400, str(exc))
        with self.session_factory() as session:
            context = create_context(session, actor.project_id, actor.user_id, data)
            session.commit()
            body = context_to_dict(context)
        log.info("project %s: context %s created by user %s", actor.project_id, body["id"], actor.user_id)
        return body, 201

    @web.route("/backend/contexts/<int:context_id>", methods=["GET"])
    def api_context_get(self, context_id):
        actor = current_actor()
        with self.session_factory() as session:
            context = get_live_context(session, actor.project_id, context_id)
            if context is None:
                return _error(404, "not found")
            body = context_to_dict(context)
            body["used_by"] = contexts_used_by(session, actor.project_id, context.id)
        return body

    @web.route("/backend/contexts/<int:context_id>", methods=["PUT"])
    def api_context_update(self, context_id):
        actor = current_actor()
        try:
            data = validate_context(_json_body(), partial=True)
        except ContextError as exc:
            return _error(400, str(exc))
        with self.session_factory() as session:
            context = get_live_context(session, actor.project_id, context_id)
            if context is None:
                return _error(404, "not found")
            try:
                update_context(session, actor.project_id, context, data)
            except VersionConflict:
                return _error(409, CONFLICT_MESSAGE)
            session.commit()
            body = context_to_dict(context)
        return body

    @web.route("/backend/contexts/<int:context_id>/copy", methods=["POST"])
    def api_context_copy(self, context_id):
        actor = current_actor()
        with self.session_factory() as session:
            source = get_live_context(session, actor.project_id, context_id)
            if source is None:
                return _error(404, "not found")
            copy = copy_context(session, actor.project_id, actor.user_id, source)
            session.commit()
            body = context_to_dict(copy)
        return body, 201

    @web.route("/backend/contexts/<int:context_id>", methods=["DELETE"])
    def api_context_delete(self, context_id):
        actor = current_actor()   # admin-only (guard)
        confirmed = flask.request.args.get("confirm") == "true"
        with self.session_factory() as session:
            context = get_live_context(session, actor.project_id, context_id)
            if context is None:
                return _error(404, "not found")
            configs = contexts_used_by(session, actor.project_id, context.id)
            if configs and not confirmed:
                return {"ok": False, "error": "a config uses this context; confirm to delete it", "configs": configs}, 409
            soft_delete_context(session, context)
            session.commit()
        log.info("project %s: context %s deleted by user %s", actor.project_id, context_id, actor.user_id)
        return {"ok": True}

    @web.route("/backend/configs", methods=["POST"])
    def api_config_create(self):
        """A minimal config (name, description) with no version yet; contexts are attached afterwards."""
        actor = current_actor()
        try:
            data = validate_new_config(_json_body())
        except ContextError as exc:
            return _error(400, str(exc))
        with self.session_factory() as session:
            config = create_config(session, actor.project_id, actor.user_id, data)
            session.commit()
            body = {"id": config.id, "name": config.name, "description": config.description,
                    "current_version": config.current_version}
        log.info("project %s: config %s created by user %s", actor.project_id, body["id"], actor.user_id)
        return body, 201

    @web.route("/backend/configs/<int:config_id>/contexts", methods=["GET"])
    def api_config_contexts(self, config_id):
        actor = current_actor()
        with self.session_factory() as session:
            config = get_live_config(session, actor.project_id, config_id)
            if config is None:
                return _error(404, "not found")
            return config_contexts_view(session, actor.project_id, config)

    @web.route("/backend/configs/<int:config_id>/contexts", methods=["PUT"])
    def api_config_contexts_set(self, config_id):
        actor = current_actor()
        try:
            data = validate_config_contexts(_json_body())
        except ContextError as exc:
            return _error(400, str(exc))
        with self.session_factory() as session:
            config = get_live_config(session, actor.project_id, config_id)
            if config is None:
                return _error(404, "not found")
            try:
                set_config_contexts(session, actor.project_id, actor.user_id, config, data)
            except ContextError as exc:
                session.rollback()
                return _error(400, str(exc))
            except VersionConflict:
                return _error(409, CONFLICT_MESSAGE)
            session.commit()
            body = config_contexts_view(session, actor.project_id, config)
        return body
