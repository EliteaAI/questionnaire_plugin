"""PlatformClient against httpx.MockTransport: paths, headers, errors, bounds."""

from __future__ import annotations

import io
import json

import httpx
import pytest

from plugins.questionnaire_plugin.core.platform.client import (
    IndexMeta,
    PlatformAuth,
    PlatformClient,
    SearchHit,
    normalize_bucket_name,
    parse_search_result,
)
from plugins.questionnaire_plugin.core.platform.errors import (
    BudgetExceeded,
    CredentialExpired,
    GovernanceRefused,
    NotFound,
    PlatformError,
    PlatformTimeout,
    PlatformUnavailable,
    RateLimited,
)

BASE = "https://platform.test"
TOKEN = "tok-SECRET-123456"
COOKIE = "cookie-SECRET-654321"


class Recorder:
    """Transport handler that records requests and answers from a queue."""

    def __init__(self, *responses: httpx.Response | Exception):
        self.requests: list[httpx.Request] = []
        self._responses = list(responses)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        if isinstance(item, Exception):
            raise item
        return item


def make(*responses, auth: PlatformAuth | None = None, **kw) -> tuple[PlatformClient, Recorder]:
    rec = Recorder(*responses)
    client = PlatformClient(
        BASE, auth or PlatformAuth(token=TOKEN), transport=httpx.MockTransport(rec), **kw
    )
    return client, rec


def ok(payload) -> httpx.Response:
    return httpx.Response(200, json=payload)


# ---------------------------------------------------------------- auth and headers


def test_bearer_and_project_header():
    client, rec = make(ok({"rows": [], "total": 0}))
    client.list_toolkits(7)
    req = rec.requests[0]
    assert req.headers["Authorization"] == f"Bearer {TOKEN}"
    assert req.headers["X-Project-Id"] == "7"
    assert "cookie" not in req.headers


def test_session_cookie_variant():
    client, rec = make(ok({"rows": [], "total": 0}), auth=PlatformAuth(session_cookie=COOKIE))
    client.list_toolkits(7)
    req = rec.requests[0]
    assert req.headers["Cookie"] == f"session={COOKIE}"
    assert "authorization" not in req.headers
    assert req.headers["X-Project-Id"] == "7"


def test_auth_needs_exactly_one_credential_and_hides_values():
    with pytest.raises(ValueError):
        PlatformAuth()
    with pytest.raises(ValueError):
        PlatformAuth(token="a", session_cookie="b")
    with pytest.raises(ValueError):
        PlatformAuth(token="bad\r\nX-Evil: 1")
    auth = PlatformAuth(token=TOKEN)
    assert TOKEN not in repr(auth)
    client, _ = make(ok({}))
    assert TOKEN not in repr(client)


def test_project_id_must_be_a_positive_int():
    client, rec = make(ok({"rows": [], "total": 0}))
    for bad in ("7", 0, -1, True, 1.5):
        with pytest.raises(ValueError):
            client.list_toolkits(bad)  # type: ignore[arg-type]
    assert rec.requests == []


# ------------------------------------------------------------------------ toolkits


def test_list_toolkits_path_and_query():
    client, rec = make(ok({"rows": [{"id": 1}, {"id": 2}], "total": 5, "indexes_total": None}))
    page = client.list_toolkits(7, application=True, page=3, page_size=50)
    req = rec.requests[0]
    assert req.method == "GET"
    assert req.url.path == "/api/v2/elitea_core/tools/prompt_lib/7"
    assert dict(req.url.params) == {"limit": "50", "offset": "100", "application": "true"}
    assert page.items == [{"id": 1}, {"id": 2}] and page.total == 5


def test_list_toolkits_omits_application_when_none():
    client, rec = make(ok({"rows": [], "total": 0}))
    client.list_toolkits(7)
    assert "application" not in rec.requests[0].url.params


def test_create_and_get_toolkit():
    client, rec = make(httpx.Response(201, json={"id": 11, "name": "kit"}), ok({"id": 11}))
    created = client.create_toolkit(7, toolkit_type="questionnaire", name="kit", settings={"a": 1})
    assert created["id"] == 11
    post = rec.requests[0]
    assert post.method == "POST" and post.url.path == "/api/v2/elitea_core/tools/prompt_lib/7"
    assert json.loads(post.content) == {"type": "questionnaire", "name": "kit", "settings": {"a": 1}}
    client.get_toolkit(7, 11)
    assert rec.requests[1].url.path == "/api/v2/elitea_core/tool/prompt_lib/7/11"
    with pytest.raises(ValueError):
        client.get_toolkit(7, "1/../2")  # type: ignore[arg-type]


