#!/usr/bin/python3
# coding=utf-8

"""Platform client and credential box as module methods, so routes stay testable."""

from pylon.core.tools import web

from ..core.crypto import CredentialBox
from ..web.platform import platform_for_request


class Method:
    @web.method()
    def platform_client(self):
        """Platform client authenticated as the signed-in user of the current request."""
        return platform_for_request(self.settings)

    @web.method()
    def credential_box(self) -> CredentialBox:
        box = getattr(self, "_credential_box", None)
        if box is None:
            box = self._credential_box = CredentialBox(self.settings.credential_key)
        return box

    @web.method()
    def llm_client(self, project_id: int):
        """Model client authenticated as the signed-in user (admin evaluation judge)."""
        from ..core.platform.llm import LlmClient
        from ..web.platform import current_session_material
        return LlmClient(self.settings.platform_api_url, current_session_material().to_auth(), project_id)
