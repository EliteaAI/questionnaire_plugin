"""Vision transcription of one page: a scanned PDF page or a screenshot goes to the vision model, which
returns the text lines of the page. The lines then take the same path as the text lines of a PDF page
(number rules, window extraction, skipped report), so the model never invents a location or a number.

A model failure of one page does not stop the file: the page comes back with a ``reason`` for the skipped
report. A credential or budget refusal is raised again, because the stage runner pauses the run on it.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..platform.errors import (
    BudgetExceeded,
    CredentialExpired,
    GovernanceRefused,
    PlatformError,
    PlatformTimeout,
)
from ..platform.llm import LlmJsonError, image_part
from .pdf import clean_line
from .questions import STATS_LOCK, ExtractionStats, count_result
from .xlsx import MAX_ROWS_PER_SHEET

PAGE_FAILED = "page_failed"
IMAGE_TOO_LARGE = "image_too_large"
MAX_VISION_OUTPUT_TOKENS = 8000

VISION_SYSTEM = (
    "You transcribe one page of a questionnaire from its image. Answer with a JSON object "
    "{\"lines\": [\"...\"]}: one string for each line of text on the page, in reading order, verbatim. Keep the "
    "number that starts a line (for example `3.2 Is the policy reviewed?`) as part of the string. Join the lines of "
    "one wrapped question into one string. Do not answer, translate or summarise, and return the JSON only."
)


@dataclass
class Transcript:
    """The text lines of one page, or the reason the page gave none (``page_failed``, ``image_too_large``)."""

    lines: list[str] = field(default_factory=list)
    reason: str | None = None
    detail: str = ""


def vision_messages(images: Sequence[tuple[bytes, str]], text: str = "") -> list[dict[str, Any]]:
    """The chat messages of one page: the images as parts, after the text the file itself gave for the page."""
    parts: list[dict[str, Any]] = []
    if text.strip():
        parts.append({"type": "text", "text": "Text already read from the page (it may be partial):\n" + text})
    parts.extend(image_part(data, mime) for data, mime in images)       # raises image_too_large before any request
    return [{"role": "system", "content": VISION_SYSTEM}, {"role": "user", "content": parts}]


def parse_lines(payload: Any) -> list[str]:
    """The lines of the model answer: ``{"lines": [...]}`` or a bare list; anything else is a retryable bad answer.
    A non-text item is dropped, a line is cleaned like a text line of a PDF (NUL byte and lone surrogate), and a page keeps at most ``MAX_ROWS_PER_SHEET`` lines."""
    lines = payload.get("lines") if isinstance(payload, dict) else payload
    if not isinstance(lines, list):
        raise LlmJsonError("vision answer has no list of lines")
    cleaned = (clean_line(item) for item in lines if isinstance(item, str))
    return [line for line in cleaned if line][:MAX_ROWS_PER_SHEET]


def transcribe_page(
    llm, model: str, images: Sequence[tuple[bytes, str]], *, text: str = "", stats: ExtractionStats,
    retries: int, backoff: Sequence[float], check: Callable[[], None], sleep: Callable[[float], None] = time.sleep,
) -> Transcript:
    """One vision call for a page, retried like an answering batch.

    A retryable ``PlatformError``, a ``PlatformTimeout`` (not flagged retryable, but a vision call is slow and a
    second try often passes) or an ``LlmJsonError`` is retried up to ``retries`` times, waiting ``backoff[n]``
    seconds; a refusal by policy, a spent retry count and a non-retryable error give a ``page_failed`` transcript,
    and an image over the size cap gives ``image_too_large``. ``CredentialExpired`` and ``BudgetExceeded`` are
    raised again (they are subclasses of ``PlatformError``, so they are caught first), and ``check`` raises
    cancel and lease loss."""
    try:
        messages = vision_messages(images, text)
    except PlatformError as exc:
        return Transcript(reason=IMAGE_TOO_LARGE if exc.kind == IMAGE_TOO_LARGE else PAGE_FAILED, detail=exc.detail)
    attempt = 0
    while True:
        check()
        try:
            payload, result = llm.complete_json(messages, model=model, max_tokens=MAX_VISION_OUTPUT_TOKENS)
            count_result(stats, result)
            return Transcript(lines=parse_lines(payload))
        except (CredentialExpired, BudgetExceeded):
            raise
        except GovernanceRefused as exc:
            return Transcript(reason=PAGE_FAILED, detail=f"refused by the platform: {exc.detail}")
        except PlatformError as exc:
            if not (exc.retryable or isinstance(exc, PlatformTimeout)) or attempt >= retries:
                return Transcript(reason=PAGE_FAILED, detail=f"{exc.kind}: {exc.detail}"[:500])
            with STATS_LOCK:
                stats.window_retries += 1
            sleep(backoff[min(attempt, len(backoff) - 1)])
            attempt += 1
