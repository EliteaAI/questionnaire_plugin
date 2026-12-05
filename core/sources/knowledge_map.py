"""The knowledge map of a source: the topics of each item and the links between items.

A sync marks a refresh as due, and a worker claims it. The worker reads the chunks of each changed item from the
source's index. It asks a model for the topics. It rebuilds the links that start at that item.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Session

from ..answering.engine import MAX_SECTION_NUMBER_CHARS, reference_from_hit
from ..db.base import as_utc, utcnow
from ..db.models import (
    MAP_DONE,
    MAP_DUE,
    MAP_DUE_PREDICATE,
    MAP_FAILED,
    MAP_RUNNING,
    MAP_SKIPPED,
    MAP_WAITING,
    CatalogItem,
    CatalogRelation,
    Source,
    SourceSync,
    Topic,
    TopicChunk,
)
from ..db.scoped import new_scoped, scoped_get, scoped_query, scoped_select
from ..pipeline.stages import RunPaused
from ..platform.client import SearchHit
from ..platform.errors import BudgetExceeded, CredentialExpired, PlatformError
from ..runs.settings_store import effective_settings
from .map_topics import (
    ExtractedTopic,
    MapChunk,
    TopicCost,
    clean_text,
    extract_topics,
    prompt_version,
)
from .service import (
    MAX_ID,
    SIGN_IN_HINT,
    SOURCE_TYPE_CONFLUENCE,
    SOURCE_TYPE_JIRA,
    SOURCE_TYPE_SHAREPOINT,
    SOURCE_TYPE_UPLOADED_FILES,
    is_syncing,
    toolkit_config_for,
)

log = logging.getLogger(__name__)

# Longer than one model call; the refresh renews its claim after each item.
MAP_LEASE_SECONDS = 600
MAX_CHUNK_ID = 255            # fits topic_chunk.chunk_id
MAX_SECTION_PATH = 1024
MAX_TOPICS_PER_ITEM = 50      # the ceiling of the setting map.topics_per_item
MAX_CHUNKS_PER_ITEM = 200     # the ceiling of the setting map.chunks_per_item
NO_CHUNKS = "the index returned no chunk of the item"
NO_MODEL = "no model is configured for the project"
EXPIRED_SIGN_IN = "the stored sign-in expired; sync the source again"
NO_SIGN_IN = "no usable sign-in is stored for this sync; sync the source again"

CURATED, PARENT, ISSUE_LINK, PAGE_LINK, TEXT_LINK = "curated", "parent", "issue_link", "page_link", "text_link"
CONFIDENCE = {CURATED: 1.0, PARENT: 1.0, ISSUE_LINK: 0.9, PAGE_LINK: 0.8, TEXT_LINK: 0.5}

# The chunk metadata field that holds the item key, per source type.
CHUNK_KEY_FIELDS = {SOURCE_TYPE_SHAREPOINT: "Path", SOURCE_TYPE_CONFLUENCE: "id", SOURCE_TYPE_JIRA: "issue_key",
                    SOURCE_TYPE_UPLOADED_FILES: "name"}

_LIST_SEPARATOR = re.compile(r"[;\r\n]+")
_URL_IN_TEXT = re.compile(r"https?://[^\s<>\"\[\]|]+")
_URL_TAIL = ".,;:!?)'}*"


@dataclass(frozen=True)
class ChunkFacts:
    """What the map reads from the metadata of one chunk; a missing key gives an empty fact."""

    chunk_id: str | None = None
    page_number: int | None = None
    section_number: str | None = None
    section_path: str = ""
    related_docs: tuple[str, ...] = ()
    linked_from: tuple[str, ...] = ()


@dataclass
class MapClaim:
    sync_id: int
    project_id: int
    source_id: int
    claimed_at: dt.datetime
    credential: bytes | None = field(default=None, repr=False)


@dataclass
class _Tally:
    items_refreshed: int = 0
    items_failed: int = 0
    prompt_version: int | None = None
    cost: TopicCost = field(default_factory=TopicCost)


class _ClaimLost(Exception):
    """Another worker took the refresh over after this one's claim ran out."""


