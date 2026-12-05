"""R0 answering over one batch of questions (PLAN.md §5.5, §6.3 "R0 baseline").

Pure over an LLM client, a search callable and settings, so the fake platform tests the
whole loop. Per batch (2–3 questions of one group):

1. understand: one model call → 1–3 queries per question in the source language;
2. search: dense ``search_index`` top-k per query over every source of the run, hits
   deduplicated by (file, page, chunk); ``cut_off`` and ``search_top`` from settings;
3. answer: one model call over the evidence → per question ``answered`` /
   ``suggested`` / ``not_found`` with a reason, references by evidence index (never by
   memory); the code rebuilds each reference from the chunk's metadata;
4. on "no evidence" for a question, rephrase the queries and retry up to N times.

Transport errors (non-JSON bodies, 5xx) are retried with backoff by the caller; a
``CredentialExpired`` or ``BudgetExceeded`` propagates so the stage pauses the run.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..export.xlsx import safe_link
from ..platform.client import SearchHit
from ..platform.llm import LlmJsonError, LlmResult

STATUS_ANSWERED, STATUS_SUGGESTED, STATUS_NOT_FOUND, STATUS_ERROR = "answered", "suggested", "not_found", "error"
CONTEXT_ONLY_FLAG = "context_only"
CONTEXT_ONLY_REASON = "supported by context, not by a source document"
MAX_QUOTE_CHARS = 300
MAX_SECTION_NUMBER_CHARS = 64     # fits the section_number column
MAX_SECTION_TITLE_CHARS = 200
MAX_URL_CHARS = 2048
MAX_DOCUMENT_FIELD_CHARS = 200
# Document fields a source can describe its files with (SharePoint library mode, EL-7352).
DOCUMENT_FIELDS = ("document_id", "owner", "approver", "approval_date", "category")
MAX_EVIDENCE_CHARS = 2500        # per chunk sent to the model
MAX_QUERIES_PER_QUESTION = 3
MAX_ANSWER_OUTPUT_TOKENS = 3000
SEARCH_STEP_R0 = "primary_all"
LANGUAGE_NAMES = {"en": "English", "hu": "Hungarian", "de": "German", "fr": "French", "es": "Spanish",
                  "it": "Italian", "pl": "Polish", "cs": "Czech", "sk": "Slovak", "ro": "Romanian", "uk": "Ukrainian",
                  "ru": "Russian", "nl": "Dutch", "pt": "Portuguese"}


@dataclass(frozen=True)
class QuestionInput:
    id: int
    client_number: str | None
    text: str
    group: str | None
    file_context: str | None
    context: str | None = None     # the joined background text of this question (see core/contexts/join.py)
    sheet: str | None = None       # the sheet of the questionnaire, which a limited exclusion is matched against


@dataclass
class Evidence:
    """One deduplicated search hit with the reference built from its metadata."""

    index: int
    text: str
    name: str
    page_number: int | None
    chunk_id: str | None
    score: float
    source_name: str | None = None
    title: str | None = None          # document title from the PDF metadata, when the loader stored one
    section_number: str | None = None  # "4.2", from the loader's chunk metadata (EL-7355), absent when unknown
    section_title: str | None = None   # "Access review"
    url: str | None = None             # a link a person can open: a SharePoint file, a Confluence page, a Jira issue
    document: dict[str, str] = field(default_factory=dict)   # DOCUMENT_FIELDS the source knows

    def reference(self) -> dict[str, Any]:
        return {
            "item_key": self.name, "name": self.name, "title": self.title, "url": self.url,
            "page_number": self.page_number,
            "section_number": self.section_number, "section_title": self.section_title,
            "quote": self.text[:MAX_QUOTE_CHARS],
            "chunk_id": self.chunk_id, "score": round(self.score, 4), "source": self.source_name,
            **self.document,
        }


@dataclass
class QuestionResult:
    question_id: int
    status: str
    answer_en: str | None = None
    not_found_reason: str | None = None
    references: list[dict[str, Any]] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    queries: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    search_step: str = SEARCH_STEP_R0
    error: str | None = None


@dataclass
class BatchOutcome:
    results: list[QuestionResult]
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    duration_ms: int = 0
    retries: int = 0


# ----------------------------------------------------------------------- schemas


class _Queries(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question_id: int
    queries: list[str] = Field(default_factory=list)   # clipped to MAX_QUERIES_PER_QUESTION in code, not rejected


class UnderstandAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[_Queries]


class _Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question_id: int
    status: str = Field(pattern="^(answered|suggested|not_found)$")
    answer_en: str | None = None
    evidence: list[int] = Field(default_factory=list)
    not_found_reason: str | None = None
    context_only: bool = False     # the answer rests on the background text, not on a source document


class AnswerPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answers: list[_Answer]


# ----------------------------------------------------------------- hit handling


def reference_from_hit(hit: SearchHit, index: int, source_name: str | None = None,
                       issue_names: Mapping[str, Mapping[str, str]] | None = None,
                       source_id: str | None = None) -> Evidence:
    """Build the reference from chunk metadata and the listed Jira issue names (PLAN.md §5.5 step 3).

    The artifact loader stores the file under ``name`` (also ``source``/``file_name`` in other
    loaders); the PDF loader stores a 0-based ``page`` (langchain convention) or a 1-based
    ``page_number``; PDF and Word loaders store ``section_number`` / ``section_title`` when they know
    the section; ``chunk_id`` identifies the chunk. The link is ``web_url``, else an http(s) ``source``.
    A chunk without a file name whose ``source`` is a web address is a page, named by its ``title``.
    A Jira chunk without a file name is named by the entry for its ``issue_key`` (the key and the
    title) in the list of the source that found it, ``issue_names[source_id]``, else by the key: its
    ``source`` can be the chunker's temporary file, so the link then comes from the search's
    ``source_info.url``.
    """
    meta = hit.metadata or {}
    title = meta.get("title")
    title = title.strip() if isinstance(title, str) and title.strip() else None
    source_url = _url(meta.get("source"))
    url = _url(meta.get("web_url")) or source_url
    name = meta.get("name") or meta.get("file_name")
    issue_key = _text(meta.get("issue_key"), MAX_DOCUMENT_FIELD_CHARS)
    info = meta.get("source_info")
    if issue_key and not url and isinstance(info, dict):
        url = _url(info.get("url"))
    if not name and issue_key:
        name = (issue_names or {}).get(source_id, {}).get(issue_key) or issue_key
    elif not name and source_url and title:
        name = title    # kept whole: a "/" in a title does not separate path parts
    else:
        name = str(name or meta.get("source") or meta.get("title") or "unknown").rsplit("/", 1)[-1]
    page = None
    if meta.get("page_number") is not None:
        page = _int(meta.get("page_number"))
    elif meta.get("page") is not None:
        value = _int(meta.get("page"))
        page = value + 1 if value is not None else None
    chunk_id = meta.get("chunk_id")
    return Evidence(index=index, text=hit.page_content or "", name=name, page_number=page,
                    chunk_id=str(chunk_id) if chunk_id is not None else None, score=float(hit.score or 0.0),
                    source_name=source_name, title=title,
                    section_number=_text(meta.get("section_number"), MAX_SECTION_NUMBER_CHARS),
                    section_title=_text(meta.get("section_title"), MAX_SECTION_TITLE_CHARS),
                    url=url,
                    document={key: value for key in DOCUMENT_FIELDS
                              if (value := _field_text(meta.get(key))) is not None})


def _url(value: Any) -> str | None:
    """An absolute http(s) link, else unknown: chunk metadata decides it, so nothing else is kept."""
    if not isinstance(value, str) or len(value) > MAX_URL_CHARS or any(c in value for c in "\r\n\t"):
        return None
    try:
        return value.strip() if safe_link(value) else None
    except ValueError:    # an address the URL parser rejects, such as an unclosed "["
        return None


def _field_text(value: Any) -> str | None:
    """A document field as bounded single-line text; a multi-value field becomes ``a, b``."""
    if isinstance(value, list):
        value = ", ".join(v for v in value if isinstance(v, str) and v.strip())
    return _text(value, MAX_DOCUMENT_FIELD_CHARS)


def _text(value: Any, limit: int) -> str | None:
    """A non-empty single-line string from chunk metadata, cut to ``limit``; anything else is unknown.

    Numbers are refused too: a section number stored as a JSON number has lost its form (4.10 -> 4.1)."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())[:limit]
    return text or None


