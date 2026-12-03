"""Field-by-field comparison of two config versions (pure, no database)."""

from __future__ import annotations

from typing import Any

# Order of the answer. ``change_note``, ``version`` and the author are bookkeeping, not content.
LIST_FIELDS = ("sources", "exclusions", "overall_context_version_ids", "group_contexts")
FIELDS = ("sources", "exclusions", "guidance", "overall_context_version_ids", "group_contexts", "answer_settings")
CONTEXT_FIELDS = ("overall_context_version_ids", "group_contexts")


def _value(version: dict[str, Any], field: str) -> Any:
    """A missing or empty value reads as the empty value of its kind, so ``""`` and ``None`` do not differ."""
    empty: Any = [] if field in LIST_FIELDS else ({} if field == "answer_settings" else None)
    return version.get(field) or empty


def context_version_ids(*versions: dict[str, Any]) -> list[int]:
    """Every context version id that the given versions hold, overall and in groups."""
    ids: list[int] = []
    for version in versions:
        ids.extend(_value(version, "overall_context_version_ids"))
        for entry in _value(version, "group_contexts"):
            ids.extend(entry.get("context_version_ids") or [])
    return ids


def _context_key(version_id: Any, context_of: dict[int, int]) -> tuple[str, Any]:
    """A context is the same context in every version of it; an id with no known context stands for itself."""
    context_id = context_of.get(version_id)
    return ("context", context_id) if context_id is not None else ("version", version_id)


def _entry_key(field: str, item: Any, context_of: dict[int, int]) -> tuple[Any, ...]:
    if field == "overall_context_version_ids":
        return _context_key(item, context_of)
    return (item.get("group"), tuple(_context_key(i, context_of) for i in item.get("context_version_ids") or []))


def _split_context_field(field: str, before: list[Any], after: list[Any], context_of: dict[int, int]):
    """Added, removed and updated entries: an entry of the same context (or of the same group with the same contexts)
    whose version differs is updated; it is neither added nor removed."""
    old_by = {_entry_key(field, item, context_of): item for item in before}
    new_by = {_entry_key(field, item, context_of): item for item in after}
    added = [item for key, item in new_by.items() if key not in old_by]
    removed = [item for key, item in old_by.items() if key not in new_by]
    updated = []
    for key, item in new_by.items():
        if key in old_by and old_by[key] != item:
            entry = {"old": old_by[key], "new": item}
            if field == "overall_context_version_ids":
                entry["context_id"] = context_of.get(item)
            updated.append(entry)
    return added, removed, updated


def _split_list_field(before: list[Any], after: list[Any]) -> tuple[list[Any], list[Any]]:
    """Added and removed items, counting each copy: ``[A, A]`` to ``[A]`` removes one ``A``. Items are dicts, so they
    are matched by equality and not by a set."""
    unmatched = list(before)
    added = []
    for item in after:
        if item in unmatched:
            unmatched.remove(item)
        else:
            added.append(item)
    return added, unmatched


def compare_versions(old: dict[str, Any], new: dict[str, Any], context_of: dict[int, int] | None = None) -> list[dict[str, Any]]:
    """Each field whose value differs, with the old and the new value; a list field also lists what was added,
    removed and updated.

    ``context_of`` maps a context version id to its context id. With it, the context fields match entries by context:
    a context saved at another version (or a group whose contexts changed version) is ``updated`` with its old and new
    entry, not added and removed. Other list items are compared by equality and counted by copy, because the entries
    of ``exclusions`` are dicts and may repeat; they are never updated. A list with the same items in another order
    differs, with nothing added, removed or updated.
    """
    changes: list[dict[str, Any]] = []
    for field in FIELDS:
        before, after = _value(old, field), _value(new, field)
        if before == after:
            continue
        change: dict[str, Any] = {"field": field, "old": before, "new": after}
        if field in CONTEXT_FIELDS:
            change["added"], change["removed"], change["updated"] = _split_context_field(field, before, after, context_of or {})
        elif field in LIST_FIELDS:
            change["added"], change["removed"] = _split_list_field(before, after)
            change["updated"] = []
        changes.append(change)
    return changes
