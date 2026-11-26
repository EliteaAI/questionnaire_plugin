"""HTTP client for the ELITEA platform (pylon_main REST API v2).

Framework-free: only httpx and the standard library. Endpoint shapes follow the
platform code in ``pylon_main/plugins`` (``elitea_core``, ``artifacts``,
``configurations``). Every call has a timeout and a bounded response size, and every
call carries ``X-Project-Id`` for cost attribution.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import IO, Any, Callable, Mapping
from urllib.parse import quote, urlsplit

import httpx

from .errors import (
    NotFound,
    PlatformError,
    PlatformTimeout,
    PlatformUnavailable,
    error_from_response,
)

API_PREFIX = "/api/v2"
TERMINAL_INDEX_STATES = frozenset({"completed", "failed", "cancelled", "partly_indexed"})
DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
# artifacts/utils/utils.py DEFAULT_MAX_FILE_UPLOAD_SIZE_MB (vault key chat_max_file_upload_size_mb)
DEFAULT_MAX_UPLOAD_BYTES = 150 * 1024 * 1024
_ERROR_BODY_LIMIT = 64 * 1024
_BUCKET_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_EXPIRATION_MEASURES = frozenset({"days", "weeks", "months", "years"})
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


# --------------------------------------------------------------------------- auth


@dataclass(frozen=True)
class PlatformAuth:
    """Credential for the platform: a bearer token or a session cookie value.

    Values are excluded from ``repr``. The cookie name defaults to ``session``
    (the platform's ``api_key = "session"`` convention).
    """

    token: str | None = field(default=None, repr=False)
    session_cookie: str | None = field(default=None, repr=False)
    session_cookie_name: str = "session"

    def __post_init__(self) -> None:
        if bool(self.token) == bool(self.session_cookie):
            raise ValueError("PlatformAuth needs exactly one of token or session_cookie")
        for value in (self.token, self.session_cookie, self.session_cookie_name):
            if value and _CONTROL_CHARS.search(value):
                raise ValueError("credential contains control characters")

    def headers(self) -> dict[str, str]:
        """Auth headers for one request."""
        if self.token:
            return {"Authorization": f"Bearer {self.token}"}
        return {"Cookie": f"{self.session_cookie_name}={self.session_cookie}"}

    def secrets(self) -> tuple[str, ...]:
        """Secret values, used to scrub error details."""
        return tuple(v for v in (self.token, self.session_cookie) if v)


# ------------------------------------------------------------------ result types


@dataclass(frozen=True)
class ToolkitsPage:
    """One page of toolkits and the total count."""

    items: list[dict[str, Any]]
    total: int


@dataclass(frozen=True)
class ToolInvocation:
    """Outcome of ``test_toolkit_tool``.

    Async calls (``await_response=False``) return only ``task_id``. Sync calls return the
    worker result: ``success``, the tool output in ``result``, ``error`` text on failure.
    """

    task_id: str | None = None
    success: bool | None = None
    result: Any = None
    error: str | None = None
    execution_time_seconds: float | None = None
    requires_authorization: bool = False
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class IndexMeta:
    """State of one index of a toolkit (``metadata`` of an ``index_meta`` row)."""

    state: str
    indexed: int | None = None
    total: int | None = None
    indexed_chunks: int | None = None
    report: Any = None
    index_name: str | None = None
    meta_id: str | None = None
    stale: bool = False
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_INDEX_STATES


@dataclass(frozen=True)
class SearchHit:
    """One search result."""

    page_content: str
    metadata: dict[str, Any]
    score: float


@dataclass(frozen=True)
class ProjectBudget:
    """Project budget and current-month spend (``spent`` is the platform's ``spend``)."""

    monthly_limit: float | None
    effective_limit: float | None
    limit_source: str
    spent: float
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


# ---------------------------------------------------------------------- helpers


def normalize_bucket_name(name: str) -> str:
    """Bucket name as the platform stores it: no ``_`` or spaces, lower case.

    Raises ``ValueError`` when the result is not ``[a-z][a-z0-9-]*``
    (``artifacts/api/v2/buckets.py`` create).
    """
    clean = str(name).replace("_", "").replace(" ", "").lower()
    if not _BUCKET_RE.match(clean):
        raise ValueError("bucket name must start with a letter and use letters, digits and hyphens")
    return clean


def _int_id(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{what} must be a positive integer")
    return value


def _seg(value: Any) -> str:
    return quote(str(value), safe="")


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _opt_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _file_name(name: str) -> str:
    if not isinstance(name, str) or not name or _CONTROL_CHARS.search(name) or "\\" in name:
        raise ValueError("file name is empty or has control characters or backslashes")
    if any(part == ".." for part in name.split("/")):
        raise ValueError("file name must not contain '..' segments")
    return name


def _data_size(data: bytes | IO[bytes]) -> int | None:
    if isinstance(data, (bytes, bytearray)):
        return len(data)
    try:
        pos = data.tell()
        end = data.seek(0, 2)
        data.seek(pos)
        return end - pos
    except (AttributeError, OSError, ValueError):
        return None


def _index_meta_of(row: dict[str, Any], fallback_name: str | None = None) -> IndexMeta:
    meta = row["metadata"]
    return IndexMeta(
        state=str(meta.get("state") or "unknown").lower(),
        indexed=_opt_int(meta.get("indexed")),
        total=_opt_int(meta.get("total")),
        indexed_chunks=_opt_int(meta.get("indexed_chunks")),
        report=meta.get("report"),
        index_name=meta.get("collection") if isinstance(meta.get("collection"), str) else fallback_name,
        meta_id=str(row["id"]) if row.get("id") is not None else None,
        stale=bool(row.get("stale", False)),
        raw=row,
    )


def _index_meta_rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, list):
        raise PlatformError("index_meta payload is not a list", kind="bad_payload", retryable=True)
    return [r for r in payload if isinstance(r, dict) and isinstance(r.get("metadata"), dict)]


def parse_index_meta_rows(payload: Any, index_name: str | None = None) -> IndexMeta:
    """Pick one ``index_meta`` row from the list the platform returns.

    The platform returns a list of ``{id, metadata, stale, ...}`` sorted by update time,
    newest first, or ``[]`` when nothing was indexed. With ``index_name`` the row whose
    ``metadata.collection`` matches is used. No row gives ``state="not_found"``.
    """
    rows = _index_meta_rows(payload)
    if index_name is not None:
        rows = [r for r in rows if r["metadata"].get("collection") == index_name]
    if not rows:
        return IndexMeta(state="not_found", index_name=index_name)
    return _index_meta_of(rows[0], index_name)


def wait_for_terminal(
    fetch: Callable[[], IndexMeta],
    *,
    poll_seconds: float = 5.0,
    timeout_seconds: float = 3600.0,
    sleep: Callable[[float], None] = time.sleep,
    deadline_clock: Callable[[], float] = time.monotonic,
    max_poll_errors: int = 3,
) -> IndexMeta:
    """Poll ``fetch`` until the index state is terminal or the deadline passes.

    A retryable error is tolerated up to ``max_poll_errors`` times in a row; others
    propagate. Raises ``PlatformTimeout`` at the deadline.
    """
    if poll_seconds <= 0 or timeout_seconds <= 0:
        raise ValueError("poll_seconds and timeout_seconds must be positive")
    deadline = deadline_clock() + timeout_seconds
    errors = 0
    last_state = "unknown"
    while True:
        try:
            meta: IndexMeta | None = fetch()
            errors = 0
        except PlatformError as exc:
            errors += 1
            if not exc.retryable or errors > max_poll_errors:
                raise
            meta = None
        if meta is not None:
            last_state = meta.state
            if meta.is_terminal:
                return meta
        remaining = deadline - deadline_clock()
        if remaining <= 0:
            raise PlatformTimeout(f"index not finished after {timeout_seconds:g}s, last state {last_state}")
        sleep(min(poll_seconds, remaining))


_RATE_LIMIT_TEXT = re.compile(r"error code:\s*429|rate.?limit|too many requests|no deployments available|try again in",
                              re.I)
_UNAVAILABLE_TEXT = re.compile(r"error code:\s*5\d\d|timed? ?out|temporarily unavailable|connection (reset|refused|error)",
                               re.I)


def classify_tool_error(text: str) -> PlatformError:
    """A failed tool reports its error as text inside a successful HTTP response. Rate limits
    and upstream outages are transient: they must be retried, never turned into a final
    answer (PLAN.md §12, "rate limits arriving as text inside HTTP 200 bodies")."""
    from .errors import RateLimited
    detail = str(text)
    if _RATE_LIMIT_TEXT.search(detail):
        return RateLimited(detail, status=None)
    if _UNAVAILABLE_TEXT.search(detail):
        return PlatformUnavailable(detail)
    return PlatformError(detail, kind="tool_failed")


_STEPBACK_PREFIX = re.compile(r"^Found \d+ documents matching the query\n")


def parse_search_result(value: Any) -> list[SearchHit]:
    """Normalise the output of ``search_index`` / ``stepback_search_index``.

    ``search_index`` returns a list of ``{page_content, metadata, score}`` or a plain
    string when nothing matches (``base_indexer_toolkit.py`` search_index). The stepback
    variant returns ``"Found N documents ...\\n<json list>"`` or a plain string. A plain
    string means no hits, except ``Index '<name>' not found`` which raises ``NotFound``.
    """
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("Index '") and "not found" in text.split("\n", 1)[0]:
            raise NotFound(text, kind="index_not_found")
        match = _STEPBACK_PREFIX.match(text)
        if match:
            text = text[match.end():]
        elif not text.startswith("["):
            return []
        try:
            value = json.loads(text)
        except ValueError as exc:
            raise PlatformError("search result is not valid JSON", kind="bad_payload", retryable=True) from exc
    if not isinstance(value, list):
        raise PlatformError("search result has an unexpected shape", kind="bad_payload", retryable=True)
    hits: list[SearchHit] = []
    for item in value:
        if not isinstance(item, dict):
            raise PlatformError("search hit is not an object", kind="bad_payload", retryable=True)
        meta = item.get("metadata")
        hits.append(
            SearchHit(
                page_content=str(item.get("page_content", "")),
                metadata=dict(meta) if isinstance(meta, dict) else {},
                score=_opt_float(item.get("score")) or 0.0,
            )
        )
    return hits


@dataclass(frozen=True)
class _Reply:
    status: int
    headers: httpx.Headers
    body: bytes

    def json(self) -> Any:
        try:
            return json.loads(self.body)
        except ValueError as exc:
            # The platform sometimes returns error text inside a 200: retry as a transport error.
            raise PlatformError(
                "response is not JSON", status=self.status, kind="bad_payload", retryable=True
            ) from exc

    def json_dict(self) -> dict[str, Any]:
        data = self.json()
        if not isinstance(data, dict):
            raise PlatformError("response is not a JSON object", status=self.status, kind="bad_payload", retryable=True)
        return data


# ------------------------------------------------------------------------ client


class PlatformClient:
    """Typed client for the platform endpoints the Questionnaire provider uses."""

    def __init__(
        self,
        base_url: str,
        auth: PlatformAuth,
        *,
        timeout: float = 30.0,
        long_timeout: float = 600.0,
        transport: httpx.BaseTransport | None = None,
        verify: bool = True,
        max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("base_url must be an http(s) URL")
        if timeout <= 0 or long_timeout <= 0:
            raise ValueError("timeouts must be positive")
        self._base = f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"
        self._auth = auth
        self._timeout = timeout
        self._long_timeout = long_timeout
        self._max_download = max_download_bytes
        self._max_upload = max_upload_bytes
        self._max_response = max_response_bytes
        self._http = httpx.Client(
            transport=transport, verify=verify, timeout=timeout, follow_redirects=False, trust_env=False
        )

    def __repr__(self) -> str:
        return f"PlatformClient(base_url={self._base!r})"

    def __enter__(self) -> "PlatformClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the HTTP connection pool."""
        self._http.close()

    # ---- plumbing

    def _url(self, *segments: Any) -> str:
        return self._base + API_PREFIX + "".join("/" + _seg(s) for s in segments)

    def _exchange(
        self,
        method: str,
        url: str,
        *,
        project_id: int,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        files: Mapping[str, Any] | None = None,
        timeout: float | None = None,
        max_bytes: int | None = None,
    ) -> _Reply:
        pid = _int_id(project_id, "project_id")
        headers = {**self._auth.headers(), "X-Project-Id": str(pid), "Accept": "application/json"}
        limit = self._max_response if max_bytes is None else max_bytes
        try:
            with self._http.stream(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
                files=files,
                timeout=self._timeout if timeout is None else timeout,
            ) as resp:
                ok = 200 <= resp.status_code < 300
                cap = limit if ok else _ERROR_BODY_LIMIT
                declared = resp.headers.get("content-length", "")
                if ok and declared.isdigit() and int(declared) > cap:
                    raise PlatformError(
                        f"response larger than {cap} bytes", status=resp.status_code, kind="response_too_large"
                    )
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    buf += chunk
                    if len(buf) > cap:
                        if ok:
                            raise PlatformError(
                                f"response larger than {cap} bytes", status=resp.status_code, kind="response_too_large"
                            )
                        break
                reply = _Reply(resp.status_code, resp.headers, bytes(buf))
        except httpx.TimeoutException as exc:
            raise PlatformTimeout(f"{type(exc).__name__} calling the platform") from exc
        except httpx.TransportError as exc:
            raise PlatformUnavailable(f"{type(exc).__name__} calling the platform") from exc
        if not 200 <= reply.status < 300:
            raise error_from_response(
                reply.status, reply.body, headers=reply.headers, redact=self._auth.secrets()
            )
        return reply

    # ---- toolkits

    def list_toolkits(
        self, project_id: int, *, application: bool | None = None, page: int = 1, page_size: int = 100
    ) -> ToolkitsPage:
        """GET elitea_core/tools/prompt_lib/<project_id> (``limit``/``offset`` from page)."""
        _int_id(page, "page")
        _int_id(page_size, "page_size")
        params: dict[str, Any] = {"limit": page_size, "offset": (page - 1) * page_size}
        if application is not None:
            params["application"] = _flag(application)
        data = self._exchange(
            "GET", self._url("elitea_core", "tools", "prompt_lib", project_id), project_id=project_id, params=params
        ).json_dict()
        rows = data.get("rows")
        if not isinstance(rows, list):
            raise PlatformError("toolkit list has no rows", kind="bad_payload", retryable=True)
        return ToolkitsPage(items=[r for r in rows if isinstance(r, dict)], total=_opt_int(data.get("total")) or 0)

    def create_toolkit(self, project_id: int, *, toolkit_type: str, name: str, settings: dict) -> dict:
        """POST elitea_core/tools/prompt_lib/<project_id>; returns the created toolkit."""
        body = {"type": toolkit_type, "name": name, "settings": settings}
        return self._exchange(
            "POST", self._url("elitea_core", "tools", "prompt_lib", project_id), project_id=project_id, json_body=body
        ).json_dict()

    def get_toolkit(self, project_id: int, toolkit_id: int, *, expand: bool = False) -> dict:
        """GET elitea_core/tool/prompt_lib/<project_id>/<toolkit_id>[?expand=true].

        ``expand`` resolves credential references (e.g. the pgvector connection string)
        and needs edit rights on the platform; ``index_data`` requires the expanded form.
        """
        _int_id(toolkit_id, "toolkit_id")
        params = {"expand": "true"} if expand else None
        try:
            return self._exchange(
                "GET", self._url("elitea_core", "tool", "prompt_lib", project_id, toolkit_id),
                project_id=project_id, params=params,
            ).json_dict()
        except PlatformError as exc:
            # The platform answers a missing toolkit with 400 "No such tool with id".
            if exc.status == 400 and "no such tool" in exc.detail.lower():
                raise NotFound(exc.detail, status=400) from exc
            raise

    def update_toolkit(self, project_id: int, toolkit_id: int, *, current: dict, settings: dict) -> dict:
        """PUT elitea_core/tool/prompt_lib/<project_id>/<toolkit_id>; returns the updated toolkit.

        The platform validates the body as a whole toolkit and overwrites ``meta``, so the PUT
        repeats the type, the author, the description and the meta of ``current`` (the row of
        ``get_toolkit``) and changes only ``settings``.
        """
        _int_id(toolkit_id, "toolkit_id")
        toolkit_type, author_id, name = current.get("type"), current.get("author_id"), current.get("name")
        if not toolkit_type or not name or not isinstance(author_id, int) or isinstance(author_id, bool):
            raise PlatformError("the toolkit row has no type, name or author", kind="bad_payload")
        body = {"type": toolkit_type, "name": name, "author_id": author_id, "description": current.get("description"),
                "meta": current.get("meta") or {}, "settings": settings}
        return self._exchange(
            "PUT", self._url("elitea_core", "tool", "prompt_lib", project_id, toolkit_id),
            project_id=project_id, json_body=body,
        ).json_dict()

    def delete_toolkit(self, project_id: int, toolkit_id: int) -> None:
        """DELETE elitea_core/tool/prompt_lib/<project_id>/<toolkit_id>."""
        _int_id(toolkit_id, "toolkit_id")
        self._exchange(
            "DELETE", self._url("elitea_core", "tool", "prompt_lib", project_id, toolkit_id), project_id=project_id
        )

    def list_configurations(self, project_id: int, *, type: str | None = None, include_shared: bool = True) -> list[dict]:
        """GET configurations/configurations/<project_id>?type=...&include_shared=...

        The project's rows come under ``items`` and the shared rows of the public project under
        ``shared.items`` (the platform caps each block, 20 by default, so both limits are sent).
        The result is the project rows, then the shared rows."""
        params: dict[str, Any] = {"include_shared": _flag(include_shared), "limit": 100, "shared_limit": 100}
        if type:
            params["type"] = type
        data = self._exchange(
            "GET", self._url("configurations", "configurations", project_id), project_id=project_id, params=params
        ).json_dict()
        items = data.get("items")
        if not isinstance(items, list):
            raise PlatformError("configuration list has no items", kind="bad_payload", retryable=True)
        shared = data.get("shared")
        shared_items = shared.get("items") if isinstance(shared, dict) else None
        rows = list(items) + (shared_items if isinstance(shared_items, list) else [])
        return [i for i in rows if isinstance(i, dict)]

    def default_embedding_model(self, project_id: int) -> str | None:
        """Name of the project's default embedding model (``configurations/models?section=embedding``)."""
        data = self._exchange(
            "GET", self._url("configurations", "models", project_id), project_id=project_id,
            params={"include_shared": "true", "section": "embedding"},
        ).json_dict()
        name = data.get("default_model_name")
        if isinstance(name, str) and name:
            return name
        items = data.get("items")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("default") and isinstance(item.get("name"), str):
                    return item["name"]
        # No default chosen by the project: never pick one silently (it decides cost and the index).
        return None

    def test_toolkit_tool(
        self,
        project_id: int,
        *,
        toolkit_config: dict,
        tool_name: str,
        tool_params: dict,
        await_response: bool = False,
        llm_model: str | None = None,
        llm_settings: dict | None = None,
        mcp_tokens: dict | None = None,
    ) -> ToolInvocation:
        """POST elitea_core/test_toolkit_tool/prompt_lib/<project_id>?await_response=...

        Async: ``{"task_id"}``. Sync: ``{"result": {"success", "result", "error", ...}}``.
        A failed tool is returned (``success=False``), not raised; HTTP errors are raised.
        ``mcp_tokens`` are the caller's browser OAuth tokens for this one call; they are never kept here.
        """
        body: dict[str, Any] = {"toolkit_config": toolkit_config, "tool_name": tool_name, "tool_params": tool_params}
        if mcp_tokens:
            body["mcp_tokens"] = mcp_tokens
        if llm_model is not None:
            body["llm_model"] = llm_model
        if llm_settings is not None:
            body["llm_settings"] = llm_settings
        params: dict[str, Any] = {"await_response": _flag(await_response)}
        if await_response:
            # The platform waits this long for the worker (default 300 s) before answering 400 "Timeout".
            params["timeout"] = max(1, int(self._long_timeout * 0.9))
        data = self._exchange(
            "POST",
            self._url("elitea_core", "test_toolkit_tool", "prompt_lib", project_id),
            project_id=project_id,
            params=params,
            json_body=body,
            timeout=self._long_timeout if await_response else self._timeout,
        ).json_dict()
        task_id = data.get("task_id")
        inner = data.get("result")
        if isinstance(inner, dict):
            error = inner.get("error")
            return ToolInvocation(
                task_id=str(task_id) if task_id is not None else None,
                success=inner.get("success") if isinstance(inner.get("success"), bool) else None,
                result=inner.get("result"),
                error=str(error) if error else None,
                execution_time_seconds=_opt_float(inner.get("execution_time_seconds")),
                requires_authorization=bool(inner.get("requires_authorization", False)),
                raw=data,
            )
        if "result" in data:
            return ToolInvocation(task_id=str(task_id) if task_id is not None else None, result=inner, raw=data)
        if task_id is None:
            raise PlatformError("test_toolkit_tool answered without result or task_id", kind="bad_payload", retryable=True)
        return ToolInvocation(task_id=str(task_id), raw=data)

    # ---- index

    def index_meta(self, project_id: int, toolkit_id: int, *, index_name: str | None = None) -> IndexMeta:
        """GET elitea_core/index_meta/prompt_lib/<project_id>/<toolkit_id>.

        The platform returns a list of index rows; the one named ``index_name`` is used, or
        the newest. ``state="not_found"`` when there is none yet.
        """
        _int_id(toolkit_id, "toolkit_id")
        reply = self._exchange(
            "GET", self._url("elitea_core", "index_meta", "prompt_lib", project_id, toolkit_id), project_id=project_id
        )
        return parse_index_meta_rows(reply.json(), index_name)

    def list_index_metas(self, project_id: int, toolkit_id: int) -> list[IndexMeta]:
        """Every index row of a toolkit (the same route as ``index_meta``), newest first."""
        _int_id(toolkit_id, "toolkit_id")
        reply = self._exchange(
            "GET", self._url("elitea_core", "index_meta", "prompt_lib", project_id, toolkit_id), project_id=project_id
        )
        return [_index_meta_of(row) for row in _index_meta_rows(reply.json())]

    def wait_for_index(
        self,
        project_id: int,
        toolkit_id: int,
        *,
        index_name: str | None = None,
        poll_seconds: float = 5.0,
        timeout_seconds: float = 3600.0,
        sleep: Callable[[float], None] = time.sleep,
        deadline_clock: Callable[[], float] = time.monotonic,
    ) -> IndexMeta:
        """Poll ``index_meta`` until completed, failed, cancelled or partly_indexed."""
        return wait_for_terminal(
            lambda: self.index_meta(project_id, toolkit_id, index_name=index_name),
            poll_seconds=poll_seconds,
            timeout_seconds=timeout_seconds,
            sleep=sleep,
            deadline_clock=deadline_clock,
        )

    def search_index(
        self,
        project_id: int,
        *,
        toolkit_config: dict,
        query: str,
        index_name: str,
        filter: dict | None = None,
        search_top: int = 10,
        cut_off: float | None = None,
        full_text_search: dict | None = None,
        extended: bool = False,
    ) -> list[SearchHit]:
        """Run ``search_index`` (``stepback_search_index`` when ``extended``) synchronously."""
        params: dict[str, Any] = {"query": query, "index_name": index_name, "search_top": search_top}
        if filter:
            params["filter"] = filter
        if cut_off is not None:
            params["cut_off"] = cut_off
        if full_text_search:
            params["full_text_search"] = full_text_search
        inv = self.test_toolkit_tool(
            project_id,
            toolkit_config=toolkit_config,
            tool_name="stepback_search_index" if extended else "search_index",
            tool_params=params,
            await_response=True,
        )
        if inv.requires_authorization:
            raise PlatformError(inv.error or "toolkit needs authorization", kind="requires_authorization")
        if inv.success is False:
            raise classify_tool_error(inv.error or "search failed")
        return parse_search_result(inv.result)

    # ---- artifacts

    def list_buckets(self, project_id: int) -> list[dict]:
        """GET artifacts/buckets/default/<project_id> (``rows``)."""
        data = self._exchange("GET", self._url("artifacts", "buckets", "default", project_id), project_id=project_id)
        return self._rows(data.json_dict())

    def create_bucket(
        self,
        project_id: int,
        name: str,
        *,
        expiration_measure: str | None = None,
        expiration_value: int | None = None,
    ) -> dict:
        """POST artifacts/buckets/default/<project_id>.

        Without expiration the platform applies one year. The name is normalised as the
        platform does (see ``normalize_bucket_name``).
        """
        body: dict[str, Any] = {"name": normalize_bucket_name(name)}
        if (expiration_measure is None) != (expiration_value is None):
            raise ValueError("expiration_measure and expiration_value go together")
        if expiration_measure is not None:
            if expiration_measure not in _EXPIRATION_MEASURES:
                raise ValueError("expiration_measure must be days, weeks, months or years")
            body["expiration_measure"] = expiration_measure
            body["expiration_value"] = _int_id(expiration_value, "expiration_value")
        return self._exchange(
            "POST", self._url("artifacts", "buckets", "default", project_id), project_id=project_id, json_body=body
        ).json_dict()

    def ensure_bucket(self, project_id: int, name: str) -> str:
        """Create the bucket if it is missing; returns the normalised bucket name."""
        bucket = normalize_bucket_name(name)
        if any(row.get("name") == bucket for row in self.list_buckets(project_id)):
            return bucket
        try:
            self.create_bucket(project_id, bucket)
        except PlatformError as exc:
            if exc.status == 400 and "already exists" in exc.detail:
                return bucket
            raise
        return bucket

    def list_artifacts(self, project_id: int, bucket: str) -> list[dict]:
        """GET artifacts/artifacts/default/<project_id>/<bucket> (``rows``)."""
        data = self._exchange(
            "GET", self._url("artifacts", "artifacts", "default", project_id, bucket), project_id=project_id
        )
        return self._rows(data.json_dict())

    def upload_artifact(
        self,
        project_id: int,
        bucket: str,
        filename: str,
        data: bytes | IO[bytes],
        content_type: str = "application/octet-stream",
        *,
        overwrite: bool = True,
    ) -> dict:
        """POST artifacts/artifacts/default/<project_id>/<bucket>, multipart field ``file``.

        Refuses data above ``max_upload_bytes`` (platform default 150 MB, answers 413).
        """
        _file_name(filename)
        size = _data_size(data)
        if size is not None and size > self._max_upload:
            raise PlatformError(
                f"file is {size} bytes, the limit is {self._max_upload}", kind="payload_too_large", status=413
            )
        return self._exchange(
            "POST",
            self._url("artifacts", "artifacts", "default", project_id, bucket),
            project_id=project_id,
            params={"overwrite": _flag(overwrite)},
            files={"file": (filename, data, content_type)},
            timeout=self._long_timeout,
        ).json_dict()

    def download_artifact(self, project_id: int, bucket: str, filename: str) -> bytes:
        """GET artifacts/artifact/default/<project_id>/<bucket>/<filename>, bounded by ``max_download_bytes``."""
        _file_name(filename)
        try:
            reply = self._exchange(
                "GET",
                self._url("artifacts", "artifact", "default", project_id, bucket, filename),
                project_id=project_id,
                timeout=self._long_timeout,
                max_bytes=self._max_download,
            )
        except PlatformError as exc:
            # The platform answers a missing file with 400 "File was not found".
            if exc.status == 400 and "not found" in exc.detail.lower():
                raise NotFound(exc.detail, status=400) from exc
            raise
        return reply.body

    def delete_artifact(self, project_id: int, bucket: str, filename: str) -> None:
        """DELETE artifacts/artifact/default/<project_id>/<bucket>?filename=...

        The platform URL-decodes ``filename`` a second time after Flask, so the value is
        percent-encoded once here before httpx encodes the query.
        """
        _file_name(filename)
        self._exchange(
            "DELETE",
            self._url("artifacts", "artifact", "default", project_id, bucket),
            project_id=project_id,
            params={"filename": quote(filename, safe="")},
        )

    @staticmethod
    def _rows(data: dict[str, Any]) -> list[dict]:
        rows = data.get("rows")
        if not isinstance(rows, list):
            raise PlatformError("response has no rows", kind="bad_payload", retryable=True)
        return [r for r in rows if isinstance(r, dict)]

    # ---- budget and models

    def project_budget(self, project_id: int) -> ProjectBudget:
        """GET elitea_core/project_budget/prompt_lib/<project_id>/budget."""
        raw = self._exchange(
            "GET",
            self._url("elitea_core", "project_budget", "prompt_lib", project_id, "budget"),
            project_id=project_id,
        ).json_dict()
        return ProjectBudget(
            monthly_limit=_opt_float(raw.get("monthly_limit")),
            effective_limit=_opt_float(raw.get("effective_limit")),
            limit_source=str(raw.get("limit_source", "unlimited")),
            spent=_opt_float(raw.get("spend")) or 0.0,
            raw=raw,
        )

    def default_llm_model(self, project_id: int) -> str | None:
        """Name of the project's default chat model (``configurations/models?section=llm``)."""
        data = self._exchange(
            "GET", self._url("configurations", "models", project_id), project_id=project_id,
            params={"include_shared": "true", "section": "llm"},
        ).json_dict()
        name = data.get("default_model_name")
        if isinstance(name, str) and name:
            return name
        items = data.get("items")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("default") and isinstance(item.get("name"), str):
                    return item["name"]
        return None

    def list_models(self, project_id: int, *, include_shared: bool = True, section: str = "llm") -> list[dict]:
        """GET configurations/models/<project_id>?include_shared=...&section=... (``items``)."""
        data = self._exchange(
            "GET",
            self._url("configurations", "models", project_id),
            project_id=project_id,
            params={"include_shared": _flag(include_shared), "section": section},
        ).json_dict()
        items = data.get("items")
        if not isinstance(items, list):
            raise PlatformError("model list has no items", kind="bad_payload", retryable=True)
        return [i for i in items if isinstance(i, dict)]
