"""Reusable contexts: named, versioned background texts of a project.

A text change makes a new ``context_version``; a config version and a run keep the version
ids they used, so an edit never changes a past run. Delete is soft (``context.is_deleted``)
because ``context_version`` rows cascade on a context row delete and the saved versions
must keep their text. Functions flush and never commit; the route commits.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import String, cast, select, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db.base import utcnow
from ..db.models import Config, ConfigVersion, Context, ContextVersion, Run, RunQuestion
from ..db.scoped import new_scoped, scoped_get, scoped_select
from ..runs import lifecycle
from .join import JoinedContext, join_question_context, texts_of

MAX_CONTEXT_CHARS = 20000
MAX_NAME_CHARS = 255
MAX_DESCRIPTION_CHARS = 2000
MAX_TAGS = 20
MAX_TAG_CHARS = 64
MAX_CONTEXTS_PER_LEVEL = 20
MAX_GROUPS = 200
MAX_GROUP_CHARS = 255
COPY_PREFIX = "Copy of "


class ContextError(ValueError):
    """A user-facing problem with a context (bad input); the message is fixed text."""


class VersionConflict(Exception):
    """Another save made the same version number first."""


class AttachRefused(Exception):
    """The run is past the point where a question can take a context."""


def _clean_name(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_NAME_CHARS:
        raise ContextError("name is required (at most 255 characters)")
    return value.strip()


def _clean_description(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > MAX_DESCRIPTION_CHARS:
        raise ContextError("description must be text of at most 2000 characters")
    return value.strip() or None


def _clean_text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_CONTEXT_CHARS:
        raise ContextError(f"text is required (1 to {MAX_CONTEXT_CHARS} characters)")
    return value


def _clean_tags(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_TAGS:
        raise ContextError(f"tags must be a list of at most {MAX_TAGS} items")
    tags: list[str] = []
    for tag in value:
        if not isinstance(tag, str) or not tag.strip() or len(tag.strip()) > MAX_TAG_CHARS:
            raise ContextError(f"each tag is text of 1 to {MAX_TAG_CHARS} characters")
        if tag.strip() not in tags:
            tags.append(tag.strip())
    return tags


_CLEANERS = {"name": _clean_name, "description": _clean_description, "text": _clean_text, "tags": _clean_tags}


def validate_context(payload: Any, *, partial: bool = False) -> dict[str, Any]:
    """Body of ``POST`` (all of name and text) or ``PUT`` (``partial``: any of the four fields)."""
    if not isinstance(payload, dict):
        raise ContextError("body must be a JSON object")
    if set(payload) - set(_CLEANERS):
        raise ContextError("unknown field in the body")
    if partial and not payload:
        raise ContextError("nothing to change")
    if not partial and not {"name", "text"} <= set(payload):
        raise ContextError("name and text are required")
    return {key: _CLEANERS[key](value) for key, value in payload.items()}


def context_to_dict(context: Context) -> dict[str, Any]:
    return {
        "id": context.id, "name": context.name, "description": context.description, "text": context.text,
        "tags": list(context.tags or []), "owner_user_id": context.owner_user_id, "version": context.version,
        "created_at": context.created_at.isoformat() if context.created_at else None,
        "updated_at": context.updated_at.isoformat() if context.updated_at else None,
    }


def _flush_version(session: Session) -> None:
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise VersionConflict from exc


def _add_version(session: Session, project_id: int, context: Context, text: str) -> None:
    session.add(new_scoped(ContextVersion, project_id, context_id=context.id, version=context.version,
                           text=text, created_at=utcnow()))


def create_context(session: Session, project_id: int, user_id: int | None, data: dict[str, Any]) -> Context:
    context = new_scoped(Context, project_id, name=data["name"], description=data.get("description"),
                         text=data["text"], tags=data.get("tags", []), owner_user_id=user_id, version=1)
    session.add(context)
    session.flush()
    _add_version(session, project_id, context, context.text)
    session.flush()
    return context


def update_context(session: Session, project_id: int, context: Context, data: dict[str, Any]) -> Context:
    """Apply a validated partial body. Only a text change adds a version: only the text reaches the model."""
    for key in ("name", "description", "tags"):
        if key in data:
            setattr(context, key, data[key])
    if "text" in data and data["text"] != context.text:
        context.text = data["text"]
        context.version += 1
        _add_version(session, project_id, context, context.text)
    context.updated_at = utcnow()
    _flush_version(session)
    return context


def copy_context(session: Session, project_id: int, user_id: int | None, source: Context) -> Context:
    name = (COPY_PREFIX + source.name)[:MAX_NAME_CHARS]
    return create_context(session, project_id, user_id, {
        "name": name, "description": source.description, "text": source.text, "tags": list(source.tags or [])})


def soft_delete_context(session: Session, context: Context) -> None:
    context.is_deleted = True
    context.updated_at = utcnow()
    session.flush()


# ------------------------------------------------------------------ configs


def _latest_config_versions(session: Session, project_id: int):
    """``(ConfigVersion, config name)`` of every live config, newest version only."""
    stmt = (scoped_select(ConfigVersion, project_id)
            .join(Config, (Config.id == ConfigVersion.config_id) & (ConfigVersion.version == Config.current_version))
            .where(Config.is_deleted.is_(False)).add_columns(Config.name).order_by(Config.id))
    return session.execute(stmt).all()


def _version_ids_of(version: ConfigVersion) -> list[int]:
    ids = [int(i) for i in version.overall_context_version_ids or []]
    for entry in version.group_contexts or []:
        ids.extend(int(i) for i in entry.get("context_version_ids") or [])
    return ids


def contexts_used_by(session: Session, project_id: int, context_id: int) -> list[dict[str, Any]]:
    """Live configs whose latest version names any version of the context."""
    mine = {v.id for v in session.execute(
        scoped_select(ContextVersion, project_id, ContextVersion.context_id == context_id)).scalars()}
    return [{"config_id": version.config_id, "name": name}
            for version, name in _latest_config_versions(session, project_id) if mine & set(_version_ids_of(version))]


def _entries(session: Session, project_id: int, version_ids: list[int]) -> list[dict[str, Any]]:
    if not version_ids:
        return []
    found = {v.id: v for v in session.execute(
        scoped_select(ContextVersion, project_id, ContextVersion.id.in_(sorted(set(version_ids))))).scalars()}
    contexts = {c.id: c for c in session.execute(
        scoped_select(Context, project_id, Context.id.in_(sorted({v.context_id for v in found.values()})))).scalars()}
    out = []
    for version_id in version_ids:
        version = found.get(version_id)
        context = contexts.get(version.context_id) if version else None
        out.append({"context_id": version.context_id if version else None, "version_id": version_id,
                    "name": context.name if context else None, "deleted": context is None or context.is_deleted})
    return out


def config_deleted_contexts(session: Session, project_id: int, version: ConfigVersion | None) -> list[dict[str, Any]]:
    """Entries of a config version whose context was deleted (a run on this version cannot start)."""
    if version is None:
        return []
    return [e for e in _entries(session, project_id, _version_ids_of(version)) if e["deleted"]]


def get_live_config(session: Session, project_id: int, config_id: int) -> Config | None:
    config = scoped_get(session, Config, project_id, config_id)
    return None if config is None or config.is_deleted else config


def validate_new_config(payload: Any) -> dict[str, Any]:
    """Body of ``POST /backend/configs``: ``{"name", "description"?}``, unknown keys refused."""
    if not isinstance(payload, dict) or set(payload) - {"name", "description"}:
        raise ContextError("body must be an object with name and description")
    return {"name": _clean_name(payload.get("name")), "description": _clean_description(payload.get("description"))}


def create_config(session: Session, project_id: int, user_id: int | None, data: dict[str, Any]) -> Config:
    """A config with no version yet (``current_version`` 0); the first attach writes version 1."""
    config = new_scoped(Config, project_id, name=data["name"], description=data["description"],
                        current_version=0, owner_user_id=user_id)
    session.add(config)
    session.flush()
    return config


def latest_config_version(session: Session, project_id: int, config: Config) -> ConfigVersion | None:
    return session.execute(scoped_select(
        ConfigVersion, project_id, ConfigVersion.config_id == config.id, ConfigVersion.version == config.current_version)
    ).scalar_one_or_none()


def config_contexts_view(session: Session, project_id: int, config: Config) -> dict[str, Any]:
    version = latest_config_version(session, project_id, config)
    overall = [int(i) for i in (version.overall_context_version_ids if version else None) or []]
    groups = [(e.get("group"), [int(i) for i in e.get("context_version_ids") or []])
              for e in (version.group_contexts if version else None) or []]
    return {"config_id": config.id, "version": config.current_version,
            "overall": _entries(session, project_id, overall),
            "groups": [{"group": name, "contexts": _entries(session, project_id, ids)} for name, ids in groups]}


def _id_list(value: Any) -> list[int]:
    if (not isinstance(value, list) or len(value) > MAX_CONTEXTS_PER_LEVEL
            or any(isinstance(i, bool) or not isinstance(i, int) or i <= 0 for i in value)):
        raise ContextError(f"context ids are a list of at most {MAX_CONTEXTS_PER_LEVEL} numbers")
    return list(dict.fromkeys(value))


def validate_context_ids(payload: Any) -> list[int]:
    """Body of the question attach: ``{"context_ids": [id]}``."""
    if not isinstance(payload, dict) or set(payload) != {"context_ids"}:
        raise ContextError("body must be {\"context_ids\": [...]}")
    return _id_list(payload["context_ids"])


def validate_config_contexts(payload: Any) -> dict[str, Any]:
    """``{"overall_context_ids"?: [id], "group_contexts"?: [{"group", "context_ids"}]}``; a missing key keeps the value."""
    if not isinstance(payload, dict) or set(payload) - {"overall_context_ids", "group_contexts"}:
        raise ContextError("body must be an object with overall_context_ids and group_contexts")
    out: dict[str, Any] = {}
    if "overall_context_ids" in payload:
        out["overall"] = _id_list(payload["overall_context_ids"])
    if "group_contexts" in payload:
        groups = payload["group_contexts"]
        if not isinstance(groups, list) or len(groups) > MAX_GROUPS:
            raise ContextError(f"group_contexts is a list of at most {MAX_GROUPS} groups")
        seen: dict[str, list[int]] = {}
        for entry in groups:
            if (not isinstance(entry, dict) or set(entry) != {"group", "context_ids"}
                    or not isinstance(entry["group"], str) or not entry["group"] or len(entry["group"]) > MAX_GROUP_CHARS):
                raise ContextError("each group is {group, context_ids}")
            if entry["group"] in seen:
                raise ContextError("a group appears once")
            seen[entry["group"]] = _id_list(entry["context_ids"])
        out["groups"] = seen
    if not out:
        raise ContextError("nothing to change")
    return out


def current_version_ids(session: Session, project_id: int, context_ids: list[int]) -> dict[int, int]:
    """Version id of the current text of each live context; an unknown, deleted or foreign id is refused."""
    if not context_ids:
        return {}
    contexts = {c.id: c for c in session.execute(
        scoped_select(Context, project_id, Context.id.in_(sorted(set(context_ids))), Context.is_deleted.is_(False))).scalars()}
    if len(contexts) != len(set(context_ids)):
        raise ContextError("unknown context")
    pairs = [(c.id, c.version) for c in contexts.values()]
    rows = session.execute(scoped_select(
        ContextVersion, project_id, tuple_(ContextVersion.context_id, ContextVersion.version).in_(pairs))).scalars()
    return {v.context_id: v.id for v in rows}


def set_config_contexts(session: Session, project_id: int, user_id: int | None, config: Config,
                        data: dict[str, Any]) -> ConfigVersion:
    """Write a new config version that copies the latest one with the contexts changed."""
    latest = latest_config_version(session, project_id, config)
    wanted = list(data.get("overall", [])) + [i for ids in data.get("groups", {}).values() for i in ids]
    current = current_version_ids(session, project_id, wanted)
    overall = ([current[i] for i in data["overall"]] if "overall" in data
               else [int(i) for i in (latest.overall_context_version_ids if latest else None) or []])
    if "groups" in data:
        groups = [{"group": name, "context_version_ids": [current[i] for i in ids]}
                  for name, ids in data["groups"].items() if ids]
    else:
        groups = [dict(e) for e in (latest.group_contexts if latest else None) or []]
    row = new_scoped(
        ConfigVersion, project_id, config_id=config.id, version=config.current_version + 1,
        sources=list(latest.sources) if latest else [], exclusions=list(latest.exclusions) if latest else [],
        guidance=latest.guidance if latest else None, overall_context_version_ids=overall, group_contexts=groups,
        answer_settings=dict(latest.answer_settings) if latest else {}, created_by=user_id, created_at=utcnow(),
        change_note="contexts changed")
    session.add(row)
    config.current_version += 1
    config.updated_at = utcnow()
    _flush_version(session)
    return row


# ---------------------------------------------------------------- questions


def set_question_contexts(session: Session, project_id: int, run: Run, question: RunQuestion,
                          context_ids: list[int], limit: int) -> list[int]:
    """Attach contexts to one question; returns the version ids written.

    The size limit refuses only a list whose joined text passes the limit and is longer than the joined text of the
    stored list, so removing or shrinking contexts is always allowed, also after the limit was lowered.

    The check and the write are one conditional update: Resume, Start or a second attach can
    change the run between a read and a write.
    """
    current = current_version_ids(session, project_id, context_ids)
    version_ids = [current[i] for i in context_ids]
    texts = texts_of(session, project_id, set(version_ids))
    snapshot = {"limit": limit, "run": run.extra_context, "texts": texts, "questions": {str(question.id): {"ids": version_ids}}}
    joined: JoinedContext = join_question_context(snapshot, question)
    if len(joined.text) > limit:
        stored_ids = [int(i) for i in question.context_version_ids or []]
        stored = {**snapshot, "texts": texts_of(session, project_id, set(stored_ids)),
                  "questions": {str(question.id): {"ids": stored_ids}}}
        if len(joined.text) > len(join_question_context(stored, question).text):
            raise ContextError("the question, run and file contexts of this question pass the size limit")
    session.execute(select(Run.id).where(Run.id == run.id).with_for_update())
    open_run = select(Run.id).where(Run.id == run.id, Run.status.in_(sorted(lifecycle.USER_DRIVEN)),
                                    cast(Run.context_snapshot, String) == "{}")
    done = session.execute(update(RunQuestion).where(
        RunQuestion.id == question.id, RunQuestion.project_id == project_id, RunQuestion.run_id.in_(open_run)
    ).values(context_version_ids=version_ids))
    if done.rowcount != 1:
        raise AttachRefused
    session.flush()
    return version_ids


def get_live_context(session: Session, project_id: int, context_id: int) -> Context | None:
    context = scoped_get(session, Context, project_id, context_id)
    return None if context is None or context.is_deleted else context
