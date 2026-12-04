"""The ``checking_config`` stage: a run stops while an exclusion of its config version has no clear answer, conflicts
with the guidance, or is limited to a sheet the questionnaire does not have. A run that goes on keeps the list of the
documents it leaves out."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..configs.check import check_exclusions, resolve_exclusions
from ..db.models import ConfigVersion, Run, RunQuestion
from ..db.scoped import scoped_get, scoped_query
from ..runs import lifecycle
from ..runs.leasing import fenced_update

if TYPE_CHECKING:
    from .stages import RunContext

REVIEW_HELD = "review_held"     # key of run.progress: the questions were held for review once, or Confirm was given
SHEET_CHECK = "sheet_check"                   # key of run.progress
APPLIED_EXCLUSIONS = "exclusions.applied"     # key of run.settings_snapshot
# The sheet names a user can pick from are stored on the run. A PDF has one name per page, so the list is capped.
MAX_STORED_SHEETS = 200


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
        """Read the pinned version against the live catalog and the sheets of the questions, and write the sheet names
        and the unmatched limits to the run. A run with nothing open also keeps the entries its exclusions name. After
        the review hold or Confirm the run never stops again, also when a sync changed the catalog since, so a run is
        never asked twice."""
        ctx.check()
        with ctx.session_factory() as session:
            run = session.get(Run, ctx.run_id)
            if run is None or run.config_version_id is None or (run.progress or {}).get(REVIEW_HELD):
                return
            version = scoped_get(session, ConfigVersion, ctx.project_id, run.config_version_id)
            if version is None:
                return
            sheets = self._sheet_names(session, ctx)
            result = check_exclusions(session, ctx.project_id, version, sheets)
            open_count = result["open"]
            values = {"progress": {**(run.progress or {}), SHEET_CHECK: {
                "version": version.version, "sheets": sheets[:MAX_STORED_SHEETS], "limits": result["limits"]}}}
            if not open_count:
                # Kept on the run, so a later sync that changes the catalog does not lift an exclusion of this run.
                values["settings_snapshot"] = {**(run.settings_snapshot or {}),
                                               APPLIED_EXCLUSIONS: resolve_exclusions(session, ctx.project_id, version)}
            fenced_update(session, ctx.run_id, ctx.lease.worker_id, **values)
            session.commit()
        if open_count:
            raise RunWaitsForClarification(open_count)

    @staticmethod
    def _sheet_names(session, ctx: RunContext) -> list[str]:
        """The sheet names of the questions of the run, each once, in the order of the questions."""
        locations = scoped_query(session, RunQuestion, ctx.project_id, RunQuestion.run_id == ctx.run_id).order_by(
            RunQuestion.ordinal).with_entities(RunQuestion.location)
        names = ((location or {}).get("sheet") for (location,) in locations)
        return list(dict.fromkeys(name for name in names if isinstance(name, str) and name))