def dedupe_hits(hits: Sequence[tuple[SearchHit, str | None] | tuple[SearchHit, str | None, str]],
                issue_names: Mapping[str, Mapping[str, str]] | None = None) -> list[Evidence]:
    seen: set[tuple[str, str | None, int | None, str | None, str | None]] = set()
    out: list[Evidence] = []
    for hit, source_name, *source_id in sorted(hits, key=lambda h: -(h[0].score or 0.0)):
        ev = reference_from_hit(hit, len(out) + 1, source_name, issue_names, *source_id)
        meta = hit.metadata or {}
        # The text, each comment and each attachment of one issue share its name and link, and each restarts
        # the chunk numbers: only the document id keeps them apart.
        part = str(meta.get("id")) if meta.get("issue_key") else None
        key = (ev.name, ev.url, ev.page_number, ev.chunk_id, part)
        if key in seen:
            continue
        seen.add(key)
        ev.index = len(out) + 1
        out.append(ev)
    return out


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------- prompts


def _question_block(q: QuestionInput) -> str:
    """The question with its background text; the text is shown whole, the join already fitted it to the limit."""
    head = f"Question id {q.id} (group: {q.group or '-'}):\n{q.text}"
    return f"{head}\nBackground for question {q.id}:\n{q.context}" if q.context else head


