"""Shipped defaults for admin settings and prompts (PLAN.md §3.2).

Settings keys map to a JSON value; prompts are Markdown files under ``prompts/``
exposed as the settings keys ``prompt.<stage>``. The database ``settings`` table only
holds overrides, so a key missing there falls back to these values.
"""

from __future__ import annotations

import json
from functools import lru_cache
from importlib import resources
from typing import Any

PROMPT_STAGES = ("extraction", "understanding", "answering", "judge", "topics")


@lru_cache(maxsize=1)
def default_settings() -> dict[str, Any]:
    package = resources.files(__name__)
    values: dict[str, Any] = json.loads(package.joinpath("settings.json").read_text(encoding="utf-8"))
    for stage in PROMPT_STAGES:
        values[f"prompt.{stage}"] = package.joinpath("prompts", f"{stage}.md").read_text(encoding="utf-8")
    return values


def default_for(key: str) -> Any:
    """Return the shipped default for ``key`` or raise ``KeyError`` for an unknown key."""
    return default_settings()[key]


def is_known_key(key: str) -> bool:
    return key in default_settings()
