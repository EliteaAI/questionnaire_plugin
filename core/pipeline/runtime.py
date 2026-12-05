"""What the real stages need from the outside world: platform and model clients built
from the run's stored credential, and the project's effective settings.

``RunServices`` is the production implementation (worker); tests pass a
``FakeRunServices`` holding a ``FakePlatformClient`` and a ``FakeLlmClient``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from ..crypto import CredentialBox, CredentialError
from ..db.models import Run
from ..platform.client import PlatformClient
from ..platform.llm import LlmClient
from ..runs.settings_store import effective_settings
from .stages import RunPaused

RUNS_BUCKET_PREFIX = "questionnaire"


def runs_bucket(project_id: int) -> str:
    """Bucket holding run inputs and exports: ``questionnaire-<project_id>-runs``."""
    return f"{RUNS_BUCKET_PREFIX}-{project_id}-runs"


def settings_map(session: Session, project_id: int) -> dict[str, Any]:
    return {row["key"]: row["value"] for row in effective_settings(session, project_id)}


@dataclass
class Clients:
    platform: Any
    llm: Any

    def close(self) -> None:
        for client in (self.platform, self.llm):
            try:
                client.close()
            except Exception:  # pylint: disable=W0703
                pass


@dataclass
class RunServices:
    platform_api_url: str
    credential_box: CredentialBox
    verify_tls: bool = True
    llm_timeout: float = 180.0

    def clients(self, run: Run) -> Clients:
        """Clients authenticated with the run's stored session (PLAN.md §9.6 step 2).
        A missing or undecryptable credential pauses the run instead of failing it."""
        return self.clients_for(run.worker_credential, run.project_id)

    def clients_for(self, sealed: bytes | None, project_id: int) -> Clients:
        """Clients of one project, authenticated with a sealed session; ``RunPaused`` when it does not open."""
        try:
            material = self.credential_box.open(sealed)
        except CredentialError as exc:
            raise RunPaused("credential_expired", f"run credential unavailable: {exc}") from exc
        auth = material.to_auth()
        platform = PlatformClient(self.platform_api_url, auth, verify=self.verify_tls)
        llm = LlmClient(self.platform_api_url, auth, project_id, timeout=self.llm_timeout)
        return Clients(platform=platform, llm=llm)

    def settings(self, session: Session, project_id: int) -> dict[str, Any]:
        return settings_map(session, project_id)


@dataclass
class FakeRunServices:
    platform: Any
    llm: Any
    overrides: dict[str, Any] = field(default_factory=dict)

    def clients(self, run: Run) -> Clients:
        return self.clients_for(run.worker_credential, run.project_id)

    def clients_for(self, sealed: bytes | None, project_id: int) -> Clients:
        return Clients(platform=self.platform, llm=self.llm)

    def settings(self, session: Session, project_id: int) -> dict[str, Any]:
        return {**settings_map(session, project_id), **self.overrides}
