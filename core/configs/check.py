"""Exclusion check: each text exclusion of a config version is matched against the live catalogs of its sources.

A line is ``clear`` (one catalog row or one category names it), ``choose`` (more than one close row, or one weak
row) or ``none`` (nothing is close). The matcher is code only (``difflib`` and ``unicodedata``), so the result is the
same for the same catalog and no model call sits inside a request. Nothing is stored: the check is computed when it
is read, so a sync that changes a catalog changes the result.
"""

from __future__ import annotations

import heapq
import re
import unicodedata
from bisect import bisect_right
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from typing import Any, NamedTuple

from sqlalchemy.orm import Session

from ..db.models import CatalogItem, ConfigVersion, Source
from ..db.scoped import scoped_select

HIGH_SCORE = 0.9            # a row at or above it is a clear match
NEAR_SCORE = 0.5            # a row below it is no match; between near and high it is a weak one
TOKEN_RATIO = 0.8           # a word with a typo counts its difflib ratio from here
CATEGORY_RATIO = 0.9
MIN_FUZZY_CHARS = 4         # a shorter line, word or key matches an equal one only
MAX_OPTIONS = 10
# lean: only the first 24 distinct words of a line, by position, take the fuzzy path; the rest match an equal word only.
# Upgrade to a ranking by word length or rarity when a long line with late typos is a real case.
MAX_FUZZY_WORDS = 24
_EPSILON = 1e-9

STOP_WORDS = frozenset({"of", "the", "and", "for", "a", "an", "to", "in"})
CATEGORY_LEAD = frozenset({"all", "every", "any", "the"})
CATEGORY_TAIL = frozenset({"documents", "document", "docs", "files", "file", "pages", "items", "category", "area"})

_CAMEL = ((re.compile(r"([a-z0-9])([A-Z])"), r"\1 \2"), (re.compile(r"([A-Z]+)([A-Z][a-z])"), r"\1 \2"))
_EXTENSION = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,4}$")
_SEPARATORS = re.compile(r"[\W_]+")


class CatalogRow(NamedTuple):
    source_id: int
    key: str
    name: str
    category: str | None


def tokens(text: str, *, name: bool = False) -> list[str]:
    """Words of a line or a catalog name: NFKC, camel case split, case folded, stop words dropped.
    With ``name`` the text loses a short file extension (a catalog name, or a line that ends in the extension of a
    live catalog name).
    A text of stop words only keeps them, so it still has words to match."""
    text = unicodedata.normalize("NFKC", text)
    if name:
        text = _EXTENSION.sub("", text)
    for pattern, replacement in _CAMEL:
        text = pattern.sub(replacement, text)
    words = _SEPARATORS.sub(" ", text).casefold().split()
    return [w for w in words if w not in STOP_WORDS] or words


def _category_key(words: list[str]) -> str:
    """The compact form of a category name or a category line, with no plural ``s``."""
    compact = "".join(words)
    return compact[:-1] if len(compact) > MIN_FUZZY_CHARS and compact.endswith("s") else compact


def _line_category_key(words: list[str]) -> str:
    """A category line without its leading ``all`` and its trailing ``documents``; empty when nothing is left."""
    start, end = 0, len(words)
    while start < end and words[start] in CATEGORY_LEAD:
        start += 1
    while end > start and words[end - 1] in CATEGORY_TAIL:
        end -= 1
    return _category_key(words[start:end])


