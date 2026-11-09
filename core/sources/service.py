"""Uploaded-files source over the platform's artifact toolkit (M1, PLAN.md §5.1 minimal).

One source = one project bucket (``questionnaire-<project_id>-src-<source_id>``) plus one
``artifact`` toolkit the app creates and owns, indexed into ``qsrc<source_id>``. Sync =
``index_data`` (async) → poll ``index_meta`` → fill ``catalog_item`` from the bucket
listing → write ``source_sync``. The platform expands the pgvector reference itself
before dispatching the task (``elitea_core/rpc/application.py`` test_toolkit_tool_sio),
so the toolkit config sent here carries only the stored settings, never a connection
string. ``check_changes`` is M2 (#7353): the decision is ``clean_reindex`` on the first
sync and ``add_only`` afterwards (the SDK skips unchanged files by ``updated_on``).
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from ..db.base import as_utc, utcnow
from ..db.models import CatalogItem, Source, SourceSync
from ..db.scoped import new_scoped, scoped_query
from ..platform.client import IndexMeta, normalize_bucket_name
from ..platform.errors import NotFound, PlatformError

SOURCE_TYPE_UPLOADED_FILES = "uploaded_files"
TOOLKIT_TYPE = "artifact"
MAX_INDEX_NAME = 32           # SDK index_params: index_name ≤ 32 characters
MAX_SOURCE_NAME = 255
MAX_FILE_NAME = 255
ALLOWED_EXTENSIONS = frozenset({".pdf", ".docx", ".txt", ".md", ".xlsx", ".csv", ".pptx", ".json"})
SYNC_STATE_IDLE, SYNC_STATE_INDEXING, SYNC_STATE_ERROR = "idle", "indexing", "error"
DECISION_CLEAN, DECISION_ADD_ONLY, DECISION_UP_TO_DATE = "clean_reindex", "add_only", "up_to_date"
_SAFE_FILE = re.compile(r"^[^/\\\x00-\x1f]{1,255}$")


class SourceError(ValueError):
    """A user-facing problem with a source (bad input, wrong state)."""


def bucket_name(project_id: int, source_id: int) -> str:
    return normalize_bucket_name(f"questionnaire-{project_id}-src-{source_id}")


def index_name(source_id: int) -> str:
    name = f"qsrc{source_id}"
    if len(name) > MAX_INDEX_NAME:
        raise SourceError("index name too long")
    return name


def validate_file_name(name: str) -> str:
    if not isinstance(name, str) or not _SAFE_FILE.match(name) or name in (".", ".."):
        raise SourceError("file name must be a plain name without path separators")
    dot = name.rfind(".")
    ext = name[dot:].lower() if dot != -1 else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise SourceError(f"file type {ext or '(none)'} is not allowed")
    return name


MAX_FILES_PER_REGISTER = 100


def validate_file_register(payload: Any) -> list[str]:
    """Body of ``POST /sources/{id}/files``: ``{"files": [{"name": str, "size"?: int}]}``."""
    if not isinstance(payload, dict) or set(payload) != {"files"} or not isinstance(payload["files"], list):
        raise SourceError('body must be {"files": [{"name": ...}]}')
    if not payload["files"] or len(payload["files"]) > MAX_FILES_PER_REGISTER:
        raise SourceError(f"register between 1 and {MAX_FILES_PER_REGISTER} files")
    names = []
    for item in payload["files"]:
        if not isinstance(item, dict) or set(item) - {"name", "size"}:
            raise SourceError("each file is {name, size?}")
        names.append(validate_file_name(item.get("name")))
    return list(dict.fromkeys(names))


def upload_target(project_id: int, source_id: int) -> dict[str, str]:
    """Where the browser uploads source files: the platform artifacts API, same origin as the UI."""
    bucket = bucket_name(project_id, source_id)
    return {"bucket": bucket, "path": f"/api/v2/artifacts/artifacts/default/{project_id}/{bucket}", "field": "file"}


def toolkit_config_for(source: Source, toolkit: dict[str, Any]) -> dict[str, Any]:
    """The ``toolkit_config`` body for ``test_toolkit_tool`` (shape the platform expects)."""
    return {
        "type": TOOLKIT_TYPE,
        "toolkit_name": toolkit.get("name") or toolkit.get("toolkit_name") or f"questionnaire-src-{source.id}",
        "toolkit_id": source.toolkit_id,
        "settings": dict(toolkit.get("settings") or {}),
    }


@dataclass
class SyncOutcome:
    sync_id: int
    status: str            # running | finished | failed | timed_out
    decision: str
    item_count: int = 0
    message: str = ""


class SourceService:
    """Pure over a session factory and a platform client; no Flask."""

    def __init__(self, platform, *, embedding_model: str | None = None) -> None:
        self.platform = platform
        self.embedding_model = embedding_model

    # ----------------------------------------------------------------- toolkit

    def _pgvector_reference(self, project_id: int) -> dict[str, Any]:
        rows = self.platform.list_configurations(project_id, type="pgvector", include_shared=True)
        own = [r for r in rows if r.get("project_id") == project_id] or rows
        if not own:
            raise SourceError("the project has no PgVector configuration; create one in Configurations first")
        row = own[0]
        return {"elitea_title": row.get("elitea_title") or row.get("label"), "private": False}

    def ensure_toolkit(self, project_id: int, source: Source) -> dict[str, Any]:
        """Reuse ``source.toolkit_id`` or create the artifact toolkit; returns the toolkit row."""
        if source.toolkit_id:
            try:
                return self.platform.get_toolkit(project_id, source.toolkit_id)
            except NotFound:
                source.toolkit_id = None   # deleted on the platform: recreate below
        bucket = bucket_name(project_id, source.id)
        self.platform.ensure_bucket(project_id, bucket)
        embedding = self.embedding_model or self.platform.default_embedding_model(project_id)
        if not embedding:
            raise SourceError("no embedding model is configured for the project")
        settings = {
            "bucket": bucket,
            "pgvector_configuration": self._pgvector_reference(project_id),
            "embedding_model": embedding,
        }
        row = self.platform.create_toolkit(
            project_id, toolkit_type=TOOLKIT_TYPE, name=f"questionnaire-src-{source.id}", settings=settings,
        )
        source.toolkit_id = int(row["id"])
        source.index_name = index_name(source.id)
        source.scope = {**(source.scope or {}), "bucket": bucket}
        return row

    # ------------------------------------------------------------------- files

    def upload_file(self, project_id: int, source: Source, name: str, data: bytes, content_type: str) -> dict[str, Any]:
        validate_file_name(name)
        bucket = bucket_name(project_id, source.id)
        self.platform.ensure_bucket(project_id, bucket)
        return self.platform.upload_artifact(project_id, bucket, name, data, content_type, overwrite=True)

    def list_files(self, project_id: int, source: Source) -> list[dict[str, Any]]:
        try:
            return self.platform.list_artifacts(project_id, bucket_name(project_id, source.id))
        except NotFound:
            return []

    # -------------------------------------------------------------------- sync

    def start_sync(self, session: Session, project_id: int, source: Source, *, trigger: str,
                   run_id: int | None = None, clean: bool | None = None) -> SyncOutcome:
        """Start ``index_data`` and record a running ``source_sync``. Caller commits.

        Refuses when a sync is already running (PLAN.md §4: one sync per source).
        """
        if source.sync_state == SYNC_STATE_INDEXING and source.sync_lock_until and as_utc(source.sync_lock_until) > utcnow():
            raise SourceError("a sync is already running for this source")
        toolkit = self.ensure_toolkit(project_id, source)
        files = self.list_files(project_id, source)
        if not files:
            raise SourceError("the source has no files to index")
        decision = DECISION_CLEAN if (clean or source.last_sync_at is None) else DECISION_ADD_ONLY
        invocation = self.platform.test_toolkit_tool(
            project_id,
            toolkit_config=toolkit_config_for(source, toolkit),
            tool_name="index_data",
            tool_params={"index_name": source.index_name or index_name(source.id),
                         "clean_index": decision == DECISION_CLEAN, "progress_step": 10},
            await_response=False,
        )
        if invocation.success is False:
            raise PlatformError(invocation.error or "index_data refused", kind="tool_failed")
        now = utcnow()
        sync = new_scoped(SourceSync, project_id, source_id=source.id, trigger=trigger, run_id=run_id,
                          decision=decision, started_at=now, status="running",
                          report={"task_id": invocation.task_id, "files": len(files)})
        session.add(sync)
        source.sync_state = SYNC_STATE_INDEXING
        source.sync_lock_owner = f"sync:{invocation.task_id}"
        source.sync_lock_until = now + dt.timedelta(hours=6)
        source.error = None
        session.flush()
        return SyncOutcome(sync_id=sync.id, status="running", decision=decision, item_count=len(files),
                           message=f"indexing {len(files)} files")

    def refresh_sync(self, session: Session, project_id: int, source: Source) -> SyncOutcome | None:
        """Poll ``index_meta`` once for the running sync; finish or fail it when terminal. Caller commits.

        Every transition out of ``running`` first claims the row with a conditional UPDATE
        (``running -> finalising``); only the process that won the claim writes the final
        state. A claim older than ``STALL_SECONDS`` (its owner died) is taken over with the
        same kind of conditional UPDATE. The in-memory row is never changed without a
        matching row update, so a losing poller cannot overwrite another one's result.
        """
        sync = scoped_query(session, SourceSync, project_id, SourceSync.source_id == source.id,
                            SourceSync.status.in_(("running", "finalising"))).order_by(SourceSync.id.desc()).first()
        if sync is None:
            return None
        waiting = SyncOutcome(sync.id, "running", sync.decision or "", 0, "being finalised by another process")
        if sync.status == "finalising":
            if not _take_over_stale_claim(session, sync):
                return waiting
            try:
                meta = self._meta_or_none(project_id, source)
            except PlatformError:
                # A transient platform error must not fail a completed index: hand the row
                # back to the normal poll (we hold the fresh claim, so no other process writes it).
                sync.status = "running"
                sync.claimed_at = None
                session.flush()
                return SyncOutcome(sync.id, "running", sync.decision or "", 0, "waiting for the index")
            if meta is not None and meta.is_terminal and meta.state not in ("failed", "cancelled"):
                return self.finish_sync(session, project_id, source, sync, meta)
            return self._fail(session, project_id, source, sync, "finalisation was interrupted; sync again")
        if not source.toolkit_id:
            return self._claim_and_fail(session, project_id, source, sync, "source has no toolkit", waiting)
        try:
            meta = self.platform.index_meta(project_id, source.toolkit_id, index_name=source.index_name)
        except PlatformError as exc:
            if exc.retryable:
                return SyncOutcome(sync.id, "running", sync.decision or "", 0, "waiting for the index")
            return self._claim_and_fail(session, project_id, source, sync, f"{exc.kind}: {exc.detail}", waiting)
        if not meta.is_terminal:
            if meta.state == "not_found" and (utcnow() - as_utc(sync.started_at)) > dt.timedelta(minutes=10):
                return self._claim_and_fail(session, project_id, source, sync,
                                            "index was never created by the platform", waiting)
            if _stalled(meta, STALL_SECONDS):
                return self._claim_and_fail(
                    session, project_id, source, sync,
                    f"index run stalled: no progress from the platform for {STALL_SECONDS // 60} minutes", waiting)
            return SyncOutcome(sync.id, "running", sync.decision or "", meta.indexed or 0,
                               f"{meta.indexed or 0} of {meta.total or '?'} files indexed")
        if not _claim_running(session, sync):
            return waiting
        if meta.state in ("failed", "cancelled"):
            return self._fail(session, project_id, source, sync, f"index {meta.state}: {_report_text(meta)}")
        return self.finish_sync(session, project_id, source, sync, meta)

    def _meta_or_none(self, project_id: int, source: Source) -> IndexMeta | None:
        if not source.toolkit_id:
            return None
        try:
            return self.platform.index_meta(project_id, source.toolkit_id, index_name=source.index_name)
        except PlatformError as exc:
            if exc.retryable:
                raise
            return None

    def _claim_and_fail(self, session: Session, project_id: int, source: Source, sync: SourceSync, message: str,
                        waiting: SyncOutcome) -> SyncOutcome:
        if not _claim_running(session, sync):
            return waiting
        return self._fail(session, project_id, source, sync, message)

    def finish_sync(self, session: Session, project_id: int, source: Source, sync: SourceSync, meta: IndexMeta) -> SyncOutcome:
        files = self.list_files(project_id, source)
        now = utcnow()
        existing = {row.item_key: row for row in scoped_query(session, CatalogItem, project_id,
                                                              CatalogItem.source_id == source.id).all()}
        seen: set[str] = set()
        added = changed = 0
        for file in files:
            key = str(file.get("name") or file.get("key") or "")
            if not key:
                continue
            seen.add(key)
            version = str(file.get("modified") or file.get("updated_on") or file.get("size") or "")
            row = existing.get(key)
            if row is None:
                session.add(new_scoped(CatalogItem, project_id, source_id=source.id, item_key=key, kind="file",
                                       name=key, version=version, metadata_={"size": file.get("size")},
                                       first_seen_sync_id=sync.id, last_seen_sync_id=sync.id))
                added += 1
            else:
                if row.version != version:
                    changed += 1
                row.version = version
                row.last_seen_sync_id = sync.id
                row.removed_at = None
        removed = 0
        for key, row in existing.items():
            if key not in seen and row.removed_at is None:
                row.removed_at = now
                removed += 1
        sync.status = "finished"
        sync.finished_at = now
        sync.added, sync.changed, sync.removed = added, changed, removed
        sync.unchanged = max(0, len(seen) - added - changed)
        sync.report = {**(sync.report or {}), "state": meta.state, "indexed": meta.indexed, "total": meta.total,
                       "indexed_chunks": meta.indexed_chunks}
        source.sync_state = SYNC_STATE_IDLE
        source.sync_lock_owner = None
        source.sync_lock_until = None
        source.last_sync_at = now
        source.last_sync_report = {"sync_id": sync.id, "state": meta.state, "added": added, "changed": changed,
                                   "removed": removed, "indexed_chunks": meta.indexed_chunks}
        source.item_count = len(seen)
        source.status = "ok" if meta.state == "completed" else "partial"
        session.flush()
        return SyncOutcome(sync.id, "finished", sync.decision or "", len(seen),
                           f"{len(seen)} files, {meta.indexed_chunks or 0} chunks ({meta.state})")

    def _fail(self, session: Session, project_id: int, source: Source, sync: SourceSync, message: str) -> SyncOutcome:
        sync.status = "failed"
        sync.finished_at = utcnow()
        sync.report = {**(sync.report or {}), "error": message[:500]}
        source.sync_state = SYNC_STATE_ERROR
        source.sync_lock_owner = None
        source.sync_lock_until = None
        source.status = "error"
        source.error = message[:500]
        session.flush()
        return SyncOutcome(sync.id, "failed", sync.decision or "", 0, message)

    def wait_for_sync(self, session_factory, project_id: int, source_id: int, *, poll_seconds: float = 5.0,
                      timeout_seconds: float = 3600.0, sleep=None, check=None) -> SyncOutcome:
        """Worker helper: poll until the running sync ends; ``check`` is called each tick (cancellation)."""
        import time
        sleep = sleep or time.sleep
        deadline = time.monotonic() + timeout_seconds
        while True:
            if check:
                check()
            with session_factory() as session:
                source = scoped_query(session, Source, project_id, Source.id == source_id).one()
                outcome = self.refresh_sync(session, project_id, source)
                session.commit()
            if outcome is None:
                return SyncOutcome(0, "finished", DECISION_UP_TO_DATE, source.item_count, "already synced")
            if outcome.status != "running":
                return outcome
            if time.monotonic() > deadline:
                with session_factory() as session:
                    source = scoped_query(session, Source, project_id, Source.id == source_id).one()
                    sync = session.get(SourceSync, outcome.sync_id)
                    message = f"sync timed out after {int(timeout_seconds // 60)} minutes"
                    result = self._claim_and_fail(session, project_id, source, sync, message, outcome)
                    session.commit()
                if result.status == "running":
                    # Another process holds the finalising claim; this waiter still gives up.
                    return SyncOutcome(result.sync_id, "timed_out", result.decision, 0,
                                       f"{message}; another process is finalising it")
                return result
            sleep(poll_seconds)


STALL_SECONDS = 15 * 60


def _claim_running(session: Session, sync: SourceSync) -> bool:
    """Atomically move the sync from ``running`` to ``finalising``: the API's list refresh
    and the worker's poll may both see the terminal index state, only one may write."""
    from sqlalchemy import update
    now = utcnow()
    result = session.execute(
        update(SourceSync).where(SourceSync.id == sync.id, SourceSync.status == "running")
        .values(status="finalising", claimed_at=now).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        session.expire(sync)
        return False
    session.flush()
    session.refresh(sync)
    return True


def _take_over_stale_claim(session: Session, sync: SourceSync) -> bool:
    """Re-claim a ``finalising`` sync whose claimer stopped before finishing: only when the
    claim is older than ``STALL_SECONDS``, and only for one process (conditional UPDATE)."""
    from sqlalchemy import update
    now = utcnow()
    cutoff = now - dt.timedelta(seconds=STALL_SECONDS)
    result = session.execute(
        update(SourceSync).where(SourceSync.id == sync.id, SourceSync.status == "finalising",
                                 (SourceSync.claimed_at.is_(None)) | (SourceSync.claimed_at < cutoff))
        .values(claimed_at=now).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        session.expire(sync)
        return False
    session.flush()
    session.refresh(sync)
    return True


def _stalled(meta: IndexMeta, seconds: int) -> bool:
    """True when the platform's meta row stopped being updated (the indexer task died
    without reaching a terminal state); ``updated_on`` is an epoch written by the indexer."""
    import time
    raw = (meta.raw or {}).get("metadata") if isinstance(meta.raw, dict) else None
    updated = raw.get("updated_on") if isinstance(raw, dict) else None
    try:
        return updated is not None and (time.time() - float(updated)) > seconds
    except (TypeError, ValueError):
        return False


def _report_text(meta: IndexMeta) -> str:
    report = meta.report
    if isinstance(report, dict):
        return str(report.get("error") or report.get("message") or report)[:300]
    return str(report or "")[:300]


def source_to_dict(source: Source) -> dict[str, Any]:
    return {
        "id": source.id, "type": source.type, "name": source.name, "role": source.role, "enabled": source.enabled,
        "toolkit_id": source.toolkit_id, "index_name": source.index_name, "sync_state": source.sync_state,
        "status": source.status, "error": source.error, "item_count": source.item_count,
        "last_sync_at": source.last_sync_at.isoformat() if source.last_sync_at else None,
        "last_sync_report": source.last_sync_report, "bucket": (source.scope or {}).get("bucket"),
        "created_at": source.created_at.isoformat() if source.created_at else None,
    }


def validate_new_source(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise SourceError("body must be a JSON object")
    unknown = set(payload) - {"name", "type", "role"}
    if unknown:
        raise SourceError(f"unknown fields: {sorted(unknown)}")
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > MAX_SOURCE_NAME:
        raise SourceError("name is required (at most 255 characters)")
    source_type = payload.get("type", SOURCE_TYPE_UPLOADED_FILES)
    if source_type != SOURCE_TYPE_UPLOADED_FILES:
        raise SourceError("only uploaded_files sources are available in this milestone")
    role = payload.get("role", "primary")
    if role not in ("primary", "additional"):
        raise SourceError("role must be primary or additional")
    return {"name": name.strip(), "type": source_type, "role": role}