CURRENT_TOOLKIT = {"id": 11, "type": "sharepoint", "name": "kit", "author_id": 5, "description": "d",
                   "meta": {"mcp": False}, "settings": {"old": 1}}


def test_update_toolkit_puts_the_whole_toolkit_with_new_settings():
    client, rec = make(ok({"id": 11, "name": "kit"}))
    client.update_toolkit(7, 11, current=CURRENT_TOOLKIT, settings={"site_url": "https://x.sharepoint.com"})
    put = rec.requests[0]
    assert put.method == "PUT" and put.url.path == "/api/v2/elitea_core/tool/prompt_lib/7/11"
    assert json.loads(put.content) == {"type": "sharepoint", "name": "kit", "author_id": 5, "description": "d",
                                       "meta": {"mcp": False}, "settings": {"site_url": "https://x.sharepoint.com"}}
    with pytest.raises(ValueError):
        client.update_toolkit(7, "1/../2", current=CURRENT_TOOLKIT, settings={})  # type: ignore[arg-type]


@pytest.mark.parametrize("missing", ["type", "name", "author_id"])
def test_update_toolkit_refuses_a_row_without_what_the_platform_requires(missing):
    client, rec = make(ok({"id": 11}))
    current = {k: v for k, v in CURRENT_TOOLKIT.items() if k != missing}
    with pytest.raises(PlatformError, match="no type"):
        client.update_toolkit(7, 11, current=current, settings={})
    assert rec.requests == []


def test_list_configurations_returns_project_then_shared_rows():
    payload = {"items": [{"elitea_title": "own", "shared": False}], "total": 1,
               "shared": {"items": [{"elitea_title": "team", "shared": True}], "total": 1}}
    client, rec = make(ok(payload))
    rows = client.list_configurations(7, type="sharepoint", include_shared=True)
    assert [r["elitea_title"] for r in rows] == ["own", "team"]
    params = dict(rec.requests[0].url.params)
    assert params["type"] == "sharepoint" and params["limit"] == "100" and params["shared_limit"] == "100"
    assert params["include_shared"] == "true"


def test_list_configurations_without_shared_block_returns_project_rows():
    client, _ = make(ok({"items": [{"elitea_title": "own"}]}))
    assert client.list_configurations(7, type="sharepoint", include_shared=False) == [{"elitea_title": "own"}]


# ------------------------------------------------------------- test_toolkit_tool


def test_test_toolkit_tool_async_returns_task_id():
    client, rec = make(ok({"task_id": "abc-1"}))
    inv = client.test_toolkit_tool(7, toolkit_config={"type": "t"}, tool_name="index_data", tool_params={"x": 1})
    req = rec.requests[0]
    assert req.url.path == "/api/v2/elitea_core/test_toolkit_tool/prompt_lib/7"
    assert req.url.params["await_response"] == "false"
    assert "timeout" not in req.url.params
    assert json.loads(req.content) == {"toolkit_config": {"type": "t"}, "tool_name": "index_data", "tool_params": {"x": 1}}
    assert inv.task_id == "abc-1" and inv.success is None


def test_test_toolkit_tool_sync_parses_worker_result_and_llm_fields():
    payload = {"result": {"success": True, "result": [1, 2], "execution_time_seconds": 1.5, "tool_name": "x"}}
    client, rec = make(ok(payload), long_timeout=100.0)
    inv = client.test_toolkit_tool(
        7, toolkit_config={}, tool_name="x", tool_params={}, await_response=True,
        llm_model="m", llm_settings={"temperature": 0},
    )
    req = rec.requests[0]
    assert req.url.params["await_response"] == "true" and req.url.params["timeout"] == "90"
    body = json.loads(req.content)
    assert body["llm_model"] == "m" and body["llm_settings"] == {"temperature": 0}
    assert inv.success is True and inv.result == [1, 2] and inv.execution_time_seconds == 1.5


