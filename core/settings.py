"""Runtime settings shared by the API container and the worker.

The API gets its values from the Pylon module config (``config.yml`` merged with
``configs/questionnaire_plugin.yml``); the worker reads environment variables. Both
end in the same ``Settings`` object so the ceilings and the database are defined once.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, fields
from typing import Any, Mapping

# PLAN.md §4.1 ceilings. Named constants so the limits are checked at one boundary.
DEFAULT_WORKER_MAX_RUNS = 2
DEFAULT_INSTALLATION_MAX_RUNS = 4
DEFAULT_LEASE_SECONDS = 60
DEFAULT_HEARTBEAT_SECONDS = 20
DEFAULT_POLL_SECONDS = 2.0
DEFAULT_ROLES_CACHE_SECONDS = 300
MAX_WORKER_RUNS = 64
MAX_INSTALLATION_RUNS = 1024
MIN_LEASE_SECONDS = 1

PROXY_SECRET_HEADER = "X-Questionnaire-Proxy-Secret"
USER_ID_HEADER = "X-User-Id"
PROJECT_ID_HEADER = "X-Project-Id"


class SettingsError(ValueError):
    """A required setting is missing or out of bounds (startup fails closed)."""


@dataclass(frozen=True, repr=False)
class Settings:
    database_url: str
    ui_host_shared_secret: str = field(repr=False, default="")
    credential_key: str = field(repr=False, default="")
    platform_api_url: str = ""
    platform_token: str = field(repr=False, default="")
    service_location_url: str = ""
    worker_max_runs: int = DEFAULT_WORKER_MAX_RUNS
    installation_max_runs: int = DEFAULT_INSTALLATION_MAX_RUNS
    lease_seconds: int = DEFAULT_LEASE_SECONDS
    heartbeat_seconds: int = DEFAULT_HEARTBEAT_SECONDS
    poll_seconds: float = DEFAULT_POLL_SECONDS
    roles_cache_seconds: int = DEFAULT_ROLES_CACHE_SECONDS
    stage_set: str = "m1"
    # TLS verification of calls to the platform. On by default; switch it off only where pylon_main is
    # reached over plain http inside the compose network (nothing to verify there anyway).
    platform_tls_verify: bool = True
    # Domains a SharePoint source may use besides sharepoint.com (sovereign clouds, custom domains).
    sharepoint_extra_hosts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.database_url:
            raise SettingsError("database_url is required (QUESTIONNAIRE_DATABASE_URL)")
        if not 1 <= self.worker_max_runs <= MAX_WORKER_RUNS:
            raise SettingsError(f"worker_max_runs must be within 1..{MAX_WORKER_RUNS}")
        if not 1 <= self.installation_max_runs <= MAX_INSTALLATION_RUNS:
            raise SettingsError(f"installation_max_runs must be within 1..{MAX_INSTALLATION_RUNS}")
        if self.lease_seconds < MIN_LEASE_SECONDS:
            raise SettingsError("lease_seconds must be at least 1")
        if not 0 < self.heartbeat_seconds < self.lease_seconds:
            raise SettingsError("heartbeat_seconds must be positive and shorter than lease_seconds")
        if self.poll_seconds <= 0:
            raise SettingsError("poll_seconds must be positive")
        if self.roles_cache_seconds < 0:
            raise SettingsError("roles_cache_seconds must not be negative")

    def __repr__(self) -> str:
        inner = ", ".join(f"{k}={v!r}" for k, v in self.redacted().items())
        return f"Settings({inner})"

    def require_api_secret(self) -> None:
        """The API refuses to start without the shared secret (fail closed)."""
        if not self.ui_host_shared_secret or len(self.ui_host_shared_secret) < 16:
            raise SettingsError(
                "ui_host_shared_secret must be set and at least 16 characters (UI_HOST_SHARED_SECRET)"
            )

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "Settings":
        """Build from the Pylon module config (deployment yml over config.yml)."""
        return cls(
            database_url=_text(config.get("database_url")),
            ui_host_shared_secret=_text(config.get("ui_host_shared_secret")),
            credential_key=_text(config.get("credential_key")),
            platform_api_url=_text(config.get("platform_api_url")),
            platform_token=_text(config.get("ai_run_platform_token")),
            service_location_url=_text(config.get("service_location_url")),
            worker_max_runs=_int(config.get("worker_max_runs"), DEFAULT_WORKER_MAX_RUNS),
            installation_max_runs=_int(config.get("installation_max_runs"), DEFAULT_INSTALLATION_MAX_RUNS),
            lease_seconds=_int(config.get("lease_seconds"), DEFAULT_LEASE_SECONDS),
            heartbeat_seconds=_int(config.get("heartbeat_seconds"), DEFAULT_HEARTBEAT_SECONDS),
            poll_seconds=_float(config.get("poll_seconds"), DEFAULT_POLL_SECONDS),
            roles_cache_seconds=_int(config.get("roles_cache_seconds"), DEFAULT_ROLES_CACHE_SECONDS),
            stage_set=_text(config.get("stage_set")) or "m1",
            platform_tls_verify=_bool(config.get("platform_tls_verify"), True),
            sharepoint_extra_hosts=_hosts(config.get("sharepoint_extra_hosts")),
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        """Build from environment variables (the worker container)."""
        env = os.environ if env is None else env
        return cls(
            database_url=_text(env.get("QUESTIONNAIRE_DATABASE_URL")),
            ui_host_shared_secret=_text(env.get("UI_HOST_SHARED_SECRET")),
            credential_key=_text(env.get("QUESTIONNAIRE_CREDENTIAL_KEY")),
            platform_api_url=_text(env.get("PLATFORM_API_URL")),
            platform_token=_text(env.get("AI_RUN_PLATFORM_TOKEN")),
            service_location_url=_text(env.get("APP_URL")),
            worker_max_runs=_int(env.get("QUESTIONNAIRE_WORKER_MAX_RUNS"), DEFAULT_WORKER_MAX_RUNS),
            installation_max_runs=_int(env.get("QUESTIONNAIRE_INSTALLATION_MAX_RUNS"), DEFAULT_INSTALLATION_MAX_RUNS),
            lease_seconds=_int(env.get("QUESTIONNAIRE_LEASE_SECONDS"), DEFAULT_LEASE_SECONDS),
            heartbeat_seconds=_int(env.get("QUESTIONNAIRE_HEARTBEAT_SECONDS"), DEFAULT_HEARTBEAT_SECONDS),
            poll_seconds=_float(env.get("QUESTIONNAIRE_POLL_SECONDS"), DEFAULT_POLL_SECONDS),
            roles_cache_seconds=_int(env.get("QUESTIONNAIRE_ROLES_CACHE_SECONDS"), DEFAULT_ROLES_CACHE_SECONDS),
            stage_set=_text(env.get("QUESTIONNAIRE_STAGE_SET")) or "m1",
            platform_tls_verify=_bool(env.get("QUESTIONNAIRE_PLATFORM_TLS_VERIFY"), True),
            sharepoint_extra_hosts=_hosts(env.get("QUESTIONNAIRE_SHAREPOINT_EXTRA_HOSTS")),
        )

    def redacted(self) -> dict[str, Any]:
        """Loggable view: secret fields are replaced by a presence flag."""
        out: dict[str, Any] = {}
        for f in fields(self):
            value = getattr(self, f.name)
            if f.repr is False:
                out[f.name] = "<set>" if value else "<missing>"
            elif f.name == "database_url":
                out[f.name] = _redact_url(value)
            else:
                out[f.name] = value
        return out


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


def _bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    text = _text(value).lower()
    if not text:
        return default
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise SettingsError(f"expected a boolean, got {text!r}")


def _int(value: Any, default: int) -> int:
    text = _text(value)
    if not text:
        return default
    try:
        return int(text)
    except ValueError as exc:
        raise SettingsError(f"expected an integer, got {text!r}") from exc


def _float(value: Any, default: float) -> float:
    text = _text(value)
    if not text:
        return default
    try:
        return float(text)
    except ValueError as exc:
        raise SettingsError(f"expected a number, got {text!r}") from exc


_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


def _hosts(value: Any) -> tuple[str, ...]:
    """A list or a comma-separated text of domain names; a bad entry fails the start."""
    items = value if isinstance(value, (list, tuple)) else _text(value).split(",")
    hosts = []
    for item in items:
        host = _text(item).lower().lstrip(".")
        if not host:
            continue
        if not _HOST.match(host):
            raise SettingsError(f"sharepoint_extra_hosts holds a bad domain name: {host!r}")
        hosts.append(host)
    return tuple(dict.fromkeys(hosts))


def _redact_url(url: str) -> str:
    """postgresql+psycopg://user:pass@host/db -> postgresql+psycopg://user:***@host/db"""
    if "@" not in url or "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    creds, host = rest.rsplit("@", 1)
    user = creds.split(":", 1)[0]
    return f"{scheme}://{user}:***@{host}"