def _split(value: Any) -> tuple[str, ...]:
    if not isinstance(value, str):
        return ()
    return tuple(part.strip() for part in _LIST_SEPARATOR.split(value) if part.strip())


def chunk_facts(metadata: Mapping[str, Any] | None) -> ChunkFacts:
    """The one place that reads chunk metadata for the map. Page and section follow the rule of the references."""
    meta = dict(metadata or {})
    reference = reference_from_hit(SearchHit("", meta, 0.0), 0)
    page = reference.page_number
    return ChunkFacts(
        chunk_id=clean_text(reference.chunk_id, MAX_CHUNK_ID) or None,
        page_number=page if page is not None and abs(page) <= MAX_ID else None,
        section_number=clean_text(reference.section_number, MAX_SECTION_NUMBER_CHARS) or None,
        section_path=clean_text(meta.get("section_path") or meta.get("section"), MAX_SECTION_PATH),
        related_docs=_split(meta.get("related_docs")),
        linked_from=_split(meta.get("linked_from")),
    )


def item_chunks(platform, project_id: int, source: Source, item, limit: int,
                *, config: dict | None = None) -> list[SearchHit]:
    """The chunks of one item: a search of the source's index that is filtered to the item's key."""
    if config is None:
        config = toolkit_config_for(source, platform.get_toolkit(project_id, source.toolkit_id))
    # lean: search_top caps the chunks, so a long item gets topics from its first matched chunks only; upgrade: a
    # tool of the SDK that lists every chunk of an item.
    return platform.search_index(project_id, toolkit_config=config, query=item.name, index_name=source.index_name,
                                 filter={CHUNK_KEY_FIELDS[source.type]: item.item_key}, search_top=limit,
                                 cut_off=0.0)


def build_relations(item_id: int, metadata: Mapping[str, Any], chunks: Sequence[tuple[str, ChunkFacts]],
                    by_key: Mapping[str, int], by_doc_id: Mapping[str, int],
                    by_url: Mapping[str, int]) -> dict[tuple[int, str], float]:
    """The links that start at one item, as ``(target item, kind) -> confidence``; ``chunks`` holds text and facts.

    A page link is stored from the linked item to the portal page too: the neighbour query reads both directions.
    """
    found: dict[tuple[int, str], float] = {}

    def add(target: int | None, kind: str) -> None:
        if target is not None and target != item_id:
            found[(target, kind)] = CONFIDENCE[kind]

    add(by_key.get(metadata.get("parent_id") or metadata.get("parent") or ""), PARENT)
    for key in metadata.get("links") or ():
        add(by_key.get(key), ISSUE_LINK)
    for text, facts in chunks:
        for doc_id in facts.related_docs:
            add(by_doc_id.get(doc_id), CURATED)
        for url in facts.linked_from:
            add(by_url.get(url), PAGE_LINK)
        for url in _URL_IN_TEXT.findall(text or ""):
            while url and url not in by_url and url[-1] in _URL_TAIL:
                url = url[:-1]
            add(by_url.get(url), TEXT_LINK)
    return found


# ------------------------------------------------------------------- refresh


def _claimed_sync(session: Session, claim: MapClaim) -> SourceSync:
    sync = scoped_get(session, SourceSync, claim.project_id, claim.sync_id)
    if sync is None or sync.map_state != MAP_RUNNING or as_utc(sync.map_claimed_at) != claim.claimed_at:
        raise _ClaimLost()
    return sync


def _renew(session: Session, claim: MapClaim) -> dt.datetime:
    """Move the lease of the claimed row on and return the new time.

    The caller copies it to the claim only after its commit. After a rollback the claim must still match the row.
    If it does not, the refresh cannot end the row.
    """
    sync = _claimed_sync(session, claim)
    sync.map_claimed_at = renewed = utcnow()
    return renewed


