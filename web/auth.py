"""Request guard for every route of the provider except health.

Trust model (PLAN.md §2.3 and §8): identity arrives as ``X-User-Id`` /
``X-Project-Id`` injected by pylon_main's ``ui_host`` proxy, which overwrites any
client-supplied value. The provider accepts those headers only when the request also
carries the shared secret header that ``ui_host`` injects from the registered
descriptor (``provided_ui[].headers``). Roles are resolved through the platform and
cached; the policy in ``core/access.py`` decides.
"""

from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass

import flask

from ..core.access import decide
from ..core.platform.roles import RoleResolver, RoleSet
from ..core.settings import PROJECT_ID_HEADER, PROXY_SECRET_HEADER, USER_ID_HEADER, Settings

log = logging.getLogger(__name__)

EXEMPT_PATHS = frozenset({"/health", "/health/"})
MAX_ID = 2**31 - 1


@dataclass(frozen=True)
class Actor:
    user_id: int
    project_id: int
    roles: RoleSet

    def to_dict(self) -> dict:
        return {
            "user_id": self.user_id,
            "project_id": self.project_id,
            "roles": sorted(self.roles.names),
            "is_admin": self.roles.is_admin,
            "can_edit": self.roles.can_edit,
        }


def _json_error(status: int, error: str):
    response = flask.jsonify({"ok": False, "error": error})
    response.status_code = status
    return response


def _parse_id(value: str | None) -> int | None:
    if value is None or not value.isdigit():
        return None
    number = int(value)
    if number <= 0 or number > MAX_ID:
        return None
    return number


def current_actor() -> Actor:
    actor = getattr(flask.g, "actor", None)
    if actor is None:
        raise RuntimeError("no actor on this request; is the guard installed?")
    return actor


def install_guard(app: flask.Flask, settings: Settings, role_resolver: RoleResolver) -> None:
    settings.require_api_secret()
    expected = settings.ui_host_shared_secret.encode("utf-8")

    @app.before_request
    def _guard():  # pylint: disable=R0911
        path = flask.request.path
        if path in EXEMPT_PATHS:
            return None
        provided = flask.request.headers.get(PROXY_SECRET_HEADER, "")
        if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected):
            log.warning("request without a valid proxy secret: %s %s from %s",
                        flask.request.method, path, flask.request.remote_addr)
            return _json_error(403, "forbidden")
        user_id = _parse_id(flask.request.headers.get(USER_ID_HEADER))
        project_id = _parse_id(flask.request.headers.get(PROJECT_ID_HEADER))
        if user_id is None or project_id is None:
            return _json_error(400, "missing identity headers")
        try:
            roles = role_resolver.resolve(project_id, user_id)
        except Exception:  # pylint: disable=W0703
            log.exception("role resolution failed for user %s project %s", user_id, project_id)
            return _json_error(503, "roles unavailable")
        decision = decide(flask.request.method, path, roles)
        if not decision.allowed:
            return _json_error(403, "forbidden")
        flask.g.actor = Actor(user_id=user_id, project_id=project_id, roles=roles)
        return None
