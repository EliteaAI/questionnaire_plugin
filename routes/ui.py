#!/usr/bin/python3
# coding=utf-8

"""Serves the built React UI (static/ui/dist) behind the guard.

The platform iframe loads ``/app/ui_host/questionnaire/ui/<project_id>/?theme=…``,
which ui_host forwards here as ``/ui/``; assets are relative (``./assets/…``) so they
arrive as ``/ui/assets/…``. The page gets a small runtime config with the identity
the guard established, so the UI never guesses who the user is.
"""

import base64
import hashlib
import json
import os
import re

import flask

from pylon.core.tools import web

from ..web.auth import current_actor

CONFIG_MARKER = "<!-- questionnaire_ui_config -->"
# Vite writes ``name-<hash>.ext``; the hash is at least 8 characters of base64url.
HASHED_ASSET_RE = re.compile(r"-[A-Za-z0-9_-]{8,}\.[A-Za-z0-9]+$")


def _html_safe_json(value) -> str:
    """JSON for an inline script: ``</script>``, ``<!--`` and the line separators that old
    parsers treat as a line break can not end the script early."""
    text = json.dumps(value)
    for char, escaped in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"),
                          ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        text = text.replace(char, escaped)
    return text


def _content_security_policy(inline_script: str) -> str:
    """The page loads its own scripts and one inline config script (allowed by its hash).
    Fonts come from Google Fonts (index.html); the emotion styles of MUI are inline.
    ``frame-ancestors 'self'`` lets the ELITEA host embed the page, because ui_host serves it
    from the same origin as the host."""
    digest = base64.b64encode(hashlib.sha256(inline_script.encode("utf-8")).digest()).decode("ascii")
    return "; ".join((
        "default-src 'self'",
        f"script-src 'self' 'sha256-{digest}'",
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
        "font-src 'self' https://fonts.gstatic.com data:",
        "img-src 'self' data: blob:",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "frame-ancestors 'self'",
    ))


def _dist_dir() -> str:
    plugin_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(plugin_dir, "static", "ui", "dist")


class Route:
    @web.route("/ui/", endpoint="ui_index", strict_slashes=False)
    @web.route("/ui/<int:toolkit_id>", endpoint="ui_index_toolkit")
    # The descriptor app_url is /ui/<project_id>/<toolkit_id> and the smoke check opens
    # /ui/<project_id>/, so a request that reaches the plugin with the project in the path
    # must also get the page.
    @web.route("/ui/<int:project_id>/<int:toolkit_id>", endpoint="ui_index_direct", strict_slashes=False)
    @web.route("/ui/<int:project_id>/", endpoint="ui_index_project")
    def ui_index(self, toolkit_id=None, project_id=None):  # pylint: disable=W0613
        # The project of the config is the one the guard took from the proxy headers;
        # a project id in the path is never trusted.
        index_path = os.path.join(_dist_dir(), "index.html")
        if not os.path.exists(index_path):
            return "UI not built. Run: cd static/ui && ./build.sh", 404
        actor = current_actor()
        with open(index_path, "r", encoding="utf-8") as handle:
            html = handle.read()
        if toolkit_id is None:
            raw = flask.request.args.get("toolkit_id", "")
            toolkit_id = int(raw) if raw.isdigit() else None
        config = {
            "provider": "questionnaire",
            "project_id": actor.project_id,
            "toolkit_id": toolkit_id,
            "user": actor.to_dict(),
        }
        script_body = f"window.questionnaire_ui_config = {_html_safe_json(config)};"
        html = html.replace(CONFIG_MARKER, f"<script>{script_body}</script>")
        response = flask.make_response(html, 200)
        response.headers["Content-Type"] = "text/html; charset=utf-8"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = _content_security_policy(script_body)
        return response

    @web.route("/ui/assets/<path:asset_path>", endpoint="ui_assets")
    @web.route("/ui/<int:toolkit_id>/assets/<path:asset_path>", endpoint="ui_assets_toolkit")
    # The page can be opened as /ui/<project_id>/<toolkit_id>/ (with the slash), and then its
    # relative ./assets/ path is /ui/<project_id>/<toolkit_id>/assets/.
    @web.route("/ui/<int:project_id>/<int:toolkit_id>/assets/<path:asset_path>", endpoint="ui_assets_project")
    def ui_assets(self, asset_path, toolkit_id=None, project_id=None):  # pylint: disable=W0613
        # send_from_directory refuses paths that escape the directory.
        response = flask.send_from_directory(os.path.join(_dist_dir(), "assets"), asset_path)
        response.headers["X-Content-Type-Options"] = "nosniff"
        # The build names each file after its content, so a hashed file never changes; any
        # other file is checked on every use.
        if HASHED_ASSET_RE.search(asset_path):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache"
        return response