def test_test_toolkit_tool_sends_mcp_tokens_only_when_given():
    tokens = {"u1:https://login.microsoftonline.com/t/v2.0": {"access_token": "tok"}}
    client, rec = make(ok({"result": {"success": True, "result": []}}), ok({"result": {"success": True, "result": []}}))
    client.test_toolkit_tool(7, toolkit_config={}, tool_name="x", tool_params={}, await_response=True, mcp_tokens=tokens)
    client.test_toolkit_tool(7, toolkit_config={}, tool_name="x", tool_params={}, await_response=True)
    assert json.loads(rec.requests[0].content)["mcp_tokens"] == tokens
    assert "mcp_tokens" not in json.loads(rec.requests[1].content)


def test_failed_tool_is_returned_not_raised():
    client, _ = make(ok({"result": {"success": False, "error": "boom"}}))
    inv = client.test_toolkit_tool(7, toolkit_config={}, tool_name="x", tool_params={}, await_response=True)
    assert inv.success is False and inv.error == "boom"


def test_sync_call_uses_long_timeout_async_uses_default():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return ok({"task_id": "t"} if request.url.params["await_response"] == "false" else {"result": {"success": True}})

    client = PlatformClient(BASE, PlatformAuth(token=TOKEN), transport=httpx.MockTransport(handler), timeout=5.0, long_timeout=77.0)
    client.test_toolkit_tool(7, toolkit_config={}, tool_name="x", tool_params={})
    client.test_toolkit_tool(7, toolkit_config={}, tool_name="x", tool_params={}, await_response=True)
    assert seen[0]["read"] == 5.0 and seen[1]["read"] == 77.0


def test_governance_refusal_403_with_code():
    client, _ = make(httpx.Response(403, json={"code": "TOOLKIT_NOT_ALLOWED", "message": "no"}))
    with pytest.raises(GovernanceRefused) as exc:
        client.test_toolkit_tool(7, toolkit_config={}, tool_name="x", tool_params={})
    assert exc.value.code == "TOOLKIT_NOT_ALLOWED" and not exc.value.retryable


# ------------------------------------------------------------------------- index


def _rows(*states, collection="idx"):
    return [{"id": f"r{i}", "metadata": {"state": s, "collection": collection, "indexed": i, "total": 10,
                                         "indexed_chunks": 4, "report": {"k": 1}}, "stale": False}
            for i, s in enumerate(states)]


def test_index_meta_parses_first_row_and_picks_by_name():
    rows = _rows("in_progress") + _rows("completed", collection="other")
    client, rec = make(ok(rows), ok(rows))
    meta = client.index_meta(7, 11)
    assert rec.requests[0].url.path == "/api/v2/elitea_core/index_meta/prompt_lib/7/11"
    assert meta == IndexMeta(state="in_progress", indexed=0, total=10, indexed_chunks=4, report={"k": 1},
                             index_name="idx", meta_id="r0", stale=False, raw=meta.raw)
    assert client.index_meta(7, 11, index_name="other").state == "completed"


def test_index_meta_empty_list_is_not_found():
    client, _ = make(ok([]))
    assert client.index_meta(7, 11).state == "not_found"


def test_list_index_metas_returns_every_index_row():
    rows = _rows("completed", collection="docs") + _rows("in_progress", collection="other")
    client, rec = make(ok(rows), ok([]))
    metas = client.list_index_metas(7, 11)
    assert rec.requests[0].url.path == "/api/v2/elitea_core/index_meta/prompt_lib/7/11"
    assert [(m.index_name, m.state, m.indexed) for m in metas] == [("docs", "completed", 0), ("other", "in_progress", 0)]
    assert client.list_index_metas(7, 11) == []


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_wait_for_index_polls_until_terminal():
    clock = Clock()
    client, rec = make(ok([]), ok(_rows("in_progress")), ok(_rows("partly_indexed")))
    meta = client.wait_for_index(7, 11, poll_seconds=5, timeout_seconds=100, sleep=clock.sleep, deadline_clock=clock)
    assert meta.state == "partly_indexed" and len(rec.requests) == 3
    assert clock.sleeps == [5, 5]


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled", "partly_indexed"])
def test_wait_for_index_terminal_states(state):
    clock = Clock()
    client, rec = make(ok(_rows(state)))
    assert client.wait_for_index(7, 11, sleep=clock.sleep, deadline_clock=clock).state == state
    assert clock.sleeps == []


