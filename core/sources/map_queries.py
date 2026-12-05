"""What the answering engine asks the knowledge map: items for a question's topic, and the neighbours of an item.

Read only. Every query is limited to one project and to items that are still live.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import or_
from sqlalchemy.orm import Session

from ..db.models import CatalogItem, CatalogRelation, Topic, TopicChunk
from ..db.scoped import scoped_query

MAX_TOPIC_MATCHES = 50
MAX_NEIGHBOURS = 100
MAX_HOPS = 2
_WORD = re.compile(r"\w+")


@dataclass(frozen=True)
class ChunkRef:
    chunk_id: str
    page_number: int | None
    section_number: str | None


@dataclass(frozen=True)
class TopicMatch:
    label: str
    summary: str
    score: float                  # the share of the question's words that the label and summary hold
    item_id: int
    source_id: int
    item_key: str
    name: str
    url: str | None
    chunks: tuple[ChunkRef, ...]


@dataclass(frozen=True)
class Neighbour:
    item_id: int
    source_id: int
    item_key: str
    name: str
    url: str | None
    kind: str                     # the kind of the strongest link that reaches the item
    confidence: float
    hops: int


def _words(text: str) -> set[str]:
    return set(_WORD.findall(text.casefold()))


def _clamp(value: int, most: int) -> int:
    return max(1, min(value, most))


def topic_matches(session: Session, project_id: int, source_ids: Sequence[int], question: str,
                  limit: int = 10) -> list[TopicMatch]:
    """Topics of the sources that share words with the question, the best first, with their item and chunks."""
    asked = _words(question)
    if not asked or not source_ids:
        return []
    # lean: every topic of the sources is scored here, word by word; upgrade: a database text search or topic
    # embeddings, when a project's sources hold so many topics that one question takes noticeable time.
    rows = (scoped_query(session, Topic, project_id)
            .join(CatalogItem, CatalogItem.id == Topic.item_id)
            .filter(CatalogItem.project_id == project_id, CatalogItem.source_id.in_(source_ids),
                    CatalogItem.removed_at.is_(None))
            .add_entity(CatalogItem).order_by(Topic.id).all())
    scored = []
    for topic, item in rows:
        found = asked & _words(f"{topic.label} {topic.summary or ''}")
        if found:
            scored.append((len(found) / len(asked), topic, item))
    scored.sort(key=lambda entry: -entry[0])      # stable: equal scores stay in the order the topics were made
    best = scored[:_clamp(limit, MAX_TOPIC_MATCHES)]
    chunks: dict[int, list[ChunkRef]] = {topic.id: [] for _, topic, _ in best}
    for link in scoped_query(session, TopicChunk, project_id,
                             TopicChunk.topic_id.in_(list(chunks))).order_by(TopicChunk.id).all():
        chunks[link.topic_id].append(ChunkRef(link.chunk_id, link.page_number, link.section_number))
    return [TopicMatch(topic.label, topic.summary or "", score, item.id, item.source_id, item.item_key, item.name,
                       item.url, tuple(chunks[topic.id])) for score, topic, item in best]


def neighbours(session: Session, project_id: int, item_id: int, hops: int = 1, limit: int = 20) -> list[Neighbour]:
    """Items linked to ``item_id`` in either direction, up to two hops away: nearest first, then strongest.

    Each item comes once, at its smallest hop count, with the highest confidence of the links that reach it there.
    """
    live = CatalogItem.removed_at.is_(None)
    if scoped_query(session, CatalogItem, project_id, CatalogItem.id == item_id, live).one_or_none() is None:
        return []
    seen, frontier = {item_id}, {item_id}
    found: list[Neighbour] = []
    for hop in range(1, _clamp(hops, MAX_HOPS) + 1):
        links: dict[int, tuple[float, str]] = {}
        for row in scoped_query(session, CatalogRelation, project_id,
                                or_(CatalogRelation.from_item_id.in_(frontier),
                                    CatalogRelation.to_item_id.in_(frontier))).order_by(CatalogRelation.id).all():
            for near, far in ((row.from_item_id, row.to_item_id), (row.to_item_id, row.from_item_id)):
                confidence = row.confidence or 0.0
                if near in frontier and far not in seen and (far not in links or confidence > links[far][0]):
                    links[far] = (confidence, row.kind)
        items = scoped_query(session, CatalogItem, project_id, CatalogItem.id.in_(list(links)), live).all()
        reached = [Neighbour(item.id, item.source_id, item.item_key, item.name, item.url, links[item.id][1],
                             links[item.id][0], hop) for item in items]
        found += sorted(reached, key=lambda entry: (-entry.confidence, entry.item_id))
        frontier = {item.id for item in items}
        seen |= frontier
        if not frontier or len(found) >= MAX_NEIGHBOURS:
            break
    return found[:_clamp(limit, MAX_NEIGHBOURS)]
