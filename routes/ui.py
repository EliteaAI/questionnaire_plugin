#!/usr/bin/python3
# coding=utf-8

"""Serves the built React UI (static/ui/dist) behind the guard.

The platform iframe loads ``/app/ui_host/questionnaire/ui/<project_id>/?theme=…``,
which ui_host forwards here as ``/ui/``; assets are relative (``./assets/…``) so they
arrive as ``/ui/assets/…``. The page gets a small runtime config with the identity
the guard established, so the UI never guesses who the user is.
"""

import json
import os

import flask

from pylon.core.tools import web

from ..web.auth import current_actor

CONFIG_MARKER = "<!-- questionnaire_ui_config -->"


def _dist_dir() -> str:
    plugin_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(plugin_dir, "static", "ui", "dist")


class Route:
    @web.route("/ui/", endpoint="ui_index", strict_slashes=False)
    @web.route("/ui/<int:toolkit_id>", endpoint="ui_index_toolkit")
    # The descriptor app_url is /ui/<project_id>/<toolkit_id> and the smoke check opens
    # /ui/<project_id>/, so a request that reaches the plugin with the project in the path
    # must also get the page.
    @web.route("/ui/<int:project_id>/<int:toolkit_id>", endpoint="ui_index_direct")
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
        script = f"<script>window.questionnaire_ui_config = {json.dumps(config)};</script>"
        html = html.replace(CONFIG_MARKER, script)
        response = flask.make_response(html, 200)
        response.headers["Content-Type"] = "text/html; charset=utf-8"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @web.route("/ui/assets/<path:asset_path>", endpoint="ui_assets")
    @web.route("/ui/<int:toolkit_id>/assets/<path:asset_path>", endpoint="ui_assets_toolkit")
    def ui_assets(self, asset_path, toolkit_id=None):  # pylint: disable=W0613
        # send_from_directory refuses paths that escape the directory.
        return flask.send_from_directory(os.path.join(_dist_dir(), "assets"), asset_path)
