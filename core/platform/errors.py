"""Typed errors for calls to the ELITEA platform.

Every error carries the HTTP status (when there was one), a stable ``kind``, a
``detail`` cut to 500 characters and a ``retryable`` flag. Request headers, tokens
and cookies are never part of an error.
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping

MAX_DETAIL_CHARS = 500
_BODY_SNIFF_CHARS = 4096


def _clip(text: str) -> str:
    return text if len(text) <= MAX_DETAIL_CHARS else text[:MAX_DETAIL_CHARS]


class PlatformError(Exception):
    """Base error of the platform client."""

    default_kind = "platform_error"
    default_retryable = False

    def __init__(
        self,
        detail: str = "",
        *,
        status: int | None = None,
        kind: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        self.status = status
        self.kind = kind or self.default_kind
        self.detail = _clip(str(detail))
        self.retryable = self.default_retryable if retryable is None else retryable
        head = self.kind if status is None else f"{self.kind} (HTTP {status})"
        super().__init__(f"{head}: {self.detail}" if self.detail else head)


class CredentialExpired(PlatformError):
    """The platform refused the credential (401, 403, or a redirect to a login page)."""

    default_kind = "credential_expired"


class GovernanceRefused(PlatformError):
    """The platform refused the run by policy; ``code`` is the platform reason code."""

    default_kind = "governance_refused"

    def __init__(self, detail: str = "", *, code: str | None = None, status: int | None = 403, **kw: Any) -> None:
        super().__init__(detail, status=status, **kw)
        self.code = code


class BudgetExceeded(PlatformError):
    """The project or member budget is used up; ``code`` is the platform budget code."""

    default_kind = "budget_exceeded"

    def __init__(self, detail: str = "", *, code: str | None = None, status: int | None = 429, **kw: Any) -> None:
        super().__init__(detail, status=status, **kw)
        self.code = code


class RateLimited(PlatformError):
    """HTTP 429 that is not a budget refusal."""

    default_kind = "rate_limited"
    default_retryable = True

    def __init__(self, detail: str = "", *, retry_after: float | None = None, status: int | None = 429, **kw: Any) -> None:
        super().__init__(detail, status=status, **kw)
        self.retry_after = retry_after


class NotFound(PlatformError):
    """HTTP 404, or a 400 the platform uses for a missing file."""

    default_kind = "not_found"


class PlatformUnavailable(PlatformError):
    """HTTP 5xx, or a connect/read failure."""

    default_kind = "platform_unavailable"
    default_retryable = True


class PlatformTimeout(PlatformError):
    """A request or a wait ran past its deadline."""

    default_kind = "timeout"


def _detail_from(parsed: Any, text: str) -> str:
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            return err["message"]
        if isinstance(err, str):
            return err
        if isinstance(parsed.get("message"), str):
            return parsed["message"]
    return text


def _retry_after(headers: Mapping[str, str] | None, parsed: Any) -> float | None:
    raw: Any = None
    if headers is not None:
        raw = headers.get("retry-after") or headers.get("Retry-After")
    if raw is None and isinstance(parsed, dict):
        raw = parsed.get("retry_after")
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


# A budget refusal relayed by a model proxy (LiteLLM re-wraps the upstream body as a generic 429
# "throttling_error"), recognised by the platform's own budget code or message. Retrying it cannot help.
_BUDGET_CODES = ("project_budget_exceeded", "member_budget_exceeded")
_BUDGET_MESSAGE = "budget for shared models has been reached"


def _relayed_budget_code(text: str) -> str | None:
    """The budget code found in a 429 body ("" when only the message is there), or None."""
    for code in _BUDGET_CODES:
        if code in text:
            return code
    return "" if _BUDGET_MESSAGE in text.lower() else None


def error_from_response(
    status: int,
    body: bytes,
    *,
    headers: Mapping[str, str] | None = None,
    redact: Iterable[str] = (),
) -> PlatformError:
    """Map a non-2xx platform response to a typed error.

    ``redact`` lists secret values to blank out of the detail if the platform echoes them.
    """
    text = body[:_BODY_SNIFF_CHARS].decode("utf-8", "replace")
    parsed: Any = None
    if text.lstrip().startswith(("{", "[")):
        try:
            parsed = json.loads(body.decode("utf-8", "replace"))
        except ValueError:
            parsed = None
    detail = _detail_from(parsed, text)
    for secret in redact:
        if secret and len(secret) >= 6:
            detail = detail.replace(secret, "[redacted]")
    err = parsed.get("error") if isinstance(parsed, dict) else None

    if isinstance(err, dict) and err.get("type") == "budget_exceeded":
        code = err.get("code")
        return BudgetExceeded(detail, code=code if isinstance(code, str) else None, status=status)
    if 300 <= status < 400:
        return CredentialExpired("redirected to a login page", status=status, kind="redirected")
    if status == 401:
        return CredentialExpired(detail, status=status)
    if status == 403:
        code = parsed.get("code") if isinstance(parsed, dict) else None
        if isinstance(code, str):
            return GovernanceRefused(detail, code=code, status=status)
        return CredentialExpired(detail, status=status)
    if status == 404:
        return NotFound(detail, status=status)
    if status == 429:
        relayed = _relayed_budget_code(text)
        if relayed is not None:
            return BudgetExceeded(detail, code=relayed or None, status=status)
        return RateLimited(detail, retry_after=_retry_after(headers, parsed), status=status)
    if status >= 500:
        return PlatformUnavailable(detail, status=status)
    kinds = {400: "bad_request", 409: "conflict", 413: "payload_too_large"}
    return PlatformError(detail, status=status, kind=kinds.get(status, f"http_{status}"))