def understand_messages(prompt: str, questions: Sequence[QuestionInput], *, source_language: str,
                        previous_queries: dict[int, list[str]] | None = None) -> list[dict[str, str]]:
    system = (prompt.strip() + "\n\nReturn strict JSON: {\"items\": [{\"question_id\": <id>, \"queries\": [\"...\"]}]} "
              f"with 1 to {MAX_QUERIES_PER_QUESTION} queries per question, written in {LANGUAGE_NAMES.get(source_language, source_language)}. "
              "Background text under a question helps you choose search terms; it is not evidence.")
    lines = []
    for q in questions:
        lines.append(_question_block(q))
        if previous_queries and q.id in previous_queries:
            lines.append("Previous queries found no usable evidence, rephrase with different vocabulary: "
                         + "; ".join(previous_queries[q.id]))
    return [{"role": "system", "content": system}, {"role": "user", "content": "\n\n".join(lines)}]


def answer_messages(prompt: str, questions: Sequence[QuestionInput], evidence: Sequence[Evidence], *,
                    max_references: int) -> list[dict[str, str]]:
    system = (
        prompt.strip() + "\n\n"
        "Return strict JSON: {\"answers\": [{\"question_id\": <id>, \"status\": \"answered\"|\"suggested\"|\"not_found\", "
        "\"answer_en\": \"<at most four sentences in English, or null>\", \"evidence\": [<evidence numbers you relied on>], "
        "\"context_only\": <true only when the answer rests on the background text and no evidence supports it>, "
        f"\"not_found_reason\": \"<short reason, or null>\"}}]}}. Cite at most {max_references} evidence numbers per question, "
        "only numbers from the evidence list, never from memory. Use \"suggested\" when the evidence is related but does not "
        "state the fact directly. Use \"not_found\" only when neither the evidence nor the background text answers the question; "
        "then answer_en is null. "
        "Background text under a question is context for reading the question, not evidence: never cite it as evidence. "
        "This is an exception to any rule above that allows only evidence: when no evidence states a fact but the background "
        "text states it directly, return status \"suggested\", \"evidence\": [] and \"context_only\": true, and answer from "
        "that text. "
        "When the background text and the evidence disagree, the evidence wins; when the question has its own background, "
        "that is more specific than the group or overall background."
    )
    parts = ["Evidence:"] if evidence else ["Evidence: none"]
    for ev in evidence:
        where = f"{ev.name}" + (f", page {ev.page_number}" if ev.page_number else "")
        parts.append(f"[{ev.index}] ({where})\n{ev.text[:MAX_EVIDENCE_CHARS]}")
    parts.append("Questions:")
    for q in questions:
        parts.append(_question_block(q))
    return [{"role": "system", "content": system}, {"role": "user", "content": "\n\n".join(parts)}]


