"""Exclusion check: each text exclusion of a config version is matched against the live catalogs of its sources.

A line is ``clear`` (one catalog row or one category names it), ``choose`` (more than one close row, or one weak
row) or ``none`` (nothing is close). A guidance line that mentions an excluded name, for the same questions, is a
conflict; a ``[Sheet: <name>]`` prefix or the ``sheet`` of a catalog pick limits an item to one sheet. The matcher is
code only (``difflib`` and ``unicodedata``), so the result is the same for the same catalog and no model call sits
inside a request. Nothing is stored: the check is computed when it is read, so a sync that changes a catalog changes
the result.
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
MAX_CONFLICTS = 200
MAX_SHEET_CHARS = 255       # the width of run_question.group_name
PARTIAL_PERCENT = 60        # the share of the letters of a name that a run of its words needs to mention it
_EPSILON = 1e-9

STOP_WORDS = frozenset({"of", "the", "and", "for", "a", "an", "to", "in"})
CATEGORY_LEAD = frozenset({"all", "every", "any", "the"})
CATEGORY_TAIL = frozenset({"documents", "document", "docs", "files", "file", "pages", "items", "category", "area"})

_CAMEL = ((re.compile(r"([a-z0-9])([A-Z])"), r"\1 \2"), (re.compile(r"([A-Z]+)([A-Z][a-z])"), r"\1 \2"))
_EXTENSION = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,4}$")
_SEPARATORS = re.compile(r"[\W_]+")
_SHEET = re.compile(r"\s*\[sheet:([^\]\r\n\x00]*)\]\s*", re.IGNORECASE)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_ISSUE_KEY = re.compile(r"[A-Za-z][A-Za-z0-9]*-[0-9]+")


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
        body = sheet_limit(text)[1]     # a sheet limit never changes the outcome of a line
        # A line loses its ending only when a live name has that extension: "ASP.NET" keeps its "NET".
        ending = _EXTENSION.search(unicodedata.normalize("NFKC", body))
        words = tokens(body, name=bool(ending) and ending.group().casefold() in index.extensions)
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


def _version_catalog(session: Session, project_id: int, version: ConfigVersion) -> tuple[list[CatalogRow], list[dict[str, Any]]]:
    """The live rows of the sources of the version, and the outcome of each of its text exclusions against them."""
    rows = live_catalog_rows(session, project_id, [int(i) for i in version.sources or []]) if version.exclusions else []
    texts = _text_lines(version.exclusions or [])
    return rows, check_lines(texts, rows) if texts else []


def _text_lines(exclusions: list[dict[str, Any]]) -> list[tuple[int, str]]:
    return [(position, entry["text"]) for position, entry in enumerate(exclusions) if entry.get("kind") == "text"]


def check_exclusions(session: Session, project_id: int, version: ConfigVersion | None,
                     sheets: list[str] | None = None) -> dict[str, Any]:
    """``{"lines": [...], "conflicts": [...], "limits": [...], "open": n}`` of a version.

    ``lines`` holds one entry per text exclusion, with its position in the stored list. With ``sheets`` (the sheet
    names of a run) ``limits`` holds each sheet limit that names none of them; without it no limit is checked.
    ``open`` counts the lines that are not clear, the conflicts and the unmatched limits. No version, or a version
    with no text line, no guidance and no sheet limit, reads no catalog row."""
    exclusions = (version.exclusions if version else None) or []
    guidance = version.guidance if version else None
    written = _written_limits(guidance, exclusions)
    if not _text_lines(exclusions) and not guidance and not written:
        return {"lines": [], "conflicts": [], "limits": [], "open": 0}
    rows, lines = _version_catalog(session, project_id, version)
    conflicts = find_conflicts(guidance, exclusions, rows, lines)
    known = None if sheets is None else {sheet_key(sheet) for sheet in sheets}
    limits = [] if known is None else [limit for limit in written if sheet_key(limit["sheet"]) not in known]
    unclear = sum(1 for line in lines if line["outcome"] != "clear")
    return {"lines": lines, "conflicts": conflicts, "limits": limits, "open": unclear + len(conflicts) + len(limits)}


# ------------------------------------------------------------------ sheet limits and guidance conflicts


def sheet_limit(text: str) -> tuple[str | None, str]:
    """``(sheet, rest)`` of a text line that starts with ``[Sheet: <name>]``, else ``(None, text)``. Only the full
    shape with a usable name counts, so a prefix that a user broke by hand stays plain text."""
    match = _SHEET.match(text)
    if match is None:
        return None, text
    name = match.group(1).strip()
    if not 0 < len(name) <= MAX_SHEET_CHARS:
        return None, text
    return name, text[match.end():]


def sheet_key(name: str) -> str:
    """The form in which two sheet names are compared."""
    return unicodedata.normalize("NFKC", name).strip().casefold()


def same_sheet(first: str, second: str) -> bool:
    return sheet_key(first) == sheet_key(second)


def entry_sheet(entry: dict[str, Any]) -> str | None:
    """The sheet an exclusion is limited to: the prefix of a text line, or the ``sheet`` field of a catalog pick."""
    return sheet_limit(entry["text"])[0] if entry.get("kind") == "text" else entry.get("sheet")


class GuidanceLine(NamedTuple):
    index: int
    start: int          # of the piece in the stored guidance
    end: int
    text: str
    sheet: str | None   # the limit of the text line that holds the piece
    line: int           # the index of that text line


def guidance_lines(guidance: str | None) -> list[GuidanceLine]:
    """The guidance cut at each new line and after each ``.``, ``!`` or ``?`` that white space follows. A sheet
    prefix of a text line is not part of a piece and covers all of them. Blank pieces are left out."""
    out: list[GuidanceLine] = []
    offset = 0
    for number, text_line in enumerate((guidance or "").split("\n")):
        sheet, rest = sheet_limit(text_line)
        base = offset + len(text_line) - len(rest)
        ends = list(_SENTENCE_END.finditer(rest))
        for start, end in zip([0, *(m.end() for m in ends)], [*(m.start() for m in ends), len(rest)]):
            piece = rest[start:end]
            text = piece.strip()
            if text:
                at = base + start + len(piece) - len(piece.lstrip())
                out.append(GuidanceLine(len(out), at, at + len(text), text, sheet, number))
        offset += len(text_line) + 1
    return out


def _written_limits(guidance: str | None, exclusions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every sheet limit as written: one per limited guidance text line (named by its first piece), then one per
    limited exclusion."""
    first: dict[int, GuidanceLine] = {}
    for piece in guidance_lines(guidance):
        if piece.sheet is not None:
            first.setdefault(piece.line, piece)
    out: list[dict[str, Any]] = [{"target": "guidance", "guidance_line": p.index, "sheet": p.sheet} for p in first.values()]
    out.extend({"target": "exclusion", "position": position, "sheet": entry_sheet(entry)}
               for position, entry in enumerate(exclusions) if entry_sheet(entry) is not None)
    return out