def test_wait_for_index_times_out():
    clock = Clock()
    client, rec = make(ok(_rows("in_progress")))
    with pytest.raises(PlatformTimeout):
        client.wait_for_index(7, 11, poll_seconds=10, timeout_seconds=25, sleep=clock.sleep, deadline_clock=clock)
    assert clock.sleeps == [10, 10, 5]
    assert len(rec.requests) == 4


def test_wait_for_index_tolerates_transient_errors_but_not_forever():
    clock = Clock()
    client, rec = make(httpx.Response(503, text="busy"), ok(_rows("completed")))
    assert client.wait_for_index(7, 11, sleep=clock.sleep, deadline_clock=clock).state == "completed"
    client, rec = make(httpx.Response(503, text="busy"))
    with pytest.raises(PlatformUnavailable):
        client.wait_for_index(7, 11, sleep=clock.sleep, deadline_clock=clock)
    assert len(rec.requests) == 4  # first try plus three tolerated errors
    client, rec = make(httpx.Response(401, text="no"))
    with pytest.raises(CredentialExpired):
        client.wait_for_index(7, 11, sleep=clock.sleep, deadline_clock=clock)
    assert len(rec.requests) == 1


# ------------------------------------------------------------------------ search


def _search_client(result):
    return make(ok({"result": {"success": True, "result": result}}))


def test_search_index_list_result_and_request_shape():
    hits = [{"page_content": "a", "metadata": {"source": "s"}, "score": 0.9}, {"page_content": "b", "metadata": None, "score": 0.5}]
    client, rec = _search_client(hits)
    out = client.search_index(
        7, toolkit_config={"type": "t"}, query="q", index_name="idx", filter={"k": "v"},
        search_top=3, cut_off=0.2, full_text_search={"enabled": True},
    )
    assert out == [SearchHit("a", {"source": "s"}, 0.9), SearchHit("b", {}, 0.5)]
    req = rec.requests[0]
    assert req.url.params["await_response"] == "true"
    body = json.loads(req.content)
    assert body["tool_name"] == "search_index"
    assert body["tool_params"] == {
        "query": "q", "index_name": "idx", "search_top": 3, "filter": {"k": "v"},
        "cut_off": 0.2, "full_text_search": {"enabled": True},
    }


def test_search_index_string_when_empty_is_an_empty_list():
    client, _ = _search_client("No documents found by query 'q' and filter '{}'")
    assert client.search_index(7, toolkit_config={}, query="q", index_name="i") == []


def test_search_index_unknown_index_raises_not_found():
    client, _ = _search_client("Index 'zz' not found. Available indexes: []")
    with pytest.raises(NotFound):
        client.search_index(7, toolkit_config={}, query="q", index_name="zz")


def test_extended_search_uses_stepback_and_parses_its_string_form():
    text = "Found 1 documents matching the query\n" + json.dumps([{"page_content": "x", "metadata": {}, "score": 0.7}])
    client, rec = _search_client(text)
    out = client.search_index(7, toolkit_config={}, query="q", index_name="i", extended=True)
    assert json.loads(rec.requests[0].content)["tool_name"] == "stepback_search_index"
    assert out == [SearchHit("x", {}, 0.7)]
    assert parse_search_result("No documents found matching the query.") == []
    assert parse_search_result(None) == []


def test_search_tool_failure_raises():
    client, _ = make(ok({"result": {"success": False, "error": "model down"}}))
    with pytest.raises(PlatformError) as exc:
        client.search_index(7, toolkit_config={}, query="q", index_name="i")
    assert exc.value.kind == "tool_failed" and "model down" in exc.value.detail


def test_search_bad_shape_is_bad_payload():
    with pytest.raises(PlatformError) as exc:
        parse_search_result({"unexpected": 1})
    assert exc.value.kind == "bad_payload" and exc.value.retryable


# --------------------------------------------------------------------- artifacts


def test_buckets_list_create_ensure():
    client, rec = make(
        ok({"total": 1, "rows": [{"name": "inputs"}]}),
        ok({"total": 1, "rows": [{"name": "inputs"}]}),
        ok({"message": "Created", "name": "my-bucket"}),
    )
    assert client.list_buckets(7) == [{"name": "inputs"}]
    assert rec.requests[0].url.path == "/api/v2/artifacts/buckets/default/7"
    assert client.ensure_bucket(7, "My_Bucket") == "mybucket"
    create = rec.requests[2]
    assert create.method == "POST" and create.url.path == "/api/v2/artifacts/buckets/default/7"
    assert json.loads(create.content) == {"name": "mybucket"}


