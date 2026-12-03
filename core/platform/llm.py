"""Model calls through the platform's LLM proxy (PLAN.md §9.5).

The proxy speaks the OpenAI chat-completions protocol at ``<platform>/llm/v1`` and
authenticates the caller by the session cookie (``api_key`` is the placeholder
``"session"``) or a bearer token; ``X-Project-Id`` attributes the spend to the project.
We use the ``openai`` SDK as the transport and map its errors to the typed platform
errors, so stages treat a model call and a toolkit call alike (401 pauses the run, 429
budget pauses, non-JSON or truncated bodies are retryable transport errors).

Structured output is asked for in the prompt and parsed with ``parse_json`` (fences,
leading prose and trailing text are tolerated); callers validate with pydantic.
"""

from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from .client import PlatformAuth
from .errors import (
    BudgetExceeded,
    CredentialExpired,
    PlatformError,
    PlatformTimeout,
    PlatformUnavailable,
    RateLimited,
    error_from_response,
)

LLM_PATH = "/llm/v1"
DEFAULT_MAX_OUTPUT_TOKENS = 4000
MAX_PROMPT_CHARS = 400_000
MAX_IMAGE_BYTES = 5 * 1024 * 1024      # decoded bytes of one image part; read at call time so a test can lower it


def image_part(data: bytes, mime: str) -> dict[str, Any]:
    """One chat content part that carries an image as a data URL (the OpenAI chat shape).

    Raises a non-retryable ``image_too_large`` before any request when the image passes ``MAX_IMAGE_BYTES``."""
    if len(data) > MAX_IMAGE_BYTES:
        raise PlatformError(f"image is {len(data)} bytes, the limit is {MAX_IMAGE_BYTES}", kind="image_too_large")
    encoded = base64.b64encode(data).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}}


def prompt_chars(messages: Sequence[Mapping[str, Any]]) -> int:
    """Characters of the text a prompt carries. Content may be a string or a list of parts; only text
    parts count, because the base64 text of an image part would trip the guard for a small image."""
    total = 0
    for message in messages:
        content = message.get("content", "")
        if isinstance(content, list):
            total += sum(len(str(part.get("text", ""))) for part in content
                         if isinstance(part, Mapping) and part.get("type") == "text")
        else:
            total += len(str(content))
    return total


@dataclass(frozen=True)
class LlmResult:
    text: str
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    duration_ms: int = 0
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


class LlmJsonError(PlatformError):
    """The model answered, but not with the JSON we asked for (retryable once with a nudge)."""

    default_kind = "bad_model_json"
    default_retryable = True


_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.S)