def _words(text: str, *, name: bool = False) -> list[str]:
    """The words of a mention match: ``tokens``, and a longer word loses a plural ``s``."""
    return [w[:-1] if len(w) > MIN_FUZZY_CHARS and w.endswith("s") else w for w in tokens(text, name=name)]


def exclusion_names(exclusions: list[dict[str, Any]], rows: list[CatalogRow],
                    lines: list[dict[str, Any]] | None = None) -> list[list[str]]:
    """The names of each exclusion, by its position. A document gives its catalog name, and its key when that is an
    issue key; a category gives its name and the names of its live rows; a text line gives its text and, when it is
    clear, the names of its options. A path or a page id is never a name."""
    if lines is None:
        lines = check_lines(_text_lines(exclusions), rows)
    clear = {line["position"]: line["options"] for line in lines if line["outcome"] == "clear"}
    members: dict[tuple[int, str], list[str]] = defaultdict(list)
    for row in rows:
        if row.category:
            members[(row.source_id, row.category)].append(row.name)

    def of_pick(pick: dict[str, Any]) -> list[str]:
        if pick["kind"] == "category":
            return [pick["category"], *members.get((pick["source_id"], pick["category"]), ())]
        key = pick.get("key") or ""
        return [pick.get("name") or "", *([key] if _ISSUE_KEY.fullmatch(key) else [])]

    out = []
    for position, entry in enumerate(exclusions):
        if entry.get("kind") == "text":
            out.append([sheet_limit(entry["text"])[1], *(n for option in clear.get(position, ()) for n in of_pick(option))])
        else:
            out.append(of_pick(entry))
    return out