def _drop_topics(session: Session, project_id: int, item_ids: Sequence[int]) -> None:
    topics = select(Topic.id).where(Topic.project_id == project_id, Topic.item_id.in_(item_ids))
    session.execute(delete(TopicChunk).where(TopicChunk.project_id == project_id, TopicChunk.topic_id.in_(topics)))
    session.execute(delete(Topic).where(Topic.project_id == project_id, Topic.item_id.in_(item_ids)))


def _forget_removed_items(session: Session, project_id: int, source_id: int) -> None:
    # Locked until the commit: the rewrite below must not replace metadata that a sync writes in the meantime.
    # A sync flush updates these rows in the order of their ids. The same lock order prevents a deadlock.
    removed = scoped_query(session, CatalogItem, project_id, CatalogItem.source_id == source_id,
                           CatalogItem.removed_at.is_not(None)).order_by(CatalogItem.id).with_for_update().all()
    ids = [item.id for item in removed]
    if not ids:
        return
    _drop_topics(session, project_id, ids)
    session.execute(delete(CatalogRelation).where(
        CatalogRelation.project_id == project_id,
        or_(CatalogRelation.from_item_id.in_(ids), CatalogRelation.to_item_id.in_(ids))))
    for item in removed:
        # An item that is listed again has no topics any more, so it must not look refreshed.
        if "map" in (item.metadata_ or {}):
            item.metadata_ = {key: value for key, value in item.metadata_.items() if key != "map"}


def _is_current(item: CatalogItem, version: int) -> bool:
    built = (item.metadata_ or {}).get("map")
    return isinstance(built, dict) and built.get("version") == item.version and built.get("prompt_version") == version


def _write_item(session: Session, claim: MapClaim, read: CatalogItem, topics: Sequence[ExtractedTopic],
                relations: Mapping[tuple[int, str], float], built: dict[str, Any]) -> bool:
    """Replace the topics and links of the item. ``False``, with nothing written, if it has another version by now."""
    project_id = claim.project_id
    # Locked until the commit: the map key is merged into the metadata, and a sync rewrites the same column.
    item = session.execute(scoped_select(CatalogItem, project_id, CatalogItem.id == read.id)
                           .with_for_update()).scalar_one_or_none()
    if item is None or item.removed_at is not None:
        return True
    if item.version != read.version:
        return False
    _drop_topics(session, project_id, [item.id])
    for found in topics:
        topic = new_scoped(Topic, project_id, item_id=item.id, label=found.label, summary=found.summary,
                           extracted_by_prompt_version=built["prompt_version"])
        session.add(topic)
        session.flush()
        session.add_all(new_scoped(TopicChunk, project_id, topic_id=topic.id, chunk_id=chunk.chunk_id,
                                   page_number=chunk.page_number, section_number=chunk.section_number)
                        for chunk in found.chunks)
    session.execute(delete(CatalogRelation).where(CatalogRelation.project_id == project_id,
                                                  CatalogRelation.from_item_id == item.id))
    session.add_all(new_scoped(CatalogRelation, project_id, from_item_id=item.id, to_item_id=target, kind=kind,
                               confidence=confidence, source_sync_id=claim.sync_id)
                    for (target, kind), confidence in relations.items())
    item.metadata_ = {**(item.metadata_ or {}), "map": built}
    return True


