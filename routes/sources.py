#!/usr/bin/python3
# coding=utf-8

"""Sources API: uploaded files, SharePoint, Confluence, Jira and an existing toolkit.

Files do not pass through this API: ``ui_host`` re-encodes multipart bodies with a new
boundary but forwards the browser's original ``Content-Type`` header, so no multipart
request survives the proxy. The browser uploads straight to the platform's artifacts API
(same origin, project membership checked there) into the bucket this API created, then
registers the names here; the provider verifies them against the bucket listing.

GET  /backend/sources                      list (refreshes running syncs)
POST /backend/sources                      create {name, type?, role?, settings?}
PATCH /backend/sources/<id>                edit {name?, role?, enabled?, settings?}
GET  /backend/sources/<id>/catalog         search items: q, category, limit, offset
GET  /backend/sources/credentials          credentials of the project and shared ones
                                           (?type=sharepoint|confluence|jira, SharePoint when none)
GET  /backend/sources/toolkits             toolkits a source can read
GET  /backend/sources/toolkits/<id>/indexes  indexes of one toolkit
GET  /backend/sources/<id>                 detail with files
POST /backend/sources/<id>/files           register files the browser uploaded to the source bucket
POST /backend/sources/<id>/sync            start index_data; returns at once ({clean?, mcp_tokens?}: the
                                           signed-in user's Microsoft tokens, passed on and never stored)
GET  /backend/sources/<id>/syncs           sync history
DELETE /backend/sources/<id>               admin: soft delete (toolkit and bucket kept); ?confirm=true&configs=<ids>
                                           when a config uses it; the source leaves those configs
"""

import flask
from sqlalchemy import func, select, update

from pylon.core.tools import log, web

from ..core.configs.service import ConfigError, parse_config_ids, remove_source_from_configs, sources_used_by
from ..core.contexts.service import VersionConflict
from ..core.crypto import CredentialError
from ..core.db.base import utcnow
from ..core.db.models import Source, SourceSync
from ..core.db.scoped import scoped_get, scoped_select
from ..core.platform.errors import CredentialExpired, NotFound, PlatformError
from ..core.runs.serialize import clamp_page
from ..core.sources.service import (
    CREDENTIAL_TYPE_BY_SOURCE, SOURCE_TYPE_SHAREPOINT, SOURCE_TYPE_UPLOADED_FILES, SourceError, SourceService, SyncRunning,
    bucket_name, is_syncing, search_catalog, source_to_dict, upload_target, validate_catalog_query, validate_file_register,
    validate_mcp_tokens, validate_new_source, validate_source_patch,
)
from ..web.auth import current_actor
from ..web.platform import NoSession, current_session_material
from .api import _error, _json_body
from .contexts import CONFLICT_MESSAGE

MAX_FILES_PER_UPLOAD = 100


def _platform(module):
    """The module's platform client for this request (``methods/platform.py``); tests inject a fake."""
    try:
        return module.platform_client()
    except NoSession:
        flask.abort(_error(401, "no platform session; sign in to ELITEA again"))


def _service(module, platform) -> SourceService:
    return SourceService(platform)


def _sealed_session(module) -> bytes | None:
    """The caller's session, sealed for the map refresh a sync may ask for; ``None`` when it cannot be sealed.

    A sync never fails for this, also not for a missing or unusable ``credential_key``: the refresh then waits for a
    sync that does carry a session.
    """
    try:
        return module.credential_box().seal(current_session_material())
    except (NoSession, CredentialError):
        return None


def _with_upload(body: dict, project_id: int) -> dict:
    """Only an Uploaded files source takes browser uploads."""
    if body["type"] == SOURCE_TYPE_UPLOADED_FILES:
        body["upload"] = upload_target(project_id, body["id"])
    return body


def _platform_error(exc: PlatformError):
    if isinstance(exc, CredentialExpired):
        return _error(401, "your ELITEA session has expired; sign in again")
    log.warning("platform call failed: %s", exc)
    return _error(502, f"platform error: {exc.kind}")


