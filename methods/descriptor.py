#!/usr/bin/python3
# coding=utf-8

"""Provider descriptor (PLAN.md §9.1)."""

from pylon.core.tools import web

from ..core.descriptor import PROVIDER_NAME, REDACTED, TOOLKIT_TYPE, build_descriptor, redact_descriptor

__all__ = ["PROVIDER_NAME", "REDACTED", "TOOLKIT_TYPE", "Method", "build_descriptor", "redact_descriptor"]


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
