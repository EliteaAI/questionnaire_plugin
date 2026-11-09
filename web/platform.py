"""Platform access on behalf of the signed-in user (API container).

``ui_host`` forwards the browser's ``Cookie`` header, so every API request carries the
platform session (``<prefix>_auth_session``). The provider uses that cookie for the
platform calls it makes for this request, and the run start stores the same material
encrypted for the worker (PLAN.md §9.6). Nothing is logged.
"""

from __future__ import annotations

import flask

from ..core.crypto import SessionMaterial, pick_session_cookie
from ..core.platform.client import PlatformClient
from ..core.settings import Settings


class NoSession(RuntimeError):
    """The request carried no platform session cookie."""


def current_session_material() -> SessionMaterial:
    material = pick_session_cookie(flask.request.headers.get("Cookie"))
    if material is None:
        raise NoSession("no platform session cookie on the request")
    return material


def platform_for_request(settings: Settings) -> PlatformClient:
    if not settings.platform_api_url:
        raise RuntimeError("platform_api_url is not configured")
    return PlatformClient(settings.platform_api_url, current_session_material().to_auth(),
                          verify=settings.platform_tls_verify)