def _refresh(session_factory, claim: MapClaim, platform, llm, tally: _Tally) -> tuple[str, str | None]:
    project_id = claim.project_id
    with session_factory() as session:
        _claimed_sync(session, claim)
        _forget_removed_items(session, project_id, claim.source_id)
        session.commit()
    with session_factory() as session:
        source = scoped_get(session, Source, project_id, claim.source_id)
        if source is None or source.is_deleted or source.type not in CHUNK_KEY_FIELDS or not source.toolkit_id:
            return MAP_FAILED, "the source has no index to read"
        settings = {row["key"]: row["value"] for row in effective_settings(session, project_id)}
        items = scoped_query(session, CatalogItem, project_id, CatalogItem.source_id == source.id,
                             CatalogItem.removed_at.is_(None)).order_by(CatalogItem.id).all()
        # Asked after the items are read. A sync that wrote one of these versions is already visible here.
        if is_syncing(source) or scoped_query(session, SourceSync, project_id, SourceSync.source_id == source.id,
                                              SourceSync.status.in_(("running", "finalising"))).first() is not None:
            return MAP_SKIPPED, "a newer sync of the source is running"
        # A later sync that did not finish can leave new versions in the catalog. The index then holds old chunks.
        if scoped_query(session, SourceSync, project_id, SourceSync.source_id == source.id,
                        SourceSync.id > claim.sync_id, SourceSync.status != "finished").first() is not None:
            return MAP_SKIPPED, "a newer sync of the source did not finish"
        session.expunge_all()        # read once; each write loads its own rows again
    prompt = settings["prompt.topics"]
    tally.prompt_version = version = prompt_version(prompt)
    pending = [item for item in items if not _is_current(item, version)]
    if not pending:
        return MAP_DONE, None
    model = str(settings.get("model.topics") or "").strip() or platform.default_llm_model(project_id)
    if not model:
        return MAP_FAILED, NO_MODEL
    # The settings store accepts any number here. int() cuts a fraction. The floor is 1 and each cap has a ceiling.
    max_topics = max(1, min(int(settings["map.topics_per_item"]), MAX_TOPICS_PER_ITEM))
    chunk_limit = max(1, min(int(settings["map.chunks_per_item"]), MAX_CHUNKS_PER_ITEM))
    config = toolkit_config_for(source, platform.get_toolkit(project_id, source.toolkit_id))
    by_key = {item.item_key: item.id for item in items}
    by_doc_id = {str(item.metadata_["doc_id"]): item.id for item in items if (item.metadata_ or {}).get("doc_id")}
    by_url = {item.url: item.id for item in items if item.url}
    for item in pending:
        try:
            hits = item_chunks(platform, project_id, source, item, chunk_limit, config=config)
        except (CredentialExpired, BudgetExceeded):
            raise
        except PlatformError as exc:
            if exc.kind == "requires_authorization":
                raise
            log.warning("map refresh of sync %s: the chunks of item %s could not be read (%s)",
                        claim.sync_id, item.id, exc.kind)
            hits = []
        chunks = [(hit.page_content or "", chunk_facts(hit.metadata)) for hit in hits]
        usable = [MapChunk(facts.chunk_id, text, facts.page_number, facts.section_number)
                  for text, facts in chunks if facts.chunk_id]
        extraction = None
        if usable:
            try:
                extraction = extract_topics(llm, model, prompt, usable, max_topics, name=item.name)
            except BudgetExceeded:
                tally.cost.add(TopicCost(model, 1))       # the refused call is still reported
                raise
            tally.cost.add(extraction.cost)
        with session_factory() as session:
            renewed = _renew(session, claim)
            failure = None
            if extraction is None or extraction.error:
                failure = extraction.error if extraction else NO_CHUNKS
            else:
                metadata = item.metadata_ or {}
                labels = {key: metadata[key] for key in ("parent_id", "parent", "components") if metadata.get(key)}
                section = next((facts.section_path for _, facts in chunks if facts.section_path), "")
                if section:
                    labels["section_path"] = section
                relations = build_relations(item.id, metadata, chunks, by_key, by_doc_id, by_url)
                if not _write_item(session, claim, item, extraction.topics, relations,
                                   {"version": item.version, "prompt_version": version, **labels}):
                    failure = "it got another version while it was read"
            session.commit()
        claim.claimed_at = renewed
        if failure is None:
            tally.items_refreshed += 1
        else:
            tally.items_failed += 1       # left as it was, so the next refresh reads it again
            log.warning("map refresh of sync %s: item %s was not refreshed: %s", claim.sync_id, item.id, failure)
    return MAP_DONE, None