class _Index:
    """The rows of one check: the words of every name, a posting list per word and one text for substring search."""

    def __init__(self, rows: list[CatalogRow]) -> None:
        self.rows = rows
        self.postings: dict[str, list[int]] = defaultdict(list)
        self.by_compact: dict[str, list[int]] = defaultdict(list)
        compacts: list[str] = []
        self.starts: list[int] = []
        self.extensions: set[str] = set()       # the short extensions of the names, as ``tokens`` strips them
        offset = 0
        for index, row in enumerate(rows):
            extension = _EXTENSION.search(unicodedata.normalize("NFKC", row.name))
            if extension:
                self.extensions.add(extension.group().casefold())
            words = tokens(row.name, name=True)
            compact = "".join(words)
            compacts.append(compact)
            self.starts.append(offset)
            offset += len(compact) + 1
            self.by_compact[compact].append(index)
            for word in set(words):
                self.postings[word].append(index)
        self.haystack = "\n".join(compacts)      # a compact form holds no newline, so a hit never spans two rows
        self._buckets: dict[tuple[str, int], list[str]] | None = None
        self._matches: dict[str, list[tuple[str, float]]] = {}

    def containing(self, needle: str) -> list[int]:
        """Indexes of the rows whose compact name holds ``needle``."""
        found: list[int] = []
        position = self.haystack.find(needle)
        while position != -1:
            index = bisect_right(self.starts, position) - 1
            found.append(index)
            if index + 1 >= len(self.starts):
                break
            position = self.haystack.find(needle, self.starts[index + 1])
        return found

    def _fuzzy_buckets(self) -> dict[tuple[str, int], list[str]]:
        if self._buckets is None:
            self._buckets = defaultdict(list)
            for word in self.postings:
                if _can_be_fuzzy(word):
                    self._buckets[(word[0], len(word))].append(word)
        return self._buckets

    def word_matches(self, word: str, fuzzy: bool = True) -> list[tuple[str, float]]:
        """The words of the names that ``word`` names, with their score: an equal word 1, a close one its ratio.
        Only a word of the same first letter and a length within 2 is compared, which keeps a large catalog fast.
        With ``fuzzy`` false only an equal word counts, and the answer is not cached."""
        if not fuzzy:
            return [(word, 1.0)] if word in self.postings else []
        if word in self._matches:
            return self._matches[word]
        found = [(word, 1.0)] if word in self.postings else []
        if _can_be_fuzzy(word):
            matcher = SequenceMatcher(None)
            matcher.set_seq2(word)
            buckets = self._fuzzy_buckets()
            for length in range(len(word) - 2, len(word) + 3):
                for candidate in buckets.get((word[0], length), ()):
                    if candidate == word:
                        continue
                    matcher.set_seq1(candidate)
                    if (matcher.real_quick_ratio() >= TOKEN_RATIO and matcher.quick_ratio() >= TOKEN_RATIO
                            and matcher.ratio() >= TOKEN_RATIO):
                        found.append((candidate, matcher.ratio()))
        self._matches[word] = found
        return found

    def scores(self, words: list[str]) -> dict[int, float]:
        """Score of each row that has a chance: 1 when the compact line is part of the compact name, else the
        share of the distinct line words found in the name words (a repeated word counts once). A line with no
        letter or digit matches nothing. Only the first ``MAX_FUZZY_WORDS`` distinct words of the line may match a
        close word; the others need an equal word."""
        compact = "".join(words)
        if not compact:
            return {}
        if len(compact) < MIN_FUZZY_CHARS:
            return {index: 1.0 for index in self.by_compact.get(compact, ())}
        scores = {index: 1.0 for index in self.containing(compact)}
        total: dict[int, float] = defaultdict(float)
        distinct = list(dict.fromkeys(words))
        fuzzy_words = set(distinct[:MAX_FUZZY_WORDS])
        for word in distinct:
            best: dict[int, float] = {}
            for match, ratio in self.word_matches(word, word in fuzzy_words):
                for index in self.postings[match]:
                    if ratio > best.get(index, 0.0):
                        best[index] = ratio
            for index, ratio in best.items():
                total[index] += ratio
        for index, share in total.items():
            scores[index] = max(scores.get(index, 0.0), share / len(distinct))
        return scores


def _can_be_fuzzy(word: str) -> bool:
    """A number or a very short word matches an equal one only: two years or two codes are close and still different."""
    return len(word) >= MIN_FUZZY_CHARS and not any(ch.isdigit() for ch in word)


def _category_groups(rows: list[CatalogRow]) -> dict[str, list[tuple[int, str, int]]]:
    """``{category key: [(source id, category, live document count)]}``; the key has no case, separators or plural."""
    counts = Counter((row.source_id, row.category) for row in rows if row.category)
    groups: dict[str, list[tuple[int, str, int]]] = defaultdict(list)
    for (source_id, category), count in sorted(counts.items()):
        groups[_category_key(tokens(category))].append((source_id, category, count))
    return groups


def _category_picks(key: str, groups: dict[str, list[tuple[int, str, int]]]) -> list[tuple[str, list[tuple[int, str, int]]]]:
    """The category groups that the line key names: the groups of the best ratio, at or above ``CATEGORY_RATIO``."""
    if not key:
        return []
    ratios: list[tuple[float, str]] = []
    for name in groups:
        if name == key:
            ratios.append((1.0, name))
        elif len(key) >= MIN_FUZZY_CHARS and len(name) >= MIN_FUZZY_CHARS:
            matcher = SequenceMatcher(None, name, key)
            if matcher.real_quick_ratio() >= CATEGORY_RATIO and matcher.ratio() >= CATEGORY_RATIO:
                ratios.append((matcher.ratio(), name))
    if not ratios:
        return []
    best = max(ratio for ratio, _ in ratios)
    return [(name, groups[name]) for ratio, name in ratios if ratio >= best - _EPSILON]