class _Mentions:
    """The word runs that mention an exclusion: the whole name, or at least 2 of its neighbouring words that hold
    most of its letters. Runs are found by their first word, so a large category costs nothing for other words."""

    def __init__(self, names: list[list[str]]) -> None:
        self.runs: dict[tuple[str, ...], dict[int, tuple[str, bool]]] = {}
        self.lengths: dict[str, set[int]] = defaultdict(set)
        for position, own in enumerate(names):
            for name in own:
                self._add_name(position, name)

    def _add_name(self, position: int, name: str) -> None:
        words = _words(name, name=True)
        total = sum(len(word) for word in words)
        if total < MIN_FUZZY_CHARS or all(word in STOP_WORDS for word in words):
            return
        self._add(words, position, name, True)
        end = held = 0
        for start in range(len(words)):     # the shortest run from each start finds every longer one too
            while end < len(words) and (end - start < 2 or held * 100 < total * PARTIAL_PERCENT):
                held += len(words[end])
                end += 1
            if end - start < 2 or held * 100 < total * PARTIAL_PERCENT:
                break
            self._add(words[start:end], position, name, end - start == len(words))
            held -= len(words[start])

    def _add(self, run: list[str], position: int, name: str, full: bool) -> None:
        slot = self.runs.setdefault(tuple(run), {})
        if position not in slot or (full and not slot[position][1]):
            slot[position] = (name, full)
        self.lengths[run[0]].add(len(run))

    def find(self, text: str) -> dict[int, tuple[str, bool]]:
        """``{position: (name, full)}`` of the exclusions that the text mentions; ``full`` when it holds a whole name."""
        words = _words(text)
        found: dict[int, tuple[str, bool]] = {}
        seen: set[tuple[str, ...]] = set()
        for start, word in enumerate(words):
            for length in self.lengths.get(word, ()):
                run = tuple(words[start:start + length])
                if run in seen:
                    continue
                seen.add(run)
                for position, hit in self.runs.get(run, {}).items():
                    if position not in found or (hit[1] and not found[position][1]):
                        found[position] = hit
        return found


def _lift_mentions(exclusions: list[dict[str, Any]], lines: list[dict[str, Any]]) -> _Mentions:
    """The mention index of the names that can lift an exclusion. Only an exclusion of exactly one document has
    them: its catalog name and its issue key."""
    options = {line["position"]: line["options"] for line in lines if line["outcome"] == "clear"}
    names = []
    for position, entry in enumerate(exclusions):
        picks = options.get(position, []) if entry.get("kind") == "text" else [entry]
        one_document = len(picks) == 1 and picks[0]["kind"] == "document"
        names.append(exclusion_names(picks, [], [])[0] if one_document else [])
    return _Mentions(names)


def _same_questions(first: str | None, second: str | None) -> bool:
    """Two items are for the same questions when both have no limit or both name one sheet."""
    if first is None or second is None:
        return first is second
    return same_sheet(first, second)


