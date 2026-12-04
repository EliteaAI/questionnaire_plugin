"""Run state machine (PLAN.md §4). Statuses are strings stored in ``run.status``."""

from __future__ import annotations

from typing import Final

DRAFT: Final = "draft"
CREATED: Final = "created"
QUEUED: Final = "queued"
SYNCING: Final = "syncing"
EXTRACTING: Final = "extracting"
REVIEW_PENDING: Final = "review_pending"
CHECKING_CONFIG: Final = "checking_config"
WAITING_CLARIFICATION: Final = "waiting_clarification"
WAITING_USER: Final = "waiting_user"
ANSWERING: Final = "answering"
CHECKING: Final = "checking"
TRANSLATING: Final = "translating"
EXPORTING: Final = "exporting"
FINISHED: Final = "finished"
PAUSED: Final = "paused"
FAILED: Final = "failed"
CANCELLED: Final = "cancelled"

ALL_STATUSES: Final = frozenset({
    DRAFT, CREATED, QUEUED, SYNCING, EXTRACTING, REVIEW_PENDING, CHECKING_CONFIG, WAITING_CLARIFICATION,
    WAITING_USER, ANSWERING, CHECKING, TRANSLATING, EXPORTING, FINISHED, PAUSED, FAILED, CANCELLED,
})

# Worker-driven stages, in pipeline order (the user-driven states sit between them).
WORKER_STAGES: Final = (SYNCING, EXTRACTING, CHECKING_CONFIG, ANSWERING, CHECKING, TRANSLATING, EXPORTING)

# A worker may claim a run in these states. A running stage whose lease expired is
# claimable again: that is how a restart resumes (PLAN.md §4 "Lease + heartbeat").
CLAIMABLE: Final = frozenset({CREATED, QUEUED, *WORKER_STAGES})

# Stable, user-driven states: no worker touches the run until the user acts.
USER_DRIVEN: Final = frozenset({DRAFT, REVIEW_PENDING, WAITING_CLARIFICATION, WAITING_USER, PAUSED, FAILED})

TERMINAL: Final = frozenset({FINISHED, CANCELLED})

PAUSE_REASONS: Final = frozenset({"cost_limit", "credential_expired", "user"})

# A run can be cloned when its work is settled: the user acts next and no worker holds it.
CLONABLE: Final = frozenset({FINISHED, FAILED, CANCELLED, REVIEW_PENDING})

# `run.relation` of a run made by "Clone run" (`run.parent_run_id` names the original).
CLONE_RELATION: Final = "clone"

# Keys of `run.settings_snapshot` that a clone takes from its original: the values the answering stage recorded.
# The answering stage lays them over the live settings for a clone, so the clone answers the way the original did.
CLONED_SETTING_KEYS: Final = (
    "model.answering", "search.results_per_query", "search.cut_off", "search.rephrase_retries",
    "run.questions_per_call", "run.parallel_calls",
)

_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    DRAFT: frozenset({QUEUED, CANCELLED}),
    CREATED: frozenset({QUEUED, SYNCING, CANCELLED}),
    QUEUED: frozenset({SYNCING, CANCELLED}),
    SYNCING: frozenset({EXTRACTING, WAITING_USER, PAUSED, FAILED, CANCELLED}),
    WAITING_USER: frozenset({EXTRACTING, CANCELLED}),
    EXTRACTING: frozenset({CHECKING_CONFIG, REVIEW_PENDING, PAUSED, FAILED, CANCELLED}),
    REVIEW_PENDING: frozenset({CHECKING_CONFIG, CANCELLED}),
    CHECKING_CONFIG: frozenset({ANSWERING, REVIEW_PENDING, WAITING_CLARIFICATION, PAUSED, FAILED, CANCELLED}),
    WAITING_CLARIFICATION: frozenset({CHECKING_CONFIG, CANCELLED}),
    ANSWERING: frozenset({CHECKING, PAUSED, FAILED, CANCELLED}),
    CHECKING: frozenset({TRANSLATING, PAUSED, FAILED, CANCELLED}),
    TRANSLATING: frozenset({EXPORTING, PAUSED, FAILED, CANCELLED}),
    EXPORTING: frozenset({FINISHED, PAUSED, FAILED, CANCELLED}),
    PAUSED: frozenset({*WORKER_STAGES, CANCELLED}),
    FAILED: frozenset({*WORKER_STAGES, CANCELLED}),
    FINISHED: frozenset(),
    CANCELLED: frozenset(),
}


class IllegalTransition(ValueError):
    pass


def can_transition(current: str, target: str) -> bool:
    return target in _TRANSITIONS.get(current, frozenset())


def check_transition(current: str, target: str) -> None:
    if not can_transition(current, target):
        raise IllegalTransition(f"run cannot go from {current!r} to {target!r}")


def is_terminal(status: str) -> bool:
    return status in TERMINAL