def parse_json(text: str) -> Any:
    """Extract the first JSON value from a model answer.

    Accepts a bare JSON document, a fenced block, or prose around the first ``{``/``[``.
    Raises ``LlmJsonError`` when nothing parses.
    """
    if not isinstance(text, str) or not text.strip():
        raise LlmJsonError("empty model answer")
    candidates: list[str] = []
    fenced = _FENCE_RE.search(text)
    if fenced:
        candidates.append(fenced.group(1))
    stripped = text.strip()
    candidates.append(stripped)
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = stripped.find(opener), stripped.rfind(closer)
        if start != -1 and end > start:
            candidates.append(stripped[start:end + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate, strict=False)
        except ValueError:
            continue
    raise LlmJsonError("model answer is not JSON")


class LlmClient:
    """Chat completions through the proxy."""

    def __init__(
        self,
        base_url: str,
        auth: PlatformAuth,
        project_id: int,
        *,
        timeout: float = 180.0,
        max_retries: int = 0,
        http_client: Any = None,
        default_model: str = "",
    ) -> None:
        from openai import OpenAI  # imported lazily so the API container's import stays cheap

        if project_id <= 0:
            raise ValueError("project_id must be positive")
        headers = {**auth.headers(), "X-Project-Id": str(project_id)}
        api_key = auth.token or "session"
        self._auth = auth
        self.project_id = project_id
        self.default_model = default_model
        self._client = OpenAI(
            base_url=base_url.rstrip("/") + LLM_PATH,
            api_key=api_key,
            default_headers={k: v for k, v in headers.items() if k != "Authorization"},
            timeout=timeout,
            max_retries=max_retries,
            http_client=http_client,
        )

    def close(self) -> None:
        self._client.close()

    def complete(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model: str | None = None,
        max_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
        temperature: float | None = 0.0,
    ) -> LlmResult:
        """One chat completion; raises typed platform errors. A message content is a string or a list of
        text and image parts (``image_part``)."""
        import openai

        model_name = model or self.default_model
        if not model_name:
            raise ValueError("no model configured for this call")
        total = prompt_chars(messages)
        if total > MAX_PROMPT_CHARS:
            raise PlatformError(f"prompt is {total} characters, the limit is {MAX_PROMPT_CHARS}", kind="prompt_too_large")
        kwargs: dict[str, Any] = {"model": model_name, "messages": list(messages), "max_tokens": max_tokens}
        if temperature is not None:
            kwargs["temperature"] = temperature
        began = time.monotonic()
        try:
            response = self._client.chat.completions.create(**kwargs)
        except openai.APITimeoutError as exc:
            raise PlatformTimeout("model call timed out") from exc
        except openai.APIConnectionError as exc:
            raise PlatformUnavailable(f"{type(exc).__name__} calling the LLM proxy") from exc
        except openai.APIStatusError as exc:
            raise self._map_status(exc) from exc
        except (openai.APIResponseValidationError, ValueError) as exc:
            raise PlatformError("LLM proxy answered with an unexpected body", kind="bad_payload", retryable=True) from exc
        duration = int((time.monotonic() - began) * 1000)
        try:
            choice = response.choices[0]
            text = choice.message.content
        except (AttributeError, IndexError, TypeError) as exc:
            raise PlatformError("LLM proxy answered without a choice", kind="bad_payload", retryable=True) from exc
        if isinstance(text, list):  # some providers return content parts
            text = "".join(getattr(p, "text", "") or (p.get("text", "") if isinstance(p, dict) else "") for p in text)
        if text is None:
            text = ""
        usage = getattr(response, "usage", None)
        return LlmResult(
            text=str(text),
            model=str(getattr(response, "model", model_name) or model_name),
            tokens_in=int(getattr(usage, "prompt_tokens", 0) or 0),
            tokens_out=int(getattr(usage, "completion_tokens", 0) or 0),
            duration_ms=duration,
            raw=response.model_dump() if hasattr(response, "model_dump") else {},
        )

    def complete_json(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model: str | None = None,
        max_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    ) -> tuple[Any, LlmResult]:
        """Completion plus parsed JSON; one nudge retry when the first answer is not JSON."""
        result = self.complete(messages, model=model, max_tokens=max_tokens)
        try:
            return parse_json(result.text), result
        except LlmJsonError:
            nudged = [*messages, {"role": "assistant", "content": result.text},
                      {"role": "user", "content": "Return only the JSON, with no explanation and no code fence."}]
            second = self.complete(nudged, model=model, max_tokens=max_tokens)
            merged = LlmResult(second.text, second.model, result.tokens_in + second.tokens_in,
                               result.tokens_out + second.tokens_out, result.duration_ms + second.duration_ms, second.raw)
            return parse_json(second.text), merged

    def _map_status(self, exc: Any) -> PlatformError:
        status = int(getattr(exc, "status_code", 0) or 0)
        body = getattr(getattr(exc, "response", None), "content", b"") or b""
        if not isinstance(body, (bytes, bytearray)):
            body = str(body).encode("utf-8", "replace")
        headers = getattr(getattr(exc, "response", None), "headers", None)
        mapped = error_from_response(status, bytes(body), headers=headers, redact=self._auth.secrets())
        # The proxy wraps upstream errors; keep the typed classes, reduce noise in the detail.
        if isinstance(mapped, (CredentialExpired, BudgetExceeded, RateLimited, PlatformUnavailable)):
            return mapped
        return mapped


class FakeLlmClient:
    """Scripted stand-in: ``responses`` is a list of strings or callables ``(messages) -> str``
    consumed in order (the last one repeats), or a single callable."""

    def __init__(self, responses: Sequence[Any] | Callable[[Sequence[Mapping[str, str]]], str] | None = None,
                 *, model: str = "fake-model", fail_with: Exception | None = None, fail_times: int = 0) -> None:
        self._responses = list(responses) if isinstance(responses, (list, tuple)) else ([responses] if responses else ['{}'])
        self.calls: list[list[Mapping[str, str]]] = []
        self.default_model = model
        self.project_id = 1
        self.fail_with = fail_with
        self.fail_times = fail_times

    def close(self) -> None:
        pass

    def complete(self, messages, *, model=None, max_tokens=DEFAULT_MAX_OUTPUT_TOKENS, temperature=0.0) -> LlmResult:
        self.calls.append(list(messages))
        if self.fail_with is not None and (self.fail_times == 0 or len(self.calls) <= self.fail_times):
            raise self.fail_with
        index = min(len(self.calls) - 1, len(self._responses) - 1)
        item = self._responses[index]
        text = item(messages) if callable(item) else str(item)
        return LlmResult(text=text, model=model or self.default_model, tokens_in=10, tokens_out=5, duration_ms=1)

    def complete_json(self, messages, *, model=None, max_tokens=DEFAULT_MAX_OUTPUT_TOKENS):
        result = self.complete(messages, model=model, max_tokens=max_tokens)
        return parse_json(result.text), result
