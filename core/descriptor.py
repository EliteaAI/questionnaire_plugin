"""Pure provider descriptor builders (stdlib + core settings only; no Pylon runtime dependency)."""

from __future__ import annotations

import copy

from .settings import PROJECT_ID_HEADER, PROXY_SECRET_HEADER, USER_ID_HEADER

PROVIDER_NAME = "questionnaire"
TOOLKIT_TYPE = "questionnaire"
REDACTED = "<redacted>"


def build_descriptor(service_location_url: str, proxy_secret: str) -> dict:
    """Build the provider descriptor registered with ``pylon_main``.

    ``proxy_secret`` is the value ``ui_host`` injects as ``X-Questionnaire-Proxy-Secret`` on
    every proxied request; the provider guard requires it (``web/auth.py``).
    """
    headers = {
        USER_ID_HEADER: {"type": "user_id"},
        PROJECT_ID_HEADER: {"type": "project_id"},
        PROXY_SECRET_HEADER: proxy_secret,
    }
    return {
        "name": PROVIDER_NAME,
        "service_location_url": service_location_url,
        "configuration": {
            "provided_ui": [
                {"name": "ui", "path": "/ui", "headers": dict(headers)},
                # "/api/" is taken by Pylon's own API app, hence /backend on the provider side.
                {"name": "api", "path": "/backend", "headers": dict(headers)},
            ]
        },
        "provided_toolkits": [
            {
                "name": TOOLKIT_TYPE,
                "description": (
                    "Answers questionnaires (Excel, Word, PDF, images) from the project's knowledge "
                    "sources with references to the exact page or section. 'Not found' is a "
                    "first-class result."
                ),
                "toolkit_config": {
                    "type": "Questionnaire application",
                    "description": (
                        "Create the Questionnaire app for this project. Sources, configs and runs are "
                        "managed inside the app."
                    ),
                    "fields_order": [],
                    "parameters": {},
                },
                "provided_tools": [],
                "toolkit_metadata": {
                    "type_override": TOOLKIT_TYPE,
                    "application": True,
                    "custom_ui_route": "ui",
                    "interface": {
                        "type": "iframe",
                        "create_url": None,
                        "app_url": "/app/ui_host/questionnaire/ui/{project_id}/{toolkit_id}?theme={theme}",
                    },
                },
            }
        ],
    }


def redact_descriptor(descriptor: dict) -> dict:
    """Copy of the descriptor safe to show over HTTP or in logs."""
    out = copy.deepcopy(descriptor)
    for ui in out.get("configuration", {}).get("provided_ui", []):
        headers = ui.get("headers", {})
        if PROXY_SECRET_HEADER in headers:
            headers[PROXY_SECRET_HEADER] = REDACTED
    return out
