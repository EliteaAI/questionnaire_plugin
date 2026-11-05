"""FakePlatformClient mirrors PlatformClient and behaves like the platform."""

from __future__ import annotations

import inspect

import pytest

from plugins.questionnaire_plugin.core.platform.client import (
    IndexMeta,
    PlatformClient,
    ProjectBudget,
    SearchHit,
)
from plugins.questionnaire_plugin.core.platform.errors import (
    BudgetExceeded,
    NotFound,
    PlatformError,
    PlatformTimeout,
    PlatformUnavailable,
)
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient


def _public(cls) -> dict[str, inspect.Signature]:
    return {
        name: inspect.signature(member)
        for name, member in inspect.getmembers(cls, predicate=inspect.isfunction)
        if not name.startswith("_")
    }


def test_fake_and_real_share_public_method_names():
    assert set(_public(FakePlatformClient)) == set(_public(PlatformClient))


def test_fake_and_real_share_signatures():
    real, fake = _public(PlatformClient), _public(FakePlatformClient)
    for name, sig in real.items():
        a = [(p.name, p.kind, p.default) for p in sig.parameters.values()]
        b = [(p.name, p.kind, p.default) for p in fake[name].parameters.values()]
        assert a == b, name


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_toolkits_get_ids_and_are_scoped_by_project():
    fake = FakePlatformClient()
    a = fake.create_toolkit(7, toolkit_type="t", name="a", settings={})
    b = fake.create_toolkit(8, toolkit_type="t", name="b", settings={})
    assert (a["id"], b["id"]) == (1, 2)
    assert fake.get_toolkit(7, 1)["name"] == "a"
    with pytest.raises(NotFound):
        fake.get_toolkit(7, 2)
    page = fake.list_toolkits(7)
    assert page.total == 1 and page.items[0]["name"] == "a"


def test_calls_are_recorded_with_kwargs():
    fake = FakePlatformClient()
    fake.create_toolkit(7, toolkit_type="t", name="a", settings={"x": 1})
    fake.test_toolkit_tool(7, toolkit_config={}, tool_name="index_data", tool_params={"p": 1})
    assert [name for name, _ in fake.calls] == ["create_toolkit", "test_toolkit_tool"]
    assert fake.calls[1][1]["tool_params"] == {"p": 1} and fake.calls[1][1]["project_id"] == 7


def test_async_tool_call_gets_a_task_id_and_sync_returns_configured_result():
    fake = FakePlatformClient(tool_results={"count": 3})
    first = fake.test_toolkit_tool(7, toolkit_config={}, tool_name="count", tool_params={})
    second = fake.test_toolkit_tool(7, toolkit_config={}, tool_name="count", tool_params={})
    assert first.task_id != second.task_id
    sync = fake.test_toolkit_tool(7, toolkit_config={}, tool_name="count", tool_params={}, await_response=True)
    assert sync.success is True and sync.result == 3


def test_search_results_respect_top_and_cut_off():
    fake = FakePlatformClient(search_results=[
        {"page_content": "a", "metadata": {"s": 1}, "score": 0.9},
        SearchHit("b", {}, 0.4),
        {"page_content": "c", "score": 0.8},
    ])
    out = fake.search_index(7, toolkit_config={}, query="q", index_name="i", search_top=2)
    assert [h.page_content for h in out] == ["a", "b"]
    out = fake.search_index(7, toolkit_config={}, query="q", index_name="i", cut_off=0.5)
    assert [h.page_content for h in out] == ["a", "c"]
    assert fake.search_index(7, toolkit_config={}, query="q", index_name="i")[2].metadata == {}


def test_index_states_advance_and_repeat_the_last():
    fake = FakePlatformClient(index_states={5: ["in_progress", "in_progress", "completed"]})
    assert [fake.index_meta(7, 5).state for _ in range(4)] == ["in_progress", "in_progress", "completed", "completed"]
    assert fake.index_meta(7, 6).state == "not_found"


def test_wait_for_index_runs_the_same_polling_as_the_real_client():
    clock = Clock()
    fake = FakePlatformClient(index_states={5: ["in_progress", IndexMeta(state="failed", report={"e": 1})]})
    meta = fake.wait_for_index(7, 5, sleep=clock.sleep, deadline_clock=clock, poll_seconds=2)
    assert meta.state == "failed" and meta.report == {"e": 1} and clock.now == 2
    stuck = FakePlatformClient(index_states={5: ["in_progress"]})
    with pytest.raises(PlatformTimeout):
        stuck_clock = Clock()
        stuck.wait_for_index(7, 5, sleep=stuck_clock.sleep, deadline_clock=stuck_clock, timeout_seconds=1)


def test_artifacts_round_trip_and_bucket_rules():
    fake = FakePlatformClient()
    assert fake.ensure_bucket(7, "My_Inputs") == "myinputs"
    assert fake.list_buckets(7) == [{"name": "myinputs"}]
    with pytest.raises(PlatformError):
        fake.create_bucket(7, "myinputs")
    out = fake.upload_artifact(7, "myinputs", "a.csv", b"1,2")
    assert out["size"] == 3 and out["message"] == "Done"
    assert fake.upload_artifact(7, "myinputs", "a.csv", b"1,2,3")["message"] == "Overwritten"
    assert fake.download_artifact(7, "myinputs", "a.csv") == b"1,2,3"
    assert fake.list_artifacts(7, "myinputs") == [{"name": "a.csv", "size": 5}]
    fake.delete_artifact(7, "myinputs", "a.csv")
    with pytest.raises(NotFound):
        fake.download_artifact(7, "myinputs", "a.csv")
    with pytest.raises(NotFound):
        fake.list_artifacts(7, "missing")
    assert fake.list_buckets(8) == []


def test_fake_download_and_upload_bounds():
    fake = FakePlatformClient(max_download_bytes=4, max_upload_bytes=6)
    fake.ensure_bucket(7, "b")
    with pytest.raises(PlatformError) as exc:
        fake.upload_artifact(7, "b", "big", b"x" * 7)
    assert exc.value.kind == "payload_too_large"
    fake.upload_artifact(7, "b", "f", b"x" * 5)
    with pytest.raises(PlatformError) as exc:
        fake.download_artifact(7, "b", "f")
    assert exc.value.kind == "response_too_large"


def test_budget_and_models():
    budget = ProjectBudget(monthly_limit=10.0, effective_limit=10.0, limit_source="explicit", spent=9.5)
    fake = FakePlatformClient(budget=budget, models=[{"name": "m1"}])
    assert fake.project_budget(7).spent == 9.5
    assert fake.list_models(7) == [{"name": "m1"}]
    assert FakePlatformClient().project_budget(7).limit_source == "unlimited"


def test_fail_with_injects_failures_everywhere_or_on_chosen_methods():
    boom = BudgetExceeded("over", code="project_budget_exceeded")
    fake = FakePlatformClient(fail_with=boom)
    with pytest.raises(BudgetExceeded):
        fake.list_models(7)
    with pytest.raises(BudgetExceeded):
        fake.search_index(7, toolkit_config={}, query="q", index_name="i")
    assert [n for n, _ in fake.calls] == ["list_models", "search_index"]

    some = FakePlatformClient(fail_with=PlatformUnavailable("down"), fail_on={"project_budget"})
    some.list_models(7)
    with pytest.raises(PlatformUnavailable):
        some.project_budget(7)


def test_context_manager_closes():
    with FakePlatformClient() as fake:
        pass
    assert fake.closed