def test_ensure_bucket_skips_existing_and_survives_a_create_race():
    client, rec = make(ok({"rows": [{"name": "inputs"}]}))
    assert client.ensure_bucket(7, "inputs") == "inputs"
    assert len(rec.requests) == 1
    client, rec = make(
        ok({"rows": []}),
        httpx.Response(400, json={"message": "Bucket with name inputs already exists"}),
    )
    assert client.ensure_bucket(7, "inputs") == "inputs"


def test_create_bucket_body_and_validation():
    client, rec = make(ok({"message": "Created"}))
    client.create_bucket(7, "reports", expiration_measure="months", expiration_value=6)
    assert json.loads(rec.requests[0].content) == {"name": "reports", "expiration_measure": "months", "expiration_value": 6}
    for bad in ("1abc", "a.b", "a/b", ""):
        with pytest.raises(ValueError):
            client.create_bucket(7, bad)
    with pytest.raises(ValueError):
        client.create_bucket(7, "ok", expiration_measure="fortnights", expiration_value=1)
    with pytest.raises(ValueError):
        client.create_bucket(7, "ok", expiration_measure="days")
    assert normalize_bucket_name("My Bucket_1") == "mybucket1"


def test_list_upload_artifacts():
    client, rec = make(
        ok({"retention_policy": None, "total": 1, "rows": [{"name": "a.csv"}]}),
        ok({"ok": True, "filename": "a.csv", "size": 3, "filepath": "b/a.csv"}),
    )
    assert client.list_artifacts(7, "b") == [{"name": "a.csv"}]
    assert rec.requests[0].url.path == "/api/v2/artifacts/artifacts/default/7/b"
    out = client.upload_artifact(7, "b", "a.csv", b"1,2", "text/csv")
    req = rec.requests[1]
    assert out["size"] == 3
    assert req.method == "POST" and req.url.path == "/api/v2/artifacts/artifacts/default/7/b"
    assert req.url.params["overwrite"] == "true"
    assert req.headers["content-type"].startswith("multipart/form-data")
    assert b'name="file"; filename="a.csv"' in req.content and b"text/csv" in req.content and b"1,2" in req.content
    client.upload_artifact(7, "b", "x.bin", io.BytesIO(b"zz"), overwrite=False)
    assert rec.requests[2].url.params["overwrite"] == "false"


def test_upload_limit_is_checked_before_sending():
    client, rec = make(ok({}), max_upload_bytes=10)
    with pytest.raises(PlatformError) as exc:
        client.upload_artifact(7, "b", "big", b"x" * 11)
    assert exc.value.kind == "payload_too_large" and exc.value.status == 413
    with pytest.raises(PlatformError):
        client.upload_artifact(7, "b", "big", io.BytesIO(b"x" * 11))
    assert rec.requests == []


def test_download_encodes_each_name_as_one_segment():
    client, rec = make(httpx.Response(200, content=b"data"))
    assert client.download_artifact(7, "b", "dir/a b#?.csv") == b"data"
    req = rec.requests[0]
    assert req.url.raw_path.decode() == "/api/v2/artifacts/artifact/default/7/b/dir%2Fa%20b%23%3F.csv"


def test_download_size_bound_by_content_length_and_by_stream():
    client, _ = make(httpx.Response(200, content=b"x" * 11), max_download_bytes=10)
    with pytest.raises(PlatformError) as exc:
        client.download_artifact(7, "b", "f")
    assert exc.value.kind == "response_too_large"

    def chunks():
        for _ in range(4):
            yield b"xxx"

    client, _ = make(httpx.Response(200, content=chunks()), max_download_bytes=10)
    with pytest.raises(PlatformError) as exc:
        client.download_artifact(7, "b", "f")
    assert exc.value.kind == "response_too_large"

    client, _ = make(httpx.Response(200, content=b"x" * 10), max_download_bytes=10)
    assert client.download_artifact(7, "b", "f") == b"x" * 10


def test_download_missing_file_maps_the_platforms_400_to_not_found():
    client, _ = make(httpx.Response(400, json={"error": "File was not found"}))
    with pytest.raises(NotFound):
        client.download_artifact(7, "b", "f")