def find_conflicts(guidance: str | None, exclusions: list[dict[str, Any]], rows: list[CatalogRow],
                   lines: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """The conflicts of guidance lines with the exclusions they mention; ordered by line, then position, at most
    ``MAX_CONFLICTS``. A pair conflicts when both are for the same questions. ``lifts`` says that the exclusion has no
    sheet and the line holds a full name that can lift it. A limited line also conflicts with an unlimited exclusion
    that it cannot lift. Without that, the sheet limit would have no effect and no notice. ``lines`` are the
    ``check_lines`` results when the caller has them."""
    pieces = guidance_lines(guidance)
    if not pieces or not exclusions:
        return []
    if lines is None:
        lines = check_lines(_text_lines(exclusions), rows)
    mentions = _Mentions(exclusion_names(exclusions, rows, lines))
    lifting = _lift_mentions(exclusions, lines)
    sheets = [entry_sheet(entry) for entry in exclusions]
    out: list[dict[str, Any]] = []
    for piece in pieces:
        full_names = {position for position, (_, full) in lifting.find(piece.text).items() if full}
        for position, (name, _) in sorted(mentions.find(piece.text).items()):
            lifts = sheets[position] is None and position in full_names
            lifts_nothing = piece.sheet is not None and sheets[position] is None and not lifts
            if not (lifts_nothing or _same_questions(piece.sheet, sheets[position])):
                continue
            entry = exclusions[position]
            label = entry.get("text") or entry.get("name") or entry.get("category") or entry.get("key")
            out.append({"guidance_line": piece.index, "guidance_text": piece.text, "position": position,
                        "exclusion": label, "name": name, "sheet": sheets[position], "lifts": lifts})
            if len(out) == MAX_CONFLICTS:
                return out
    return out


def exclusion_scopes(guidance: str | None, exclusions: list[dict[str, Any]], rows: list[CatalogRow],
                     lines: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Per exclusion position ``{"only": sheet or None, "except": [sheets]}``. A limited guidance line lifts an
    unlimited exclusion on its sheet. The line must hold the full name of the one document that the exclusion stands
    for. A part of a name can mean another document. A category is never lifted: its name is often a word inside
    document names. The words of a text line are no name for the same reason."""
    scopes: list[dict[str, Any]] = [{"only": entry_sheet(entry), "except": []} for entry in exclusions]
    limited = [piece for piece in guidance_lines(guidance) if piece.sheet is not None]
    if not limited or not exclusions:
        return scopes
    if lines is None:
        lines = check_lines(_text_lines(exclusions), rows)
    lifting = _lift_mentions(exclusions, lines)
    for piece in limited:
        for position, (_, full) in lifting.find(piece.text).items():
            scope = scopes[position]
            if full and scope["only"] is None and not any(same_sheet(piece.sheet, s) for s in scope["except"]):
                scope["except"].append(piece.sheet)
    return scopes


def resolve_exclusions(session: Session, project_id: int, version: ConfigVersion | None, *, picks: bool = True,
                       outcomes: tuple[str, ...] = ("clear",)) -> list[dict[str, Any]]:
    """The catalog entries that the exclusions of a version name now, each with its ``only`` and ``except`` sheets:
    the catalog picks (unless ``picks`` is false) and the options of each text line whose outcome is in ``outcomes``."""
    if version is None or not version.exclusions:
        return []
    exclusions = version.exclusions
    rows, lines = _version_catalog(session, project_id, version)
    scopes = exclusion_scopes(version.guidance, exclusions, rows, lines)
    options = {line["position"]: line["options"] for line in lines if line["outcome"] in outcomes}
    out = []
    for position, entry in enumerate(exclusions):
        chosen = options.get(position, []) if entry.get("kind") == "text" else [entry] if picks else []
        for pick in chosen:
            fields = ("category",) if pick["kind"] == "category" else ("key", "name")
            out.append({"kind": pick["kind"], "source_id": pick["source_id"], **{f: pick.get(f) for f in fields},
                        **scopes[position]})
    return out