def _normalise_answers(payload: Any) -> Any:
    """Models sometimes return ``Answered`` or ``NOT_FOUND``; the schema is strict, so lower-case first."""
    if isinstance(payload, list):
        payload = {"answers": payload}
    if isinstance(payload, dict) and isinstance(payload.get("answers"), list):
        for item in payload["answers"]:
            if isinstance(item, dict) and isinstance(item.get("status"), str):
                item["status"] = item["status"].strip().lower()
    return payload


def _parse(model_cls, payload: Any):
    if model_cls is AnswerPayload:
        payload = _normalise_answers(payload)
    elif isinstance(payload, list):
        payload = {"items": payload}
    try:
        return model_cls.model_validate(payload)
    except ValidationError as exc:
        raise LlmJsonError(f"model answer failed validation: {str(exc)[:300]}") from exc


# --------------------------------------------------------------------- engine


SearchFn = Callable[[str], list[tuple[SearchHit, str | None] | tuple[SearchHit, str | None, str]]]


@dataclass
class R0Engine:
    llm: Any
    search: SearchFn                 # query -> [(hit, source_name, source_id)] over every source of the run
    prompts: dict[str, str]          # prompt.understanding, prompt.answering
    settings: dict[str, Any]         # run.max_references, search.rephrase_retries, ...
    model: str | None = None
    source_language: str = "en"
    # sources_snapshot id -> Jira issue key -> "<key>: <title>"
    issue_names: Mapping[str, Mapping[str, str]] = field(default_factory=dict)

    def answer_batch(self, questions: Sequence[QuestionInput]) -> BatchOutcome:
        tokens_in = tokens_out = duration = 0

        def tally(result: LlmResult) -> None:
            nonlocal tokens_in, tokens_out, duration
            tokens_in += result.tokens_in
            tokens_out += result.tokens_out
            duration += result.duration_ms

        max_refs = int(self.settings.get("run.max_references", 3))
        retries_allowed = int(self.settings.get("search.rephrase_retries", 2))
        by_id = {q.id: q for q in questions}
        queries_by_q: dict[int, list[str]] = {}
        clipped: set[int] = set()          # items whose understanding answer had more queries than allowed
        results: dict[int, QuestionResult] = {}
        pending = list(questions)
        previous: dict[int, list[str]] = {}
        retries = 0
        model_used = self.model or getattr(self.llm, "default_model", "") or ""
        while pending:
            payload, result = self.llm.complete_json(
                understand_messages(self.prompts["prompt.understanding"], pending, source_language=self.source_language,
                                    previous_queries=previous or None),
                model=self.model, max_tokens=1500)
            tally(result)
            model_used = result.model or model_used
            understood = _parse(UnderstandAnswer, payload)
            for item in understood.items:
                if item.question_id in by_id:
                    cleaned = [q.strip() for q in item.queries if q.strip()]
                    if len(cleaned) > MAX_QUERIES_PER_QUESTION:
                        clipped.add(item.question_id)
                    queries_by_q[item.question_id] = cleaned[:MAX_QUERIES_PER_QUESTION]
            # search every query once; evidence is shared by the batch (same group)
            raw: list[tuple[SearchHit, str | None] | tuple[SearchHit, str | None, str]] = []
            for q in pending:
                for query in queries_by_q.get(q.id) or [q.text[:300]]:
                    raw.extend(self.search(query))
            evidence = dedupe_hits(raw, self.issue_names)
            # Without hits the model is asked only on the last try and only about the questions that have a
            # background text it could still answer from; earlier tries just rephrase the search, and a question
            # with no background keeps the default "no evidence found" result.
            if evidence:
                to_answer = pending
            else:
                to_answer = [q for q in pending if q.context] if retries >= retries_allowed else []
            if not to_answer:
                answers = []
            else:
                payload, result = self.llm.complete_json(
                    answer_messages(self.prompts["prompt.answering"], to_answer, evidence, max_references=max_refs),
                    model=self.model, max_tokens=MAX_ANSWER_OUTPUT_TOKENS)
                tally(result)
                answers = _parse(AnswerPayload, payload).answers
            answered_ids: set[int] = set()
            for item in answers:
                q = by_id.get(item.question_id)
                if q is None or item.question_id in results:
                    continue
                evidence_by_index = {ev.index: ev for ev in evidence}
                chosen = [evidence_by_index[i] for i in item.evidence if i in evidence_by_index][:max_refs]
                status = item.status
                flags: list[str] = ["queries_clipped"] if q.id in clipped else []
                text = (item.answer_en or "").strip() or None
                reason = item.not_found_reason
                if status in (STATUS_ANSWERED, STATUS_SUGGESTED) and not chosen:
                    if q.context and item.context_only:
                        # Background text may carry a fact no source states: show it as a suggestion, never as an answer.
                        status = STATUS_SUGGESTED
                        flags.append(CONTEXT_ONLY_FLAG)
                        reason = CONTEXT_ONLY_REASON
                    else:
                        flags.append("no_reference")
                        status = STATUS_NOT_FOUND      # no reference demotes to not_found, text kept as note
                if status == STATUS_NOT_FOUND and item.evidence == [] and retries < retries_allowed and "no_reference" not in flags:
                    continue                           # try again with rephrased queries
                if text and len(re.findall(r"[.!?](\s|$)", text)) > 4:
                    flags.append("long_answer")
                results[q.id] = QuestionResult(
                    question_id=q.id, status=status, answer_en=text,
                    not_found_reason=(reason or ("no reference cited" if "no_reference" in flags else None)),
                    references=[ev.reference() for ev in chosen],
                    evidence={"hits": [{"name": ev.name, "page_number": ev.page_number, "score": ev.score,
                                        "chunk_id": ev.chunk_id, "section_number": ev.section_number,
                                        "section_title": ev.section_title} for ev in evidence[:12]],
                              "retries": retries},
                    queries=list(queries_by_q.get(q.id) or []), flags=flags,
                )
                answered_ids.add(q.id)
            pending = [q for q in pending if q.id not in results]
            if not pending:
                break
            if retries >= retries_allowed:
                for q in pending:
                    results[q.id] = QuestionResult(
                        question_id=q.id, status=STATUS_NOT_FOUND,
                        not_found_reason="no evidence found after rephrasing the search queries",
                        evidence={"hits": [], "retries": retries}, queries=list(queries_by_q.get(q.id) or []),
                        flags=["queries_clipped"] if q.id in clipped else [])
                break
            retries += 1
            previous = {q.id: queries_by_q.get(q.id, []) for q in pending}
        ordered = [results[q.id] for q in questions]
        return BatchOutcome(results=ordered, model=model_used, tokens_in=tokens_in, tokens_out=tokens_out,
                            duration_ms=duration, retries=retries)
