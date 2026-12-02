"""Field-by-field comparison of two config versions (pure, no database)."""

from __future__ import annotations

from typing import Any

# Order of the answer. ``change_note``, ``version`` and the author are bookkeeping, not content.
LIST_FIELDS = ("sources", "exclusions", "overall_context_version_ids", "group_contexts")
FIELDS = ("sources", "exclusions", "guidance", "overall_context_version_ids", "group_contexts", "answer_settings")


def _value(version: dict[str, Any], field: str) -> Any:
    """A missing or empty value reads as the empty value of its kind, so ``""`` and ``None`` do not differ."""
    empty: Any = [] if field in LIST_FIELDS else ({} if field == "answer_settings" else None)
    return version.get(field) or empty


def compare_versions(old: dict[str, Any], new: dict[str, Any]) -> list[dict[str, Any]]:
    """Each field whose value differs, with the old and the new value; a list field also lists what was added and removed.

    Items are compared by equality, because the entries of ``exclusions`` and ``group_contexts`` are dicts.
    A list with the same items in another order differs, with nothing added or removed.
    """
    changes: list[dict[str, Any]] = []
    for field in FIELDS:
        before, after = _value(old, field), _value(new, field)
        if before == after:
            continue
        change: dict[str, Any] = {"field": field, "old": before, "new": after}
        if field in LIST_FIELDS:
            change["added"] = [item for item in after if item not in before]
            change["removed"] = [item for item in before if item not in after]
        changes.append(change)
    return changes