def _line(position: int, text: str, outcome: str, options: list[dict[str, Any]]) -> dict[str, Any]:
    return {"position": position, "text": text, "outcome": outcome, "options": options}


def _document_option(row: CatalogRow, score: float) -> dict[str, Any]:
    return {"kind": "document", "source_id": row.source_id, "key": row.key, "name": row.name, "score": round(score, 3)}


def check_lines(lines: list[tuple[int, str]], rows: list[CatalogRow]) -> list[dict[str, Any]]:
    """The outcome of each ``(position, text)`` line against the live catalog ``rows``, in the order of ``lines``.

    A category match wins over document matches and is clear, with a pick per source and its document count.
    Lines with equal words share one ranking inside a call; the call keeps only the best ``MAX_OPTIONS`` matches and
    the match count of each distinct word list, never the full ranking.
    """
    index = _Index(rows)
    groups = _category_groups(rows)
    out = []
    ranked: dict[tuple[str, ...], tuple[list[tuple[float, CatalogRow]], int]] = {}
    for position, text in lines:
        # A line loses its ending only when a live name has that extension: "ASP.NET" keeps its "NET".
        ending = _EXTENSION.search(unicodedata.normalize("NFKC", text))
        words = tokens(text, name=bool(ending) and ending.group().casefold() in index.extensions)
        picks = _category_picks(_line_category_key(words), groups)
        if picks:
            options = [{"kind": "category", "source_id": source_id, "category": category, "count": count}
                       for _, members in picks for source_id, category, count in members]
            out.append(_line(position, text, "clear" if len(picks) == 1 else "choose", options[:MAX_OPTIONS]))
            continue
        key = tuple(words)
        if key not in ranked:       # an equal word list is ranked once per call
            matches = [(score, rows[i]) for i, score in index.scores(words).items() if score >= NEAR_SCORE - _EPSILON]
            best = heapq.nsmallest(MAX_OPTIONS, matches,
                                   key=lambda pair: (-pair[0], pair[1].name.casefold(), pair[1].source_id, pair[1].key))
            ranked[key] = (best, len(matches))
        scored, total = ranked[key]
        options = [_document_option(row, score) for score, row in scored]
        if not total:
            out.append(_line(position, text, "none", []))
        elif total == 1 and scored[0][0] >= HIGH_SCORE - _EPSILON:
            out.append(_line(position, text, "clear", options))
        else:
            out.append(_line(position, text, "choose", options))
    return out


def live_catalog_rows(session: Session, project_id: int, source_ids: list[int]) -> list[CatalogRow]:
    """Live rows (``removed_at`` empty) of the live sources (``is_deleted`` false) among ``source_ids``, in one query."""
    if not source_ids:
        return []
    category_of = CatalogItem.metadata_["category"].as_string()
    query = (scoped_select(CatalogItem, project_id, CatalogItem.source_id.in_(set(source_ids)), CatalogItem.removed_at.is_(None),
                           Source.is_deleted.is_(False))
             .join(Source, (Source.id == CatalogItem.source_id) & (Source.project_id == CatalogItem.project_id))
             .with_only_columns(CatalogItem.source_id, CatalogItem.item_key, CatalogItem.name, category_of))
    return [CatalogRow(*row) for row in session.execute(query)]


def check_exclusions(session: Session, project_id: int, version: ConfigVersion | None) -> dict[str, Any]:
    """``{"lines": [...], "open": n}``: one entry per text exclusion of the version, with its position in the stored
    list. ``open`` counts the lines that are not clear. No version, or a version with no text line, reads no catalog row."""
    exclusions = (version.exclusions if version else None) or []
    lines = [(position, entry["text"]) for position, entry in enumerate(exclusions) if entry.get("kind") == "text"]
    if not lines:
        return {"lines": [], "open": 0}
    result = check_lines(lines, live_catalog_rows(session, project_id, [int(i) for i in version.sources or []]))
    return {"lines": result, "open": sum(1 for line in result if line["outcome"] != "clear")}
