"""The ``checking_config`` stage: a run stops while an exclusion text of its config version has no clear answer."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..configs.check import check_exclusions
from ..db.models import ConfigVersion, Run
from ..db.scoped import scoped_get
from ..runs import lifecycle

if TYPE_CHECKING:
    from .stages import RunContext

REVIEW_HELD = "review_held"     # key of run.progress: the questions were held for review once, or Confirm was given


class RunWaitsForClarification(RuntimeError):
    """The check found exclusions that need an answer: the run keeps its stage and the worker lets go of it. The text
    of the run error is fixed, so no exclusion or document name reaches it."""

    def __init__(self, count: int) -> None:
        super().__init__(f"{count} exclusions of the config need an answer.")
        self.count = count


@dataclass(frozen=True)
class ConfigCheckStage:
    name: str = lifecycle.CHECKING_CONFIG
    status: str = lifecycle.CHECKING_CONFIG

    def execute(self, ctx: RunContext) -> None:
        """Read the pinned version against the live catalog. After the review hold or Confirm the run never stops
        again, also when a sync changed the catalog since, so a run is never asked twice."""
        ctx.check()
        with ctx.session_factory() as session:
            run = session.get(Run, ctx.run_id)
            if run is None or run.config_version_id is None or (run.progress or {}).get(REVIEW_HELD):
                return
            version = scoped_get(session, ConfigVersion, ctx.project_id, run.config_version_id)
            open_count = check_exclusions(session, ctx.project_id, version)["open"]
        if open_count:
            raise RunWaitsForClarification(open_count)
