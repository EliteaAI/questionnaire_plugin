#!/usr/bin/python3
# coding=utf-8

"""Provider descriptor (PLAN.md §9.1)."""

from pylon.core.tools import web

from ..core.settings import PROJECT_ID_HEADER, PROXY_SECRET_HEADER, USER_ID_HEADER

PROVIDER_NAME = "questionnaire"
TOOLKIT_TYPE = "questionnaire"
REDACTED = "<redacted>"


def build_descriptor(service_location_url: str, proxy_secret: str) -> dict:
    """Pure builder so the shape is unit-testable. ``proxy_secret`` is the value
    ui_host will inject as ``X-Questionnaire-Proxy-Secret`` on every proxied request;
    the provider's guard requires it (web/auth.py)."""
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
                    "description": "Create the Questionnaire app for this project. Sources, configs and runs are managed inside the app.",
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
    import copy
    out = copy.deepcopy(descriptor)
    for ui in out.get("configuration", {}).get("provided_ui", []):
        headers = ui.get("headers", {})
        if PROXY_SECRET_HEADER in headers:
            headers[PROXY_SECRET_HEADER] = REDACTED
    return out


class Method:
    """Method Resource. self is the Module instance."""

    @web.method()
    def provider_descriptor(self):
        """Full descriptor for registration (contains the proxy secret)."""
        return build_descriptor(
            service_location_url=self.settings.service_location_url or "http://127.0.0.1:8080",
            proxy_secret=self.settings.ui_host_shared_secret,
        )

    @web.method()
    def public_descriptor(self):
        return redact_descriptor(self.provider_descriptor())
