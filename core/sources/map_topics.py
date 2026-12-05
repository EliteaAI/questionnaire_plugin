"""Topics of one document, read from its chunks with one model call.

The caller gives the chunks of the item; this module builds the request, checks the answer and counts the cost.
It reads and writes no database row.
"""

from __future__ import annotations

import zlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ..platform.errors import BudgetExceeded, CredentialExpired, PlatformError

MAX_TOPIC_LABEL = 512         # the width of topic.label
MAX_TOPIC_SUMMARY = 2000
MAX_ANSWER_TOKENS = 4000
NO_USABLE_TOPIC = "the model answer holds no usable topic"


@dataclass(frozen=True)
class MapChunk:
    """One chunk of an item, as the index returns it."""

    chunk_id: str
    text: str
    page_number: int | None = None
    section_number: str | None = None


@dataclass(frozen=True)
class ExtractedTopic:
    label: str
    summary: str
    chunks: tuple[MapChunk, ...]


@dataclass
class TopicCost:
    """What the topic calls used. It is reported, never a limit."""

    model: str | None = None
    model_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0

    def add(self, other: TopicCost) -> None:
        self.model = other.model or self.model
        self.model_calls += other.model_calls
        self.tokens_in += other.tokens_in
        self.tokens_out += other.tokens_out


@dataclass
class TopicExtraction:
    topics: list[ExtractedTopic] = field(default_factory=list)
    cost: TopicCost = field(default_factory=TopicCost)
    error: str | None = None      # set when the item must stay unrefreshed; it never holds text of the platform


def prompt_version(text: str) -> int:
    """A number that changes with the prompt text, small enough for a signed 32-bit column."""
    return zlib.crc32(text.encode("utf-8", "surrogatepass")) & 0x7FFFFFFF


def clean_text(value: Any, limit: int) -> str:
    """Model or platform text as the database can store it: no NUL byte, no lone surrogate, cut to ``limit``."""
    if not isinstance(value, str):
        return ""
    return value.replace("\x00", "").encode("utf-8", "ignore").decode("utf-8").strip()[:limit].strip()


def _chunk_label(number: int, chunk: MapChunk) -> str:
    place = [f"page {chunk.page_number}" if chunk.page_number is not None else "",
             f"section {chunk.section_number}" if chunk.section_number else ""]
    return f"[{number}] {', '.join(part for part in place if part)}".rstrip()


def _messages(prompt: str, name: str, chunks: Sequence[MapChunk], max_topics: int) -> list[dict[str, str]]:
    body = "\n\n".join(f"{_chunk_label(number, chunk)}\n{chunk.text}" for number, chunk in enumerate(chunks, 1))
    return [{"role": "system", "content": prompt},
            {"role": "user", "content": f"Document: {name}\nReturn at most {max_topics} topics.\n\n{body}"}]


def _read_topics(answer: Any, chunks: Sequence[MapChunk], max_topics: int) -> list[ExtractedTopic]:
    rows = answer.get("topics") if isinstance(answer, dict) else answer
    topics: list[ExtractedTopic] = []
    for row in rows if isinstance(rows, list) else []:
        if len(topics) >= max_topics:
            break
        if not isinstance(row, dict):
            continue
        label = clean_text(row.get("label"), MAX_TOPIC_LABEL)
        numbers = row.get("chunks")
        if not label or not isinstance(numbers, list):
            continue
        # A bool is an int to Python, but no chunk number.
        linked = tuple(chunks[number - 1] for number in dict.fromkeys(
            n for n in numbers if type(n) is int) if 1 <= number <= len(chunks))
        if linked:
            topics.append(ExtractedTopic(label, clean_text(row.get("summary"), MAX_TOPIC_SUMMARY), linked))
    return topics


def extract_topics(llm, model: str, prompt: str, chunks: Sequence[MapChunk], max_topics: int,
                   *, name: str = "") -> TopicExtraction:
    """One ``complete_json`` call over the chunks of one item.

    A topic that names no chunk of this item is dropped. A model error, or an answer with no usable topic, comes
    back as ``error`` so that one bad item does not stop the others. An expired credential and a used-up budget
    are raised: no later call can succeed after either.
    """
    try:
        answer, result = llm.complete_json(_messages(prompt, name, chunks, max_topics), model=model,
                                           max_tokens=MAX_ANSWER_TOKENS)
    except (CredentialExpired, BudgetExceeded):
        raise
    except PlatformError as exc:
        # The failed call has no token counts to add.
        return TopicExtraction(cost=TopicCost(model, 1), error=f"the model call failed ({exc.kind})")
    cost = TopicCost(result.model or model, 1, result.tokens_in or 0, result.tokens_out or 0)
    topics = _read_topics(answer, chunks, max_topics)
    return TopicExtraction(topics, cost, None if topics else NO_USABLE_TOPIC)
