"""Configs: the saved setup of a run (sources, exclusions, guidance, contexts, answer settings), saved as versions.

``config`` holds the name and the description and is not versioned: a rename changes the row and writes no
version. Every other save writes a new ``config_version`` that holds every other field, so an earlier version
is never edited and a run keeps the version it used. Functions flush and never commit; the route commits.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..contexts.service import (
    COPY_PREFIX,
    MAX_CONTEXT_CHARS,
    MAX_NAME_CHARS,
    ContextError,
    VersionConflict,
    clean_description,
    clean_name,
    context_entries,
    create_config,
    current_version_ids,
    flush_version,
    latest_config_version,
    latest_config_versions,
    validate_config_contexts,
)
from ..db.base import utcnow
from ..db.models import CatalogItem, Config, ConfigVersion, Run, Source
from ..db.scoped import new_scoped, scoped_select
from ..runs import lifecycle
from ..runs.serialize import MAX_SOURCES_PER_RUN
from ..runs.settings_store import effective_settings
from ..sources.service import MAX_CATEGORY_VALUE, MAX_ID
from .check import MAX_OPTIONS, check_exclusions

MAX_EXCLUSIONS = 200
MAX_EXCLUSION_CHARS = 2000
MAX_ITEM_KEY = 1024     # the width of the catalog item key and name columns
PRIMARY_ROLE = "primary"
MAX_NOTE_CHARS = 500
MAX_REFERENCES = 10
MAX_CONFIG_IDS = 500
ANSWER_SETTING_KEYS = ("max_references", "show_suggestions")
VERSION_FIELDS = frozenset({"sources", "exclusions", "guidance", "overall_context_ids", "group_contexts",
                            "answer_settings", "change_note"})
# The versioned fields of a version row, by the names of the row.
COPIED_FIELDS = ("sources", "exclusions", "guidance", "overall_context_version_ids", "group_contexts", "answer_settings")


class ConfigError(ContextError):
    """A user-facing problem with a config body; the message is fixed text that names the field."""


def _text(value: Any, field: str, limit: int) -> str | None:
    """Text of at most ``limit`` characters with no NUL byte (PostgreSQL refuses it); blank is ``None``."""
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ConfigError(f"{field} must be text of at most {limit} characters")
    return value if value.strip() else None


def _int_list(value: Any, field: str, limit: int) -> list[int]:
    """Ids of at most ``MAX_ID``: a larger number does not fit the database column and would end as a server error."""
    if (not isinstance(value, list) or len(value) > limit
            or any(isinstance(i, bool) or not isinstance(i, int) or not 0 < i <= MAX_ID for i in value)):
        raise ConfigError(f"{field} must be a list of at most {limit} positive numbers up to {MAX_ID}")
    return list(dict.fromkeys(value))


def _exclusion(entry: Any) -> dict[str, Any]:
    """One exclusion with an exact key set: a text, or a catalog pick of one document (``source_id`` and the catalog
    ``key``) or of one category (``source_id`` and ``category``). A ``name`` sent with a document is not kept: the
    server writes the catalog name when it checks the pick."""
    bad = ConfigError(f"each exclusion is {{kind: text, text}} with 1 to {MAX_EXCLUSION_CHARS} characters, "
                      f"{{kind: document, source_id, key}} or {{kind: category, source_id, category}}")
    if not isinstance(entry, dict):
        raise bad
    kind = entry.get("kind")
    if kind == "text" and set(entry) == {"kind", "text"}:
        if _text(entry["text"], "exclusions", MAX_EXCLUSION_CHARS) is None:
            raise bad
        return {"kind": "text", "text": entry["text"]}
    if kind not in ("document", "category"):
        raise bad
    field, limit = ("key", MAX_ITEM_KEY) if kind == "document" else ("category", MAX_CATEGORY_VALUE)
    keys = {"kind", "source_id", field}
    if set(entry) - {"name"} != keys or ("name" in entry and kind != "document"):
        raise bad
    source_id, picked = entry["source_id"], entry[field]
    if isinstance(source_id, bool) or not isinstance(source_id, int) or not 0 < source_id <= MAX_ID:
        raise bad
    if not isinstance(picked, str) or not 0 < len(picked) <= limit or "\x00" in picked:
        raise bad
    name = entry.get("name")
    if name is not None and (not isinstance(name, str) or len(name) > MAX_ITEM_KEY or "\x00" in name):
        raise bad
    return {"kind": kind, "source_id": source_id, field: picked}


def _exclusions(value: Any) -> list[dict[str, Any]]:
    """The exclusions of a body in their order; a catalog pick that repeats stays once, at its first place."""
    if not isinstance(value, list) or len(value) > MAX_EXCLUSIONS:
        raise ConfigError(f"exclusions must be a list of at most {MAX_EXCLUSIONS} items")
    return _without_repeated_picks([_exclusion(entry) for entry in value])


def _pick_identity(entry: dict[str, Any]) -> tuple[Any, ...]:
    return (entry["kind"], entry["source_id"], entry.get("key") or entry["category"])


def _without_repeated_picks(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A catalog pick that repeats stays once, at its first place; a text entry always stays."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for item in entries:
        if item["kind"] != "text":
            ident = _pick_identity(item)
            if ident in seen:
                continue
            seen.add(ident)
        out.append(item)
    return out


def _answer_settings(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) - set(ANSWER_SETTING_KEYS):
        raise ConfigError("answer_settings holds max_references and show_suggestions only")
    refs = value.get("max_references", 1)
    if isinstance(refs, bool) or not isinstance(refs, int) or not 1 <= refs <= MAX_REFERENCES:
        raise ConfigError(f"max_references must be a number from 1 to {MAX_REFERENCES}")
    if not isinstance(value.get("show_suggestions", True), bool):
        raise ConfigError("show_suggestions must be true or false")
    return dict(value)


def validate_config_body(payload: Any, *, create: bool) -> dict[str, Any]:
    """Body of ``POST /backend/configs`` (``create``) or ``PUT /backend/configs/<id>``. Only the fields of a config
    are allowed: any other key (a model, a prompt, a version, an owner) is refused, and the message names it.
    A group with no contexts is kept as it is.

    The result has ``name``, ``description`` and ``versioned`` (a create with a versioned field writes version 1)
    for a create. A save has ``versioned`` too: it is true when the body holds a version field or ``base_version``,
    and then it has ``base_version`` and replaces the whole field set (a missing field is empty). A body with
    only ``name`` and/or ``description`` is a rename: ``versioned`` is false and no version field is read.
    ``name`` and ``description`` are in the result only when the body had them.
    """
    allowed = VERSION_FIELDS | {"name", "description"} | (set() if create else {"base_version"})
    if not isinstance(payload, dict):
        raise ConfigError("body must be a JSON object")
    unknown = sorted(str(key)[:50] for key in set(payload) - allowed)
    if unknown:
        raise ConfigError(f"unknown field in the body: {', '.join(unknown[:10])}")
    for field in ("name", "description"):
        if isinstance(payload.get(field), str) and "\x00" in payload[field]:    # PostgreSQL refuses a NUL byte in text
            raise ConfigError(f"{field} must not contain a NUL byte")
    out: dict[str, Any] = {}
    if create:
        out.update(name=clean_name(payload.get("name")), description=clean_description(payload.get("description")),
                   versioned=bool(set(payload) & VERSION_FIELDS))
    else:
        versioned = bool(set(payload) & (VERSION_FIELDS | {"base_version"}))
        if "name" in payload:
            out["name"] = clean_name(payload["name"])
        if "description" in payload:
            out["description"] = clean_description(payload["description"])
        out["versioned"] = versioned
        if not versioned:
            if not {"name", "description"} & set(payload):
                raise ConfigError("base_version is required: the version number the form was loaded from")
            return out
        base = payload.get("base_version")
        if isinstance(base, bool) or not isinstance(base, int) or base < 0:
            raise ConfigError("base_version is required: the version number the form was loaded from")
        out["base_version"] = base
    contexts = validate_config_contexts({"overall_context_ids": payload.get("overall_context_ids", []),
                                         "group_contexts": payload.get("group_contexts", [])})
    guidance = _text(payload.get("guidance"), "guidance", MAX_CONTEXT_CHARS)
    out.update(sources=_int_list(payload.get("sources", []), "sources", MAX_SOURCES_PER_RUN),
               exclusions=_exclusions(payload.get("exclusions", [])), guidance=guidance,
               overall=contexts["overall"], groups=contexts["groups"],
               answer_settings=_answer_settings(payload.get("answer_settings", {})),
               change_note=_text(payload.get("change_note"), "change_note", MAX_NOTE_CHARS))
    return out


def _catalog_rows(session: Session, project_id: int, exclusions: list[dict[str, Any]], *, live_only: bool
                  ) -> tuple[dict[tuple[int, str], str], set[tuple[int, str]]]:
    """The catalog rows that the catalog picks of ``exclusions`` point at, in at most two queries (one for the
    document keys, one for the categories): ``{(source_id, key): name}`` and ``{(source_id, category)}``.
    ``live_only`` leaves out the rows that a sync marked removed."""
    documents = [e for e in exclusions if e["kind"] == "document"]
    categories = [e for e in exclusions if e["kind"] == "category"]
    named: dict[tuple[int, str], str] = {}
    listed: set[tuple[int, str]] = set()
    live = [CatalogItem.removed_at.is_(None)] if live_only else []
    if documents:
        rows = session.execute(scoped_select(
            CatalogItem, project_id, CatalogItem.source_id.in_({e["source_id"] for e in documents}),
            CatalogItem.item_key.in_({e["key"] for e in documents}), *live)
            .with_only_columns(CatalogItem.source_id, CatalogItem.item_key, CatalogItem.name))
        named = {(source_id, key): name for source_id, key, name in rows}
    if categories:
        category_of = CatalogItem.metadata_["category"].as_string()
        rows = session.execute(scoped_select(
            CatalogItem, project_id, CatalogItem.source_id.in_({e["source_id"] for e in categories}),
            category_of.in_({e["category"] for e in categories}), *live)
            .with_only_columns(CatalogItem.source_id, category_of).distinct())
        listed = {(source_id, category) for source_id, category in rows}
    return named, listed


def _checked_exclusions(session: Session, project_id: int, sources: list[int], exclusions: list[dict[str, Any]]
                        ) -> list[dict[str, Any]]:
    """Every catalog pick is of a source of the same body and of a key or a category that the source listed once
    (a row a later sync removed still counts: the pick stays valid). A document pick gets the catalog name."""
    for entry in exclusions:
        if entry["kind"] != "text" and entry["source_id"] not in sources:
            raise ConfigError("exclusions: a catalog entry needs its source in sources")
    named, listed = _catalog_rows(session, project_id, exclusions, live_only=False)
    out = []
    for entry in exclusions:
        if entry["kind"] == "document":
            if (entry["source_id"], entry["key"]) not in named:
                raise ConfigError("exclusions: a document is not in the catalog of its source")
            out.append({**entry, "name": named[(entry["source_id"], entry["key"])]})
        else:
            if entry["kind"] == "category" and (entry["source_id"], entry["category"]) not in listed:
                raise ConfigError("exclusions: a category is not in the catalog of its source")
            out.append(entry)
    return out


def missing_exclusions(session: Session, project_id: int, exclusions: list[dict[str, Any]] | None) -> list[int]:
    """Positions of the catalog picks that have no live catalog row now (a re-sync removed the item or the category).
    A text exclusion is never listed. The stored list is not changed: the pick stays and is only marked."""
    entries = exclusions or []
    if not any(e.get("kind") in ("document", "category") for e in entries):
        return []
    named, listed = _catalog_rows(session, project_id, entries, live_only=True)
    return [i for i, e in enumerate(entries)
            if (e["kind"] == "document" and (e["source_id"], e["key"]) not in named)
            or (e["kind"] == "category" and (e["source_id"], e["category"]) not in listed)]


def _version_values(session: Session, project_id: int, data: dict[str, Any]) -> dict[str, Any]:
    """The checked columns of a new version: every source is live and in the project and the primary sources come
    first, every catalog pick points at a catalog row of a source of the body, every context is live."""
    ids = data["sources"]
    if ids:
        roles = dict(session.execute(scoped_select(Source, project_id, Source.id.in_(ids), Source.is_deleted.is_(False))
                                     .with_only_columns(Source.id, Source.role)).all())
        if set(roles) != set(ids):
            raise ConfigError("sources: one of the sources does not exist")
        flags = [roles[i] == PRIMARY_ROLE for i in ids]
        if flags != sorted(flags, reverse=True):
            raise ConfigError("sources: the primary sources come first")
    exclusions = _checked_exclusions(session, project_id, ids, data["exclusions"])
    wanted = list(data["overall"]) + [i for ids in data["groups"].values() for i in ids]
    current = current_version_ids(session, project_id, wanted)
    return {"sources": data["sources"], "exclusions": exclusions, "guidance": data["guidance"],
            "overall_context_version_ids": [current[i] for i in data["overall"]],
            "group_contexts": [{"group": name, "context_version_ids": [current[i] for i in ids]}
                               for name, ids in data["groups"].items()],
            "answer_settings": data["answer_settings"], "change_note": data["change_note"]}


def _write_version(session: Session, project_id: int, user_id: int | None, config: Config, values: dict[str, Any]) -> ConfigVersion:
    row = new_scoped(ConfigVersion, project_id, config_id=config.id, version=config.current_version + 1,
                     created_by=user_id, created_at=utcnow(), **values)
    session.add(row)
    config.current_version += 1
    config.updated_at = utcnow()
    flush_version(session)
    return row


def create_full_config(session: Session, project_id: int, user_id: int | None, data: dict[str, Any]) -> Config:
    """A config; with a versioned field in the body it also gets version 1. Every check runs before a row is added."""
    values = _version_values(session, project_id, data) if data["versioned"] else None
    config = create_config(session, project_id, user_id, data)
    if values is not None:
        _write_version(session, project_id, user_id, config, values)
    return config


def save_config(session: Session, project_id: int, user_id: int | None, config: Config, data: dict[str, Any]) -> ConfigVersion | None:
    """Write the next version, and apply a ``name`` or ``description`` of the body to the config row.

    A ``base_version`` that is not the current one means another save came first. A rename (``versioned`` false)
    changes the row only and returns ``None``. Every check runs before the row changes, so a refused save renames nothing.
    """
    values = None
    if data["versioned"]:
        if data["base_version"] != config.current_version:
            raise VersionConflict
        values = _version_values(session, project_id, data)
    renamed = False
    for field in ("name", "description"):
        if field in data and getattr(config, field) != data[field]:
            setattr(config, field, data[field])
            renamed = True
    if values is None:
        if renamed:
            config.updated_at = utcnow()
            session.flush()
        return None
    return _write_version(session, project_id, user_id, config, values)


MAX_ANSWER_PICKS = MAX_OPTIONS
ANSWER_ACTIONS = ("pick", "remove", "rephrase")
ANSWER_KEYS = frozenset({"position", "text", *ANSWER_ACTIONS})
ANSWER_NOTE = "clarifications answered"
ANSWER_CONFLICT_MESSAGE = "the exclusions or the catalog changed, reload"


class AnswerConflict(Exception):
    """An answer does not fit the current check: the line has another text, or an option is no longer offered."""


def _answer_pick(option: Any) -> dict[str, Any]:
    """One option by its identity: ``{kind, source_id, key}`` or ``{kind, source_id, category}``, and nothing else."""
    bad = ConfigError("each pick is {kind: document, source_id, key} or {kind: category, source_id, category}")
    if not isinstance(option, dict) or option.get("kind") not in ("document", "category") or "name" in option:
        raise bad
    try:
        return _exclusion(option)
    except ConfigError:
        raise bad from None


def _answer(entry: Any) -> dict[str, Any]:
    """One answer with its checked action: ``pick`` a list of identities, ``remove`` true, or ``rephrase`` a new text."""
    bad = ConfigError("each answer is {position, text} with one of pick, remove or rephrase")
    if not isinstance(entry, dict) or set(entry) - ANSWER_KEYS:
        raise bad
    position, text = entry.get("position"), entry.get("text")
    if isinstance(position, bool) or not isinstance(position, int) or not 0 <= position < MAX_EXCLUSIONS:
        raise bad
    if not isinstance(text, str) or len(text) > MAX_EXCLUSION_CHARS or "\x00" in text:
        raise bad
    actions = [name for name in ANSWER_ACTIONS if name in entry]
    if len(actions) != 1:
        raise bad
    action, value = actions[0], entry[actions[0]]
    if action == "pick":
        if not isinstance(value, list) or not 1 <= len(value) <= MAX_ANSWER_PICKS:
            raise ConfigError(f"pick is a list of 1 to {MAX_ANSWER_PICKS} options")
        value = [_answer_pick(option) for option in value]
    elif action == "remove":
        if value is not True:
            raise ConfigError("remove is true")
    else:
        value = _text(value, "rephrase", MAX_EXCLUSION_CHARS)
        if value is None:
            raise ConfigError(f"rephrase is text of 1 to {MAX_EXCLUSION_CHARS} characters")
    return {"position": position, "text": text, "action": action, "value": value}


def validate_answers(payload: Any) -> dict[str, Any]:
    """Body of ``POST /backend/configs/<id>/exclusions/answers``: ``base_version`` and 1 to ``MAX_EXCLUSIONS`` answers,
    each position once. The result has ``base_version`` and ``answers`` (position, text, action, value)."""
    if not isinstance(payload, dict):
        raise ConfigError("body must be a JSON object")
    unknown = sorted(str(key)[:50] for key in set(payload) - {"base_version", "answers"})
    if unknown:
        raise ConfigError(f"unknown field in the body: {', '.join(unknown[:10])}")
    base = payload.get("base_version")
    if isinstance(base, bool) or not isinstance(base, int) or base < 0:
        raise ConfigError("base_version is required: the version number the form was loaded from")
    raw = payload.get("answers")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_EXCLUSIONS:
        raise ConfigError(f"answers must be a list of 1 to {MAX_EXCLUSIONS} answers")
    answers = [_answer(entry) for entry in raw]
    if len({a["position"] for a in answers}) != len(answers):
        raise ConfigError("each position is answered once")
    return {"base_version": base, "answers": answers}


def answer_exclusions(session: Session, project_id: int, user_id: int | None, config: Config, data: dict[str, Any]
                      ) -> ConfigVersion:
    """Write one version of the latest one with the answers laid over its exclusions.

    A pick replaces the line with the picked catalog entries, a removal drops the line and a rephrase replaces its text
    (the next check reads the new text). ``VersionConflict`` when ``base_version`` is not the current one;
    ``AnswerConflict`` when a line has another text now or an option is not offered by the check of the current catalog;
    ``ConfigError`` when the new list is longer than ``MAX_EXCLUSIONS``. No row is written in any of these cases.
    """
    latest = latest_config_version(session, project_id, config)
    if latest is None or data["base_version"] != config.current_version:
        raise VersionConflict
    exclusions = list(latest.exclusions or [])
    lines = {line["position"]: line for line in check_exclusions(session, project_id, latest)["lines"]}
    replaced: dict[int, list[dict[str, Any]]] = {}
    for answer in data["answers"]:
        line = lines.get(answer["position"])
        if line is None or line["text"] != answer["text"]:
            raise AnswerConflict
        if answer["action"] == "pick":
            offered = {_pick_identity(option) for option in line["options"]}
            if any(_pick_identity(pick) not in offered for pick in answer["value"]):
                raise AnswerConflict
            replaced[answer["position"]] = _checked_exclusions(session, project_id, version_source_ids(latest), answer["value"])
        elif answer["action"] == "remove":
            replaced[answer["position"]] = []
        else:
            replaced[answer["position"]] = [{"kind": "text", "text": answer["value"]}]
    new: list[dict[str, Any]] = []
    for position, entry in enumerate(exclusions):
        new.extend(replaced.get(position, [entry]))
    new = _without_repeated_picks(new)
    if len(new) > MAX_EXCLUSIONS:
        raise ConfigError(f"exclusions must be a list of at most {MAX_EXCLUSIONS} items")
    values = {field: deepcopy(getattr(latest, field)) for field in COPIED_FIELDS}
    values["exclusions"] = new
    values["change_note"] = ANSWER_NOTE
    return _write_version(session, project_id, user_id, config, values)


def copy_config(session: Session, project_id: int, user_id: int | None, source: Config) -> Config:
    """A new config named ``Copy of <name>`` with the latest version of the original as its version 1 (none when it has none)."""
    copy = create_config(session, project_id, user_id, {"name": (COPY_PREFIX + source.name)[:MAX_NAME_CHARS],
                                                        "description": source.description})
    latest = latest_config_version(session, project_id, source)
    if latest is not None:
        values = {field: deepcopy(getattr(latest, field)) for field in COPIED_FIELDS}
        _write_version(session, project_id, user_id, copy, {**values, "change_note": f"copied from version {latest.version}"})
    return copy


def version_source_ids(version: ConfigVersion) -> list[int]:
    """The source ids a version lists, in its order. The one place that reads the ``sources`` column."""
    return [int(i) for i in version.sources or []]


def sources_used_by(session: Session, project_id: int, source_id: int) -> list[dict[str, Any]]:
    """Live configs whose current version lists the source; older versions never count."""
    return [{"config_id": version.config_id, "name": name}
            for version, name in latest_config_versions(session, project_id) if source_id in version_source_ids(version)]


def parse_config_ids(raw: str) -> list[int]:
    """The ``configs`` query value of a source delete: a comma list of ids, digits only, at most ``MAX_CONFIG_IDS``.

    The route reads a missing or empty value as an empty list and calls this only for a non-empty one. Anything else
    is refused, never guessed, so a confirm always names the configs the admin saw. A part is cut at
    the digits of ``MAX_ID`` before ``int`` runs, because a very long digit string makes ``int`` raise.
    """
    parts = raw.split(",")
    if len(parts) > MAX_CONFIG_IDS or not all(
            part.isascii() and part.isdigit() and len(part) <= len(str(MAX_ID)) for part in parts):
        raise ConfigError(f"configs must be a comma list of at most {MAX_CONFIG_IDS} positive numbers up to {MAX_ID}")
    return _int_list([int(part) for part in parts], "configs", MAX_CONFIG_IDS)


def remove_source_from_configs(session: Session, project_id: int, user_id: int | None, source: Source,
                               config_ids: list[int]) -> None:
    """Give each named config a new version that is a copy of its current one without the source.

    The other sources keep their order. Exclusions are copied as they are: a catalog pick names its source and stays
    in the list, and the check of the text lines never reads the rows of a deleted source.
    Raises ``VersionConflict`` when a save of the same config wins the race; the session is rolled back then.
    """
    configs = session.execute(scoped_select(Config, project_id, Config.id.in_(config_ids), Config.is_deleted.is_(False))
                              .order_by(Config.id)).scalars().all()
    for config in configs:
        latest = latest_config_version(session, project_id, config)
        if latest is None:
            continue
        values = {field: deepcopy(getattr(latest, field)) for field in COPIED_FIELDS}
        values["sources"] = [i for i in version_source_ids(latest) if i != source.id]
        values["change_note"] = f"source {source.name} deleted"[:MAX_NOTE_CHARS]
        _write_version(session, project_id, user_id, config, values)


def default_answer_settings(session: Session, project_id: int) -> dict[str, Any]:
    """The admin values a new config form starts from; only these two keys leave the settings list."""
    wanted = {"run.max_references", "run.show_suggestions"}
    return {row["key"]: row["value"] for row in effective_settings(session, project_id) if row["key"] in wanted}


# ------------------------------------------------------------------ views


def _iso(value: Any) -> str | None:
    return value.isoformat() if value else None


def config_to_dict(config: Config) -> dict[str, Any]:
    return {"id": config.id, "name": config.name, "description": config.description,
            "current_version": config.current_version, "owner_user_id": config.owner_user_id,
            "created_at": _iso(config.created_at), "updated_at": _iso(config.updated_at)}


def version_to_dict(version: ConfigVersion) -> dict[str, Any]:
    return {"id": version.id, "config_id": version.config_id, "version": version.version,
            **{field: getattr(version, field) for field in COPIED_FIELDS}, "change_note": version.change_note,
            "created_by": version.created_by, "created_at": _iso(version.created_at)}


def version_contexts(session: Session, project_id: int, version: ConfigVersion | None) -> dict[str, Any]:
    """Names of the contexts of one version, with a flag for a deleted one."""
    if version is None:
        return {"overall": [], "groups": []}
    return {"overall": context_entries(session, project_id, [int(i) for i in version.overall_context_version_ids or []]),
            "groups": [{"group": e.get("group"),
                        "contexts": context_entries(session, project_id, [int(i) for i in e.get("context_version_ids") or []])}
                       for e in version.group_contexts or []]}


def config_detail(session: Session, project_id: int, config: Config) -> dict[str, Any]:
    """The config with its latest version, the names of its contexts, ``missing_exclusions`` and ``exclusion_check``
    (the lines of the text exclusions with their outcome, and the number of open questions)."""
    latest = latest_config_version(session, project_id, config)
    return {**config_to_dict(config), "latest": version_to_dict(latest) if latest else None,
            "contexts": version_contexts(session, project_id, latest),
            "missing_exclusions": missing_exclusions(session, project_id, latest.exclusions if latest else None),
            "exclusion_check": check_exclusions(session, project_id, latest)}


def version_detail(session: Session, project_id: int, version: ConfigVersion) -> dict[str, Any]:
    """One version with the names of its contexts and ``missing_exclusions``, a sibling of the stored fields."""
    return {**version_to_dict(version), "contexts": version_contexts(session, project_id, version),
            "missing_exclusions": missing_exclusions(session, project_id, version.exclusions)}


def get_version(session: Session, project_id: int, config: Config, number: int) -> ConfigVersion | None:
    return session.execute(scoped_select(ConfigVersion, project_id, ConfigVersion.config_id == config.id,
                                         ConfigVersion.version == number)).scalar_one_or_none()


def _page(session: Session, base, order: list, limit: int, offset: int, to_dict) -> dict[str, Any]:
    total = session.execute(select(func.count()).select_from(base.subquery())).scalar_one()
    rows = session.execute(base.order_by(*order).limit(limit).offset(offset)).scalars().all()
    return {"items": [to_dict(r) for r in rows], "total": int(total), "limit": limit, "offset": offset}


def list_configs(session: Session, project_id: int, limit: int, offset: int) -> dict[str, Any]:
    base = scoped_select(Config, project_id, Config.is_deleted.is_(False))
    return _page(session, base, [Config.updated_at.desc(), Config.id.desc()], limit, offset, config_to_dict)


def list_versions(session: Session, project_id: int, config: Config, limit: int, offset: int) -> dict[str, Any]:
    """One short row per version, newest first; the full body of a version is the detail route, so the list stays small."""
    base = scoped_select(ConfigVersion, project_id, ConfigVersion.config_id == config.id)
    return _page(session, base, [ConfigVersion.version.desc()], limit, offset,
                 lambda v: {"id": v.id, "version": v.version, "change_note": v.change_note,
                            "created_by": v.created_by, "created_at": _iso(v.created_at)})


def config_labels(session: Session, project_id: int, runs: list[Run]) -> dict[int, dict[str, Any]]:
    """``{run.id: {"config_name", "config_version"}}`` for the runs that have a config, in at most two queries.

    A run that started shows the version it pinned, or ``None`` when it pinned none (the config had no version
    then): a later save never gives it a version it did not use. A new draft shows the latest version number
    (``None`` when the config has no version). A draft clone shows only the version it copied: a clone does not
    pin again, so its start never uses the latest version. A deleted config keeps its name, because the run is history.
    A run with no config has no entry.
    """
    config_ids = sorted({r.config_id for r in runs if r.config_id})
    if not config_ids:
        return {}
    configs = {c.id: c for c in session.execute(scoped_select(Config, project_id, Config.id.in_(config_ids))).scalars()}
    pinned_ids = sorted({r.config_version_id for r in runs if r.config_version_id})
    pinned = {v.id: v.version for v in session.execute(
        scoped_select(ConfigVersion, project_id, ConfigVersion.id.in_(pinned_ids))).scalars()} if pinned_ids else {}
    labels = {}
    for run in runs:
        config = configs.get(run.config_id)
        if config is not None:
            if run.config_version_id:
                version = pinned.get(run.config_version_id)
            else:
                is_new_draft = run.status == lifecycle.DRAFT and run.relation != lifecycle.CLONE_RELATION
                version = (config.current_version or None) if is_new_draft else None
            labels[run.id] = {"config_name": config.name, "config_version": version}
    return labels
