"""Run credentials at rest (PLAN.md §9.6).

The API captures the caller's platform session cookie when a run starts and stores it
Fernet-encrypted in ``run.worker_credential``; the worker decrypts it for every
platform call of that run. The key comes from settings (``credential_key``); the
material never goes to env vars, files or logs.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from cryptography.fernet import Fernet, InvalidToken

from .platform.client import PlatformAuth

MAX_CREDENTIAL_BYTES = 16 * 1024


class CredentialError(ValueError):
    """Missing key, malformed material or an undecryptable blob."""


@dataclass(frozen=True)
class SessionMaterial:
    """What the API captured from the request: one auth cookie (name and value)."""

    cookie_name: str
    cookie_value: str

    def __repr__(self) -> str:  # never print the value
        return f"SessionMaterial(cookie_name={self.cookie_name!r})"

    def to_auth(self) -> PlatformAuth:
        return PlatformAuth(session_cookie=self.cookie_value, session_cookie_name=self.cookie_name)


class CredentialBox:
    def __init__(self, key: str) -> None:
        if not key:
            raise CredentialError("credential_key is required (QUESTIONNAIRE_CREDENTIAL_KEY)")
        try:
            self._fernet = Fernet(key.encode("utf-8") if isinstance(key, str) else key)
        except (ValueError, TypeError) as exc:
            raise CredentialError("credential_key is not a valid Fernet key") from exc

    def seal(self, material: SessionMaterial) -> bytes:
        if not material.cookie_name or not material.cookie_value:
            raise CredentialError("empty session material")
        payload = json.dumps({"n": material.cookie_name, "v": material.cookie_value}).encode("utf-8")
        if len(payload) > MAX_CREDENTIAL_BYTES:
            raise CredentialError("session material too large")
        return self._fernet.encrypt(payload)

    def open(self, blob: bytes | None) -> SessionMaterial:
        if not blob:
            raise CredentialError("run has no stored credential")
        try:
            payload = json.loads(self._fernet.decrypt(bytes(blob)))
        except (InvalidToken, ValueError) as exc:
            raise CredentialError("stored credential cannot be decrypted") from exc
        if not isinstance(payload, dict) or not payload.get("n") or not payload.get("v"):
            raise CredentialError("stored credential is malformed")
        return SessionMaterial(cookie_name=str(payload["n"]), cookie_value=str(payload["v"]))


def pick_session_cookie(cookie_header: str | None, preferred_suffix: str = "_auth_session") -> SessionMaterial | None:
    """Select the platform's auth cookie from a raw ``Cookie`` header.

    ``ui_host`` forwards the browser's cookies unchanged, so the header holds the
    platform session (``<prefix>_auth_session``) and possibly unrelated cookies. Only
    the auth cookie is kept; nothing else is stored.
    """
    if not cookie_header:
        return None
    candidates: list[tuple[str, str]] = []
    for part in cookie_header.split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if name and value:
            candidates.append((name, value))
    for name, value in candidates:
        if name.endswith(preferred_suffix):
            return SessionMaterial(name, value)
    for name, value in candidates:
        if name == "session":
            return SessionMaterial(name, value)
    return None