def test_delete_artifact_double_encodes_the_filename_query():
    client, rec = make(ok({"message": "Deleted"}))
    client.delete_artifact(7, "b", "50%.csv")
    req = rec.requests[0]
    assert req.method == "DELETE" and req.url.path == "/api/v2/artifacts/artifact/default/7/b"
    # httpx sends %2550%25.csv; Flask decodes once to "50%25.csv"; the platform unquotes to "50%.csv"
    assert req.url.params["filename"] == "50%25.csv"


@pytest.mark.parametrize("name", ["", "a/../b", "..", "a\\b", "a\x00b", "a\nb"])
def test_bad_file_names_are_refused(name):
    client, rec = make(ok({}))
    with pytest.raises(ValueError):
        client.download_artifact(7, "b", name)
    assert rec.requests == []


# ----------------------------------------------------------------- budget, models


def test_project_budget_path_and_fields():
    raw = {"monthly_limit": 100, "effective_limit": 80, "limit_source": "explicit", "spend": 12.5, "enabled": True}
    client, rec = make(ok(raw))
    budget = client.project_budget(7)
    assert rec.requests[0].url.path == "/api/v2/elitea_core/project_budget/prompt_lib/7/budget"
    assert (budget.monthly_limit, budget.effective_limit, budget.limit_source, budget.spent) == (100.0, 80.0, "explicit", 12.5)
    assert budget.raw == raw


def test_project_budget_unlimited_has_none_limits():
    client, _ = make(ok({"monthly_limit": None, "effective_limit": None, "limit_source": "unlimited", "spend": 0}))
    budget = client.project_budget(7)
    assert budget.monthly_limit is None and budget.effective_limit is None and budget.spent == 0.0


def test_list_models_path_and_items():
    client, rec = make(ok({"total": 1, "items": [{"name": "gpt"}], "default_model_name": "gpt"}))
    assert client.list_models(7) == [{"name": "gpt"}]
    req = rec.requests[0]
    assert req.url.path == "/api/v2/configurations/models/7"
    assert req.url.params["include_shared"] == "true" and req.url.params["section"] == "llm"
    client.list_models(7, include_shared=False)
    assert rec.requests[1].url.params["include_shared"] == "false"


# ------------------------------------------------------------------ error mapping


def test_error_mapping_table():
    cases = [
        (401, {"error": "x"}, CredentialExpired, False),
        (403, {"error": "x"}, CredentialExpired, False),
        (404, {"error": "x"}, NotFound, False),
        (429, {"error": "slow"}, RateLimited, True),
        (500, {"error": "x"}, PlatformUnavailable, True),
        (503, {"error": "temporarily_unavailable", "retry_after": 5}, PlatformUnavailable, True),
        (400, {"error": "x"}, PlatformError, False),
    ]
    for status, body, cls, retryable in cases:
        client, _ = make(httpx.Response(status, json=body))
        with pytest.raises(cls) as exc:
            client.get_toolkit(7, 1)
        assert exc.value.status == status and exc.value.retryable is retryable, status
        assert type(exc.value) is cls


def test_budget_exceeded_exposes_code():
    body = {"error": {"message": "budget reached", "type": "budget_exceeded", "code": "project_budget_exceeded"}}
    client, _ = make(httpx.Response(429, json=body))
    with pytest.raises(BudgetExceeded) as exc:
        client.get_toolkit(7, 1)
    assert exc.value.code == "project_budget_exceeded" and not exc.value.retryable
    assert exc.value.detail == "budget reached" and exc.value.status == 429


def test_rate_limited_reads_retry_after_header():
    client, _ = make(httpx.Response(429, json={"error": "slow"}, headers={"Retry-After": "7"}))
    with pytest.raises(RateLimited) as exc:
        client.get_toolkit(7, 1)
    assert exc.value.retry_after == 7.0


def test_redirect_to_login_is_credential_expired():
    client, _ = make(httpx.Response(302, headers={"Location": "/access_denied"}))
    with pytest.raises(CredentialExpired) as exc:
        client.get_toolkit(7, 1)
    assert exc.value.kind == "redirected" and exc.value.status == 302


def test_detail_is_truncated_and_scrubbed_of_secrets():
    client, _ = make(httpx.Response(500, text=f"boom {TOKEN} " + "y" * 2000))
    with pytest.raises(PlatformUnavailable) as exc:
        client.get_toolkit(7, 1)
    assert len(exc.value.detail) == 500
    assert TOKEN not in exc.value.detail and TOKEN not in str(exc.value)
    assert "[redacted]" in exc.value.detail


