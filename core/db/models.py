"""ORM models for every table of PLAN.md §3. All tables are project scoped.

Status values are plain strings (see ``core/runs/lifecycle.py``) so adding a state is
a code change, not a migration. Embeddings are stored as JSON lists until the
pgvector column lands with the retrieval work (M4).
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import (
    Boolean, DateTime, Float, ForeignKey, Index, Integer, LargeBinary, String, Text, UniqueConstraint,
)
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..runs.lifecycle import CLAIMABLE
from .base import Base, JSONType, PkType, ProjectScoped, Timestamped

# Rows the claim and the queue position read: claimable status and no cancel request.
# Migration 0004 spells the same text out; a test keeps the two equal.
WAITING_INDEX_PREDICATE = "cancel_requested = false AND status IN ({})".format(
    ", ".join(f"'{status}'" for status in sorted(CLAIMABLE))
)


def _pk() -> Mapped[int]:
    return mapped_column(PkType, primary_key=True, autoincrement=True)


def _json(nullable: bool = True, default: Any = None) -> Mapped[Any]:
    if default is None:
        return mapped_column(JSONType, nullable=nullable)
    return mapped_column(JSONType, nullable=nullable, default=default)


# --------------------------------------------------------------------------- sources


class Source(ProjectScoped, Timestamped, Base):
    __tablename__ = "source"

    id: Mapped[int] = _pk()
    type: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    scope: Mapped[dict[str, Any]] = _json(nullable=False, default=dict)
    credential_ref: Mapped[str | None] = mapped_column(String(255))
    toolkit_id: Mapped[int | None] = mapped_column(Integer)
    index_name: Mapped[str | None] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="primary")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sync_state: Mapped[str] = mapped_column(String(32), nullable=False, default="idle")
    sync_lock_owner: Mapped[str | None] = mapped_column(String(128))
    sync_lock_until: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_sync_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_sync_report: Mapped[dict[str, Any] | None] = _json()
    item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ok")
    error: Mapped[str | None] = mapped_column(Text)
    is_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class SourceSync(ProjectScoped, Base):
    __tablename__ = "source_sync"

    id: Mapped[int] = _pk()
    source_id: Mapped[int] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"), nullable=False, index=True)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id", ondelete="SET NULL"), index=True)
    decision: Mapped[str | None] = mapped_column(String(32))
    added: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    changed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    removed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unchanged: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    started_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="running")
    report: Mapped[dict[str, Any] | None] = _json()
    # Set when a process claims the finished index for finalisation (status running -> finalising).
    claimed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # The refresh of the source's knowledge map that this sync asked for; empty when it asked for none.
    map_state: Mapped[str | None] = mapped_column(String(16))
    map_claimed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # The sealed session of the refresh; empty again as soon as the refresh cannot or need not use it.
    map_credential: Mapped[bytes | None] = mapped_column(LargeBinary)


# The states of ``source_sync.map_state``. ``unchanged`` is only written into a report, never into the column.
MAP_DUE, MAP_RUNNING, MAP_DONE, MAP_FAILED = "due", "running", "done", "failed"
MAP_SKIPPED, MAP_WAITING, MAP_UNCHANGED = "skipped", "waiting", "unchanged"
# Only other modules read the states; listed as exports so that code analysis does not report them as unused.
__all__ = ["MAP_DONE", "MAP_DUE", "MAP_FAILED", "MAP_RUNNING", "MAP_SKIPPED", "MAP_UNCHANGED", "MAP_WAITING"]

# The rows the claim of a refresh reads. The claim query repeats this text, so the planner can use the index.
# Migration 0010 spells the same text out; a test keeps the two equal.
MAP_DUE_PREDICATE = "map_state IN ('due', 'running')"
Index("ix_source_sync_map_due", SourceSync.map_state, postgresql_where=sa_text(MAP_DUE_PREDICATE))


class SourceSyncItem(ProjectScoped, Base):
    """One item of a source as one sync saw it: the list of items and versions a run used.

    Copied from the live catalog rows when the sync finishes, so a later sync never changes it."""

    __tablename__ = "source_sync_item"

    id: Mapped[int] = _pk()
    sync_id: Mapped[int] = mapped_column(ForeignKey("source_sync.id", ondelete="CASCADE"), nullable=False, index=True)
    item_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    name: Mapped[str] = mapped_column(String(1024), nullable=False)
    version: Mapped[str | None] = mapped_column(String(255))
    url: Mapped[str | None] = mapped_column(Text)


class CatalogItem(ProjectScoped, Base):
    __tablename__ = "catalog_item"
    __table_args__ = (UniqueConstraint("source_id", "item_key", name="uq_catalog_item_source_key"),)

    id: Mapped[int] = _pk()
    source_id: Mapped[int] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"), nullable=False, index=True)
    item_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(1024), nullable=False)
    url: Mapped[str | None] = mapped_column(Text)
    version: Mapped[str | None] = mapped_column(String(255))
    metadata_: Mapped[dict[str, Any]] = mapped_column("metadata", JSONType, nullable=False, default=dict)
    title_embedding: Mapped[list[Any] | None] = _json()
    first_seen_sync_id: Mapped[int | None] = mapped_column(ForeignKey("source_sync.id", ondelete="SET NULL"))
    last_seen_sync_id: Mapped[int | None] = mapped_column(ForeignKey("source_sync.id", ondelete="SET NULL"))
    removed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


# The catalog search filters live rows of one source by a name fragment or an exact category.
# Migration 0006 spells the same indexes out; a test keeps the two equal. The category index
# is declared after the class because its expression reads the mapped JSON column.
Index("ix_catalog_item_source_name", CatalogItem.source_id, sa_text("lower(name)"),
      postgresql_where=sa_text("removed_at IS NULL"))
Index("ix_catalog_item_source_category", CatalogItem.source_id, CatalogItem.metadata_["category"].as_string(),
      postgresql_where=sa_text("removed_at IS NULL"))


class CatalogRelation(ProjectScoped, Base):
    __tablename__ = "catalog_relation"
    __table_args__ = (UniqueConstraint("from_item_id", "to_item_id", "kind", name="uq_catalog_relation_from_to_kind"),)

    id: Mapped[int] = _pk()
    from_item_id: Mapped[int] = mapped_column(ForeignKey("catalog_item.id", ondelete="CASCADE"), nullable=False, index=True)
    to_item_id: Mapped[int] = mapped_column(ForeignKey("catalog_item.id", ondelete="CASCADE"), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    source_sync_id: Mapped[int | None] = mapped_column(ForeignKey("source_sync.id", ondelete="SET NULL"))
    confidence: Mapped[float | None] = mapped_column(Float)


class Topic(ProjectScoped, Base):
    __tablename__ = "topic"

    id: Mapped[int] = _pk()
    item_id: Mapped[int] = mapped_column(ForeignKey("catalog_item.id", ondelete="CASCADE"), nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(512), nullable=False)
    summary: Mapped[str | None] = mapped_column(Text)
    embedding: Mapped[list[Any] | None] = _json()
    extracted_by_prompt_version: Mapped[int | None] = mapped_column(Integer)


class TopicChunk(ProjectScoped, Base):
    __tablename__ = "topic_chunk"

    id: Mapped[int] = _pk()
    topic_id: Mapped[int] = mapped_column(ForeignKey("topic.id", ondelete="CASCADE"), nullable=False, index=True)
    chunk_id: Mapped[str] = mapped_column(String(255), nullable=False)
    page_number: Mapped[int | None] = mapped_column(Integer)
    section_number: Mapped[str | None] = mapped_column(String(64))


class Community(ProjectScoped, Base):
    __tablename__ = "community"

    id: Mapped[int] = _pk()
    source_id: Mapped[int | None] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(512), nullable=False)
    summary: Mapped[str | None] = mapped_column(Text)
    embedding: Mapped[list[Any] | None] = _json()
    algorithm_version: Mapped[str | None] = mapped_column(String(64))


class CommunityMember(ProjectScoped, Base):
    __tablename__ = "community_member"

    id: Mapped[int] = _pk()
    community_id: Mapped[int] = mapped_column(ForeignKey("community.id", ondelete="CASCADE"), nullable=False, index=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("catalog_item.id", ondelete="CASCADE"), nullable=False, index=True)
    weight: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)


# ----------------------------------------------------------------------- configuration


class Context(ProjectScoped, Timestamped, Base):
    __tablename__ = "context"

    id: Mapped[int] = _pk()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    tags: Mapped[list[Any]] = _json(nullable=False, default=list)
    owner_user_id: Mapped[int | None] = mapped_column(Integer)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class ContextVersion(ProjectScoped, Base):
    __tablename__ = "context_version"
    __table_args__ = (UniqueConstraint("context_id", "version", name="uq_context_version_number"),)

    id: Mapped[int] = _pk()
    context_id: Mapped[int] = mapped_column(ForeignKey("context.id", ondelete="CASCADE"), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Config(ProjectScoped, Timestamped, Base):
    __tablename__ = "config"

    id: Mapped[int] = _pk()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    current_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    owner_user_id: Mapped[int | None] = mapped_column(Integer)
    is_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class ConfigVersion(ProjectScoped, Base):
    __tablename__ = "config_version"
    __table_args__ = (UniqueConstraint("config_id", "version", name="uq_config_version_number"),)

    id: Mapped[int] = _pk()
    config_id: Mapped[int] = mapped_column(ForeignKey("config.id", ondelete="CASCADE"), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    sources: Mapped[list[Any]] = _json(nullable=False, default=list)
    exclusions: Mapped[list[Any]] = _json(nullable=False, default=list)
    guidance: Mapped[str | None] = mapped_column(Text)
    # Context version ids in list order; each level of a config holds a list of contexts.
    overall_context_version_ids: Mapped[list[Any]] = _json(nullable=False, default=list)
    # [{"group": "<name>", "context_version_ids": [<id>]}]
    group_contexts: Mapped[list[Any]] = _json(nullable=False, default=list)
    answer_settings: Mapped[dict[str, Any]] = _json(nullable=False, default=dict)
    created_by: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    change_note: Mapped[str | None] = mapped_column(Text)


class Clarification(ProjectScoped, Base):
    __tablename__ = "clarification"

    id: Mapped[int] = _pk()
    config_version_id: Mapped[int] = mapped_column(
        ForeignKey("config_version.id", ondelete="CASCADE"), nullable=False, index=True
    )
    line_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    options: Mapped[list[Any]] = _json(nullable=False, default=list)
    answer: Mapped[dict[str, Any] | None] = _json()
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    asked_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    answered_by: Mapped[int | None] = mapped_column(Integer)
    answered_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class Setting(ProjectScoped, Base):
    """Admin setting override per project; defaults live in ``core/defaults``."""

    __tablename__ = "settings"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_settings_project_key"),)

    id: Mapped[int] = _pk()
    key: Mapped[str] = mapped_column(String(128), nullable=False)
    value: Mapped[Any] = _json(nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[int | None] = mapped_column(Integer)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SettingVersion(ProjectScoped, Base):
    __tablename__ = "settings_version"

    id: Mapped[int] = _pk()
    key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    value: Mapped[Any] = _json(nullable=False)
    updated_by: Mapped[int | None] = mapped_column(Integer)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


# ------------------------------------------------------------------------------- runs


class Run(ProjectScoped, Timestamped, Base):
    __tablename__ = "run"
    __table_args__ = (
        Index("ix_run_claimable", "status", "lease_until"),
        # The claim and the queue position walk the runs that wait for a worker, in claim
        # order. Finished and cancelled runs stay out of the index, so it grows with the
        # line and not with the run history. The statuses are the CLAIMABLE set.
        Index("ix_run_waiting", sa_text("coalesce(queued_at, created_at)"), "id", "lease_until",
              postgresql_where=sa_text(WAITING_INDEX_PREDICATE)),
    )

    id: Mapped[int] = _pk()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    config_id: Mapped[int | None] = mapped_column(ForeignKey("config.id", ondelete="SET NULL"), index=True)
    config_version_id: Mapped[int | None] = mapped_column(ForeignKey("config_version.id", ondelete="SET NULL"))
    parent_run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id", ondelete="SET NULL"))
    relation: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="created")
    stage: Mapped[str | None] = mapped_column(String(32))
    language: Mapped[str | None] = mapped_column(String(16))
    extra_context: Mapped[str | None] = mapped_column(Text)
    # The context texts and the limit the answering stage used. Empty until that stage starts; see core/contexts/join.py.
    context_snapshot: Mapped[dict[str, Any]] = _json(nullable=False, default=dict)
    files: Mapped[list[Any]] = _json(nullable=False, default=list)
    # Sources chosen for this run (M1: no config yet). Ordered list of source ids.
    source_ids: Mapped[list[Any]] = _json(nullable=False, default=list)
    sources_snapshot: Mapped[dict[str, Any]] = _json(nullable=False, default=dict)
    settings_snapshot: Mapped[dict[str, Any]] = _json(nullable=False, default=dict)
    stale_sources: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    progress: Mapped[dict[str, Any]] = _json(nullable=False, default=dict)
    cost: Mapped[dict[str, Any]] = _json(nullable=False, default=dict)
    started_by: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_until: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # When the run last became queued; null for rows from before the column (they use created_at).
    queued_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    pause_reason: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)
    # Session material captured at start, Fernet-encrypted (PLAN.md §9.6); deleted on terminal state.
    worker_credential: Mapped[bytes | None] = mapped_column(LargeBinary)
    # The one editor of the question review and the end of that lock. Separate from the worker lease,
    # which is read to judge whether a worker holds the run.
    review_editor_id: Mapped[int | None] = mapped_column(Integer)
    review_editor_name: Mapped[str | None] = mapped_column(String(255))
    review_lock_until: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # {question group: [context version id, ...]} chosen in the review. Assign a new dict to change it:
    # a change inside the stored one is not saved.
    review_group_contexts: Mapped[dict[str, Any]] = _json(nullable=False, default=dict)
    # Accepted changes to the questions under review. A write must name the value of its last read; the lock and
    # Confirm leave it as it is.
    review_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # The answer language that the review shows after the editor changed it. Only the label reads it: the Excel and the
    # answering keep reading `language`, so a change in review cannot reach them.
    review_language: Mapped[str | None] = mapped_column(String(16))
    # The original of a clone. No foreign key on purpose: deleting the original sets `parent_run_id` to null, and this
    # number stays so that the clone can still say it was cloned from run #<id>, now deleted.
    cloned_from_id: Mapped[int | None] = mapped_column(PkType)
    # The display name of `started_by` at the start, so the runs list needs no platform call; null when the lookup failed.
    started_by_name: Mapped[str | None] = mapped_column(String(255))
    # The input file names in lower case, one per line, for the search of the runs list (see core/runs/history.py).
    file_names: Mapped[str | None] = mapped_column(Text)

    questions: Mapped[list["RunQuestion"]] = relationship(back_populates="run", cascade="all, delete-orphan", passive_deletes=True)
    events: Mapped[list["RunEvent"]] = relationship(back_populates="run", cascade="all, delete-orphan", passive_deletes=True)


class RunQuestion(ProjectScoped, Base):
    __tablename__ = "run_question"
    __table_args__ = (UniqueConstraint("run_id", "ordinal", name="uq_run_question_ordinal"),)

    id: Mapped[int] = _pk()
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id", ondelete="CASCADE"), nullable=False, index=True)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    client_number: Mapped[str | None] = mapped_column(String(64))
    number_generated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    text_original: Mapped[str] = mapped_column(Text, nullable=False)
    text_english: Mapped[str | None] = mapped_column(Text)
    group: Mapped[str | None] = mapped_column("group_name", String(255))
    file_context: Mapped[str | None] = mapped_column(Text)
    location: Mapped[dict[str, Any]] = _json(nullable=False, default=dict)
    duplicate_of_id: Mapped[int | None] = mapped_column(ForeignKey("run_question.id", ondelete="SET NULL"))
    excluded_by_user: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    context_version_ids: Mapped[list[Any]] = _json(nullable=False, default=list)
    review_state: Mapped[str] = mapped_column(String(32), nullable=False, default="extracted")
    # A note on the question itself: it exists before any answer, so it cannot live on the answer row.
    note: Mapped[str | None] = mapped_column(Text)

    run: Mapped[Run] = relationship(back_populates="questions")


class RunAnswer(ProjectScoped, Base):
    """One attempt per question; the checkpoint unit (PLAN.md §4)."""

    __tablename__ = "run_answer"
    __table_args__ = (UniqueConstraint("run_question_id", "attempt", name="uq_run_answer_attempt"),)

    id: Mapped[int] = _pk()
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id", ondelete="CASCADE"), nullable=False, index=True)
    run_question_id: Mapped[int] = mapped_column(
        ForeignKey("run_question.id", ondelete="CASCADE"), nullable=False, index=True
    )
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    answer_en: Mapped[str | None] = mapped_column(Text)
    answer_local: Mapped[str | None] = mapped_column(Text)
    not_found_reason: Mapped[str | None] = mapped_column(Text)
    references: Mapped[list[Any]] = _json(nullable=False, default=list)
    evidence: Mapped[dict[str, Any]] = _json(nullable=False, default=dict)
    search_step: Mapped[str | None] = mapped_column(String(64))
    queries: Mapped[list[Any]] = _json(nullable=False, default=list)
    domain: Mapped[str | None] = mapped_column(String(255))
    flags: Mapped[list[Any]] = _json(nullable=False, default=list)
    model: Mapped[str | None] = mapped_column(String(128))
    prompt_version: Mapped[int | None] = mapped_column(Integer)
    tokens_in: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    is_final: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RunEvent(ProjectScoped, Base):
    __tablename__ = "run_event"

    id: Mapped[int] = _pk()
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id", ondelete="CASCADE"), nullable=False, index=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="info")
    stage: Mapped[str | None] = mapped_column(String(32))
    message: Mapped[str] = mapped_column(Text, nullable=False)
    data: Mapped[dict[str, Any]] = _json(nullable=False, default=dict)

    run: Mapped[Run] = relationship(back_populates="events")


class RunExport(ProjectScoped, Base):
    __tablename__ = "run_export"

    id: Mapped[int] = _pk()
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id", ondelete="CASCADE"), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    artifact_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class AnswerFeedback(ProjectScoped, Base):
    __tablename__ = "answer_feedback"

    id: Mapped[int] = _pk()
    run_answer_id: Mapped[int | None] = mapped_column(ForeignKey("run_answer.id", ondelete="CASCADE"), index=True)
    chat_message_id: Mapped[int | None] = mapped_column(ForeignKey("chat_message.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(32), nullable=False)
    reference_index: Mapped[int | None] = mapped_column(Integer)
    reference_label: Mapped[str | None] = mapped_column(String(16))
    comment: Mapped[str | None] = mapped_column(Text)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    ts: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ChatSession(ProjectScoped, Timestamped, Base):
    __tablename__ = "chat_session"

    id: Mapped[int] = _pk()
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    title: Mapped[str | None] = mapped_column(String(255))
    config_version_id: Mapped[int | None] = mapped_column(ForeignKey("config_version.id", ondelete="SET NULL"))
    extra_context_version_ids: Mapped[list[Any]] = _json(nullable=False, default=list)


class ChatMessage(ProjectScoped, Base):
    __tablename__ = "chat_message"

    id: Mapped[int] = _pk()
    session_id: Mapped[int] = mapped_column(ForeignKey("chat_session.id", ondelete="CASCADE"), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[dict[str, Any] | None] = _json()
    added_to_run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id", ondelete="SET NULL"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


# ------------------------------------------------------------------------- evaluation


class GoldSet(ProjectScoped, Timestamped, Base):
    __tablename__ = "gold_set"

    id: Mapped[int] = _pk()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    source_run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id", ondelete="SET NULL"))


class GoldQuestion(ProjectScoped, Base):
    __tablename__ = "gold_question"

    id: Mapped[int] = _pk()
    gold_set_id: Mapped[int] = mapped_column(ForeignKey("gold_set.id", ondelete="CASCADE"), nullable=False, index=True)
    client_number: Mapped[str | None] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(Text, nullable=False)
    approved_answer: Mapped[str | None] = mapped_column(Text)
    acceptable_references: Mapped[list[Any]] = _json(nullable=False, default=list)


class Evaluation(ProjectScoped, Timestamped, Base):
    __tablename__ = "evaluation"

    id: Mapped[int] = _pk()
    gold_set_id: Mapped[int] = mapped_column(ForeignKey("gold_set.id", ondelete="CASCADE"), nullable=False, index=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id", ondelete="CASCADE"), nullable=False, index=True)
    scores: Mapped[dict[str, Any]] = _json(nullable=False, default=dict)
    compared_to_evaluation_id: Mapped[int | None] = mapped_column(ForeignKey("evaluation.id", ondelete="SET NULL"))


ALL_MODELS = [
    Source, SourceSync, CatalogItem, CatalogRelation, Topic, TopicChunk, Community, CommunityMember,
    Context, ContextVersion, Config, ConfigVersion, Clarification, Setting, SettingVersion,
    Run, RunQuestion, RunAnswer, RunEvent, RunExport, AnswerFeedback, ChatSession, ChatMessage,
    GoldSet, GoldQuestion, Evaluation,
]