def _report(session: Session, claim: MapClaim, state: str, reason: str | None, tally: _Tally) -> dict[str, Any]:
    """The counts of the whole source as it is now, and what this refresh did."""
    project_id = claim.project_id
    live = select(CatalogItem.id).where(CatalogItem.project_id == project_id,
                                        CatalogItem.source_id == claim.source_id, CatalogItem.removed_at.is_(None))

    def total(model, column) -> int:
        return session.execute(select(func.count()).select_from(model).where(model.project_id == project_id,
                                                                            column.in_(live))).scalar_one()

    return {"state": state, **({"reason": reason} if reason else {}),
            "items": total(CatalogItem, CatalogItem.id),
            "relations": total(CatalogRelation, CatalogRelation.from_item_id),
            "topics": total(Topic, Topic.item_id),
            "items_refreshed": tally.items_refreshed, "items_failed": tally.items_failed,
            "prompt_version": tally.prompt_version, "topic_cost": asdict(tally.cost)}


def _finish(session_factory, claim: MapClaim, state: str, reason: str | None,
            tally: _Tally) -> dict[str, Any] | None:
    """End the claimed refresh: state, report on the sync and the source, no sign-in left. ``None`` if taken over."""
    with session_factory() as session:
        # A sync that finishes reads the report under the same lock. So it does not write an older one over this one.
        source = session.execute(select(Source).where(Source.project_id == claim.project_id,
                                                      Source.id == claim.source_id)
                                 .with_for_update(key_share=True)).scalar_one_or_none()
        try:
            sync = _claimed_sync(session, claim)
        except _ClaimLost:
            return None
        report = _report(session, claim, state, reason, tally)
        sync.map_state = state
        sync.map_credential = None
        sync.report = {**(sync.report or {}), "map": report}
        if source is not None:
            source.last_sync_report = {**(source.last_sync_report or {}), "map": report}
        session.commit()
        return report


def refresh_source_map(session_factory, claim: MapClaim, platform, llm) -> dict[str, Any] | None:
    """Bring the map of the claimed source up to date and write the report.

    The result is ``None`` if another worker took the claim over.

    Only changed items are read and sent to the model. An item is changed when its version or the topic prompt
    differs from what its map was built from.

    The refresh ends ``waiting`` when the sign-in ends or the source asks for its own sign-in. It also ends
    ``waiting`` when the model budget is used up.

    It ends ``skipped`` when a sync of the source is open at the item read. It also ends ``skipped`` when a sync
    newer than the claimed one did not finish.
    """
    tally = _Tally()
    try:
        state, reason = _refresh(session_factory, claim, platform, llm, tally)
    except _ClaimLost:
        return None
    except CredentialExpired:
        state, reason = MAP_WAITING, EXPIRED_SIGN_IN
    except BudgetExceeded:
        state, reason = MAP_WAITING, "the model budget is used up"
    except PlatformError as exc:
        if exc.kind == "requires_authorization":
            state, reason = MAP_WAITING, f"the source asks for its own sign-in: {SIGN_IN_HINT}"
        else:
            state, reason = MAP_FAILED, f"the platform call failed ({exc.kind})"
    except Exception as exc:  # noqa: BLE001 - a refresh must end in a state, whatever broke
        # Only the type is logged: the message of an unknown error can hold request data.
        log.error("map refresh of sync %s failed: %s", claim.sync_id, type(exc).__name__)
        state, reason = MAP_FAILED, "the refresh failed unexpectedly"
    return _finish(session_factory, claim, state, reason, tally)