def test_non_json_2xx_is_a_retryable_bad_payload():
    client, _ = make(httpx.Response(200, text="Internal error occurred"))
    with pytest.raises(PlatformError) as exc:
        client.get_toolkit(7, 1)
    assert exc.value.kind == "bad_payload" and exc.value.retryable and exc.value.status == 200
    client, _ = make(httpx.Response(200, json=[1, 2]))
    with pytest.raises(PlatformError) as exc:
        client.get_toolkit(7, 1)
    assert exc.value.kind == "bad_payload"


def test_transport_errors_map_to_typed_errors():
    client, _ = make(httpx.ConnectError("refused"))
    with pytest.raises(PlatformUnavailable) as exc:
        client.get_toolkit(7, 1)
    assert exc.value.retryable
    client, _ = make(httpx.ReadTimeout("slow"))
    with pytest.raises(PlatformTimeout) as exc:
        client.get_toolkit(7, 1)
    assert not exc.value.retryable


def test_oversized_json_response_is_refused():
    client, _ = make(ok({"pad": "x" * 200}), max_response_bytes=100)
    with pytest.raises(PlatformError) as exc:
        client.get_toolkit(7, 1)
    assert exc.value.kind == "response_too_large"


def test_detail_never_contains_request_headers():
    client, _ = make(httpx.Response(500, text="oops"), auth=PlatformAuth(session_cookie=COOKIE))
    with pytest.raises(PlatformUnavailable) as exc:
        client.get_toolkit(7, 1)
    assert COOKIE not in str(exc.value) and COOKIE not in repr(exc.value)


# -------------------------------------------------------------------- url safety


def test_constructor_and_context_manager():
    with pytest.raises(ValueError):
        PlatformClient("ftp://x", PlatformAuth(token=TOKEN))
    with pytest.raises(ValueError):
        PlatformClient("platform.test", PlatformAuth(token=TOKEN))
    rec = Recorder(ok({"rows": [], "total": 0}))
    with PlatformClient(BASE + "/", PlatformAuth(token=TOKEN), transport=httpx.MockTransport(rec)) as client:
        client.list_toolkits(1)
    assert str(rec.requests[0].url).startswith("https://platform.test/api/v2/elitea_core/")


def test_bucket_segment_is_encoded():
    client, rec = make(ok({"rows": []}))
    client.list_artifacts(7, "a/b?x=1")
    assert rec.requests[0].url.raw_path.decode() == "/api/v2/artifacts/artifacts/default/7/a%2Fb%3Fx%3D1"


def test_default_embedding_model_never_picks_an_arbitrary_model():
    client, _ = make(ok({"items": [{"name": "text-embedding-ada-002"}, {"name": "text-embedding-3-small"}]}))
    assert client.default_embedding_model(1) is None
    client, _ = make(ok({"items": [{"name": "a"}, {"name": "b", "default": True}]}))
    assert client.default_embedding_model(1) == "b"
    client, _ = make(ok({"items": [], "default_model_name": "c"}))
    assert client.default_embedding_model(1) == "c"


def test_budget_refusal_relayed_by_a_model_proxy_is_a_budget_error():
    """LiteLLM re-wraps an upstream budget refusal as a generic 429 "throttling_error" (seen on the local stack
    forwarding to another platform): it must stay a non-retryable BudgetExceeded, not a RateLimited."""
    from plugins.questionnaire_plugin.core.platform.errors import error_from_response
    import json as _json
    relayed = {"error": {"message": "litellm.RateLimitError: RateLimitError: OpenAIException - The budget for shared "
                                    "models has been reached. Requests are unavailable until the budget resets or an "
                                    "administrator raises the limit.. Received Model Group=1_model",
                         "type": "throttling_error", "param": None, "code": "429"}}
    err = error_from_response(429, _json.dumps(relayed).encode())
    assert type(err) is BudgetExceeded and not err.retryable and err.code is None
    with_code = {"error": {"message": "OpenAIException - {'code': 'member_budget_exceeded'}", "type": "throttling_error"}}
    err = error_from_response(429, _json.dumps(with_code).encode())
    assert type(err) is BudgetExceeded and err.code == "member_budget_exceeded"
    plain = error_from_response(429, _json.dumps({"error": {"message": "slow down", "type": "throttling_error"}}).encode())
    assert type(plain) is RateLimited and plain.retryable