class Route:
    @web.route("/backend/sources", methods=["GET"])
    def api_sources_list(self):
        actor = current_actor()
        limit, offset = clamp_page(flask.request.args.get("limit"), flask.request.args.get("offset"))
        with self.session_factory() as session:
            base = scoped_select(Source, actor.project_id, Source.is_deleted.is_(False))
            total = session.execute(select(func.count()).select_from(base.subquery())).scalar_one()
            rows = session.execute(base.order_by(Source.id).limit(limit).offset(offset)).scalars().all()
            running = [s for s in rows if s.sync_state == "indexing"]
            if running:
                try:
                    service = _service(self, _platform(self))
                    for source in running:
                        service.refresh_sync(session, actor.project_id, source)
                    session.commit()
                except PlatformError as exc:
                    log.warning("sync refresh skipped: %s", exc.kind)
            items = [source_to_dict(s) for s in rows]
        return {"items": items, "total": int(total), "limit": limit, "offset": offset}

    @web.route("/backend/sources", methods=["POST"])
    def api_sources_create(self):
        actor = current_actor()
        try:
            data = validate_new_source(_json_body(), self.settings.sharepoint_extra_hosts)
        except SourceError as exc:
            return _error(400, str(exc))
        with self.session_factory() as session:
            try:
                source = _service(self, _platform(self)).create_source(session, actor.project_id, data)
            except (SourceError, PlatformError) as exc:
                session.rollback()
                return _error(400, str(exc)) if isinstance(exc, SourceError) else _platform_error(exc)
            session.commit()
            body = _with_upload(source_to_dict(source), actor.project_id)
        log.info("project %s: source %s created by user %s", actor.project_id, body["id"], actor.user_id)
        return body, 201

    @web.route("/backend/sources/<int:source_id>", methods=["GET"])
    def api_source_get(self, source_id):
        actor = current_actor()
        with self.session_factory() as session:
            source = scoped_get(session, Source, actor.project_id, source_id)
            if source is None or source.is_deleted:
                return _error(404, "not found")
            body = _with_upload(source_to_dict(source), actor.project_id)
            files = []
            if source.type == SOURCE_TYPE_UPLOADED_FILES and (source.toolkit_id or (source.scope or {}).get("bucket")):
                try:
                    files = _service(self, _platform(self)).list_files(actor.project_id, source)
                except PlatformError as exc:
                    return _platform_error(exc)
            body["files"] = [{"name": f.get("name"), "size": f.get("size"), "modified": f.get("modified")} for f in files]
        return body

    @web.route("/backend/sources/<int:source_id>", methods=["PATCH"])
    def api_source_patch(self, source_id):
        """Edit name, role, enabled and the settings of the source's own type."""
        actor = current_actor()
        payload = _json_body()
        with self.session_factory() as session:
            source = scoped_get(session, Source, actor.project_id, source_id)
            if source is None or source.is_deleted:
                return _error(404, "not found")
            try:
                data = validate_source_patch(payload, source.type, self.settings.sharepoint_extra_hosts)
                _service(self, _platform(self)).patch_source(actor.project_id, source, data)
                session.commit()
            except SourceError as exc:
                session.rollback()
                return _error(409 if isinstance(exc, SyncRunning) else 400, str(exc))
            except PlatformError as exc:
                session.rollback()
                return _platform_error(exc)
            body = _with_upload(source_to_dict(source), actor.project_id)
        log.info("project %s: source %s changed by user %s", actor.project_id, source_id, actor.user_id)
        return body

    @web.route("/backend/sources/<int:source_id>/catalog", methods=["GET"])
    def api_source_catalog(self, source_id):
        """Search the items a source lists: ``q`` (name fragment), ``category``, ``limit``, ``offset``."""
        actor = current_actor()
        limit, offset = clamp_page(flask.request.args.get("limit"), flask.request.args.get("offset"))
        try:
            q, category = validate_catalog_query(flask.request.args)
        except SourceError as exc:
            return _error(400, str(exc))
        with self.session_factory() as session:
            source = scoped_get(session, Source, actor.project_id, source_id)
            if source is None or source.is_deleted:
                return _error(404, "not found")
            body = search_catalog(session, actor.project_id, source, q=q, category=category, limit=limit, offset=offset)
        return {**body, "limit": limit, "offset": offset}

    @web.route("/backend/sources/credentials", methods=["GET"])
    def api_source_credentials(self):
        """Credentials of one ``type`` (SharePoint when none is sent) the project may use: its own
        and the shared ones."""
        actor = current_actor()
        credential_type = flask.request.args.get("type", SOURCE_TYPE_SHAREPOINT)
        if credential_type not in CREDENTIAL_TYPE_BY_SOURCE.values():
            return _error(400, "unknown credential type")
        try:
            return {"items": _service(self, _platform(self)).offered_credentials(actor.project_id, credential_type)}
        except PlatformError as exc:
            return _platform_error(exc)

    @web.route("/backend/sources/toolkits", methods=["GET"])
    def api_source_toolkits(self):
        """Toolkits of the project a source can read (the app's own source toolkits are left out)."""
        actor = current_actor()
        try:
            return {"items": _service(self, _platform(self)).list_toolkit_choices(actor.project_id)}
        except PlatformError as exc:
            return _platform_error(exc)

    @web.route("/backend/sources/toolkits/<int:toolkit_id>/indexes", methods=["GET"])
    def api_source_toolkit_indexes(self, toolkit_id):
        actor = current_actor()
        try:
            return {"items": _service(self, _platform(self)).list_toolkit_indexes(actor.project_id, toolkit_id)}
        except NotFound:
            return _error(404, "not found")
        except PlatformError as exc:
            return _platform_error(exc)

    @web.route("/backend/sources/<int:source_id>/files", methods=["POST"])
    def api_source_files(self, source_id):
        """Register files the browser uploaded to the source bucket: ``{"files": [{"name", "size"}]}``."""
        actor = current_actor()
        payload = _json_body()
        try:
            names = validate_file_register(payload)
        except SourceError as exc:
            return _error(400, str(exc))
        with self.session_factory() as session:
            source = scoped_get(session, Source, actor.project_id, source_id)
            if source is None or source.is_deleted:
                return _error(404, "not found")
            if source.type != SOURCE_TYPE_UPLOADED_FILES:
                return _error(400, "files are uploaded only to an Uploaded files source")
            if is_syncing(source):
                return _error(409, "a sync is running; wait for it to finish")
            service = _service(self, _platform(self))
            try:
                present = {f.get("name"): f for f in service.list_files(actor.project_id, source)}
            except PlatformError as exc:
                return _platform_error(exc)
            missing = [n for n in names if n not in present]
            if missing:
                return _error(400, f"not found in the bucket: {missing[:5]}")
            source.status = "files_pending_sync"
            source.scope = {**(source.scope or {}), "bucket": bucket_name(actor.project_id, source.id)}
            session.commit()
        return {"uploaded": [{"name": n, "size": present[n].get("size")} for n in names]}, 201

    @web.route("/backend/sources/<int:source_id>/sync", methods=["POST"])
    def api_source_sync(self, source_id):
        actor = current_actor()
        payload = flask.request.get_json(silent=True) or {}
        clean = bool(payload.get("clean", False)) if isinstance(payload, dict) else False
        try:
            mcp_tokens = validate_mcp_tokens(payload.get("mcp_tokens") if isinstance(payload, dict) else None)
        except SourceError as exc:
            return _error(400, str(exc))
        with self.session_factory() as session:
            source = scoped_get(session, Source, actor.project_id, source_id)
            if source is None or source.is_deleted:
                return _error(404, "not found")
            service = _service(self, _platform(self))
            try:
                outcome = service.start_sync(session, actor.project_id, source, trigger="manual", clean=clean,
                                             mcp_tokens=mcp_tokens, map_credential=_sealed_session(self))
                session.commit()
            except SourceError as exc:
                session.rollback()
                return _error(409 if isinstance(exc, SyncRunning) else 400, str(exc))
            except PlatformError as exc:
                session.rollback()
                return _platform_error(exc)
            body = source_to_dict(source)
        body["sync"] = {"id": outcome.sync_id, "status": outcome.status, "decision": outcome.decision,
                        "message": outcome.message}
        log.info("project %s: source %s sync %s started by user %s", actor.project_id, source_id, outcome.sync_id, actor.user_id)
        return body, 202

    @web.route("/backend/sources/<int:source_id>/syncs", methods=["GET"])
    def api_source_syncs(self, source_id):
        actor = current_actor()
        with self.session_factory() as session:
            source = scoped_get(session, Source, actor.project_id, source_id)
            if source is None or source.is_deleted:
                return _error(404, "not found")
            rows = session.execute(
                scoped_select(SourceSync, actor.project_id, SourceSync.source_id == source.id)
                .order_by(SourceSync.id.desc()).limit(50)
            ).scalars().all()
            items = [{
                "id": s.id, "trigger": s.trigger, "run_id": s.run_id, "decision": s.decision, "status": s.status,
                "added": s.added, "changed": s.changed, "removed": s.removed, "unchanged": s.unchanged,
                "started_at": s.started_at.isoformat(), "finished_at": s.finished_at.isoformat() if s.finished_at else None,
                "report": s.report,
            } for s in rows]
        return {"items": items}

    @web.route("/backend/sources/<int:source_id>", methods=["DELETE"])
    def api_source_delete(self, source_id):
        """Soft delete. A config whose current version lists the source refuses the first call (409 with the
        configs); the confirm names the configs the admin saw and gives each a new version without the source.
        The sealed sessions on its sync rows are dropped: a sync whose lock expired may never end and clear its own."""
        actor = current_actor()   # admin-only (guard)
        confirmed = flask.request.args.get("confirm") == "true"
        raw_configs = flask.request.args.get("configs")
        with self.session_factory() as session:
            source = scoped_get(session, Source, actor.project_id, source_id)
            if source is None or source.is_deleted:
                return _error(404, "not found")
            if is_syncing(source):
                return _error(409, "a sync is running")
            try:
                seen = set(parse_config_ids(raw_configs)) if raw_configs else set()
            except ConfigError as exc:
                return _error(400, str(exc))
            users = sources_used_by(session, actor.project_id, source.id)
            if users and not (confirmed and {u["config_id"] for u in users} <= seen):
                return _error(409, "a config uses this source; confirm to delete it", configs=users)
            try:
                remove_source_from_configs(session, actor.project_id, actor.user_id, source,
                                           [u["config_id"] for u in users])
            except VersionConflict:
                session.rollback()
                return _error(409, CONFLICT_MESSAGE)
            source.is_deleted = True
            source.enabled = False
            source.updated_at = utcnow()
            session.execute(update(SourceSync).where(SourceSync.project_id == actor.project_id,
                                                     SourceSync.source_id == source.id).values(map_credential=None))
            session.commit()
        log.info("project %s: source %s deleted by user %s, removed from %s config(s)", actor.project_id, source_id,
                 actor.user_id, len(users))
        return {"ok": True, "configs": users}