def run_map_refresh(session_factory, claim: MapClaim, services) -> dict[str, Any] | None:
    """Run a claimed refresh with the sign-in stored on it; with none, or one that cannot be used, it waits."""
    if claim.credential is None:
        return _finish(session_factory, claim, MAP_WAITING, NO_SIGN_IN, _Tally())
    try:
        clients = services.clients_for(claim.credential, claim.project_id)
    except RunPaused:
        return _finish(session_factory, claim, MAP_WAITING, NO_SIGN_IN, _Tally())
    except Exception as exc:  # noqa: BLE001 - the claimed row must not stay running
        log.error("map refresh of sync %s could not start: %s", claim.sync_id, type(exc).__name__)
        return _finish(session_factory, claim, MAP_FAILED, "the refresh could not start", _Tally())
    try:
        return refresh_source_map(session_factory, claim, clients.platform, clients.llm)
    finally:
        clients.close()


# --------------------------------------------------------------------- claim


def claim_map_refresh(session: Session, *, now: dt.datetime | None = None) -> MapClaim | None:
    """Claim the newest due refresh of one source. The caller commits.

    A running refresh whose worker stopped renewing it is claimed again. The source row is locked first, so two
    workers never claim two refreshes of one source. Older due rows of the source are marked ``skipped``, because
    the newest one covers them.

    A source with an open sync is left alone, and its rows stay as they are. An open sync is a listing, or a sync
    that is not finalised. A deleted source is claimed all the same. So its refresh ends and drops the sign-in.
    """
    now = now or utcnow()
    expired = now - dt.timedelta(seconds=MAP_LEASE_SECONDS)
    claimable = or_(SourceSync.map_state == MAP_DUE,
                    and_(SourceSync.map_state == MAP_RUNNING, SourceSync.map_claimed_at < expired))
    # The predicate of the partial index is literal text. A plan made for any bound values cannot prove it from them.
    waiting = session.execute(select(SourceSync.source_id).where(sa_text(MAP_DUE_PREDICATE), claimable)
                              .group_by(SourceSync.source_id).order_by(func.min(SourceSync.id))).scalars().all()
    for source_id in waiting:
        source = session.execute(select(Source).where(Source.id == source_id)
                                 .with_for_update(skip_locked=True, key_share=True)
                                 .execution_options(populate_existing=True)).scalar_one_or_none()
        if source is None:
            continue
        # A sync writes the new versions to the catalog before the index has them. A refresh now would read the
        # old chunks. It would record them as the new versions.
        if not source.is_deleted and (is_syncing(source) or scoped_query(
                session, SourceSync, source.project_id, SourceSync.source_id == source_id,
                SourceSync.status.in_(("running", "finalising"))).first() is not None):
            continue
        # Read without a lock: a running row that its worker is renewing right now is missing from the locked rows.
        running = session.execute(select(SourceSync.id).where(
            SourceSync.source_id == source_id, SourceSync.map_state == MAP_RUNNING)).scalars().all()
        rows = session.execute(select(SourceSync)
                               .where(SourceSync.source_id == source_id,
                                      SourceSync.map_state.in_((MAP_DUE, MAP_RUNNING)))
                               .order_by(SourceSync.id).with_for_update(skip_locked=True)
                               .execution_options(populate_existing=True)).scalars().all()
        stale = [row for row in rows if row.map_state == MAP_DUE or as_utc(row.map_claimed_at) < expired]
        busy = any(row.map_state == MAP_RUNNING and row not in stale for row in rows)
        if not stale or busy or set(running) - {row.id for row in rows}:
            continue
        chosen = stale[-1]
        for older in stale[:-1]:
            older.map_state = MAP_SKIPPED
            older.map_credential = None
        chosen.map_state = MAP_RUNNING
        chosen.map_claimed_at = now
        session.flush()
        return MapClaim(chosen.id, chosen.project_id, source_id, now, chosen.map_credential)
    return None
