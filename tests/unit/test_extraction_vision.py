"""One vision call per page: lines, retries, refusals and counters, over the fake model client."""

import json

import pytest
from plugins.questionnaire_plugin.core.extraction.questions import ExtractionStats
from plugins.questionnaire_plugin.core.extraction.vision import (
    IMAGE_TOO_LARGE,
    PAGE_FAILED,
    parse_lines,
    transcribe_page,
    vision_messages,
)
from plugins.questionnaire_plugin.core.extraction.xlsx import MAX_ROWS_PER_SHEET
from plugins.questionnaire_plugin.core.platform import llm as llm_module
from plugins.questionnaire_plugin.core.platform.errors import (
    BudgetExceeded,
    CredentialExpired,
    GovernanceRefused,
    PlatformError,
    PlatformTimeout,
    PlatformUnavailable,
)
from plugins.questionnaire_plugin.core.platform.llm import FakeLlmClient, LlmJsonError

IMAGES = [(b"\xff\xd8jpeg", "image/jpeg")]
BACKOFF = (2.0, 5.0)


def _page(llm, *, retries=2, text="", images=IMAGES, check=lambda: None):
    stats, slept = ExtractionStats(), []
    transcript = transcribe_page(llm, "vision-model", images, text=text, stats=stats, retries=retries,
                                 backoff=BACKOFF, check=check, sleep=slept.append)
    return transcript, stats, slept


def test_lines_of_the_answer_become_the_transcript_and_count_as_a_model_call():
    llm = FakeLlmClient([json.dumps({"lines": ["1. Is there a policy?", "2.1 Who approves it?"]})])
    transcript, stats, slept = _page(llm)
    assert transcript.lines == ["1. Is there a policy?", "2.1 Who approves it?"] and transcript.reason is None
    assert (stats.model_calls, stats.tokens_in, stats.tokens_out) == (1, 10, 5) and slept == []
    content = llm.calls[0][-1]["content"]
    assert [p["type"] for p in content] == ["image_url"] and llm.calls[0][0]["role"] == "system"


def test_text_of_the_page_goes_in_front_of_the_images():
    llm = FakeLlmClient([json.dumps({"lines": ["Q1 Is it signed?"]})])
    _page(llm, text="Company Confidential - Page 3 of 12")
    content = llm.calls[0][-1]["content"]
    assert [p["type"] for p in content] == ["text", "image_url"] and "Page 3 of 12" in content[0]["text"]


def test_every_image_of_the_page_is_sent():
    llm = FakeLlmClient([json.dumps({"lines": []})])
    _page(llm, images=[(b"\xff\xd8a", "image/jpeg"), (b"\x89PNGb", "image/png")])
    assert [p["image_url"]["url"].split(";")[0] for p in llm.calls[0][-1]["content"]] == ["data:image/jpeg", "data:image/png"]


@pytest.mark.parametrize("payload,expected", [
    ({"lines": ["a", "  b  ", "", "   ", 7, None, ["x"]]}, ["a", "b"]),
    (["one", "two"], ["one", "two"]),
    ({"lines": []}, []),
    ({"lines": ["Zoë asks: «Ist das sicher?» 日本語"]}, ["Zoë asks: «Ist das sicher?» 日本語"]),
])
def test_parse_lines_keeps_text_lines_only(payload, expected):
    assert parse_lines(payload) == expected


def test_parse_lines_removes_a_nul_byte_and_replaces_a_lone_surrogate_so_the_line_can_be_stored():
    lines = parse_lines({"lines": ["1. Is\x00 it signed?", "Bad \ud800 char", "\x00"]})
    assert lines == ["1. Is it signed?", "Bad ? char"]
    assert all("\x00" not in line and line.encode("utf-8") for line in lines)


@pytest.mark.parametrize("payload", [None, "text", 5, {"lines": "one"}, {"rows": []}, {"lines": {"a": 1}}])
def test_parse_lines_refuses_a_wrong_shape_as_retryable(payload):
    with pytest.raises(LlmJsonError) as caught:
        parse_lines(payload)
    assert caught.value.retryable is True


def test_a_page_keeps_at_most_the_row_cap():
    lines = parse_lines({"lines": [f"line {i}" for i in range(MAX_ROWS_PER_SHEET + 5)]})
    assert len(lines) == MAX_ROWS_PER_SHEET and lines[-1] == f"line {MAX_ROWS_PER_SHEET - 1}"


def test_a_retryable_error_is_retried_with_backoff_then_succeeds_and_counts_the_retry():
    llm = FakeLlmClient([json.dumps({"lines": ["ok"]})], fail_with=PlatformUnavailable("502"), fail_times=2)
    transcript, stats, slept = _page(llm, retries=3)
    assert transcript.lines == ["ok"] and slept == [2.0, 5.0] and stats.window_retries == 2 and stats.model_calls == 1


def test_a_timeout_is_retried_once_then_succeeds():
    llm = FakeLlmClient([json.dumps({"lines": ["ok"]})], fail_with=PlatformTimeout("slow"), fail_times=1)
    transcript, stats, slept = _page(llm)
    assert transcript.lines == ["ok"] and slept == [2.0] and stats.window_retries == 1


def test_a_timeout_every_time_gives_page_failed_after_the_retry_count():
    llm = FakeLlmClient(fail_with=PlatformTimeout("slow"))
    transcript, _, slept = _page(llm, retries=2)
    assert transcript.reason == PAGE_FAILED and "timeout" in transcript.detail
    assert len(llm.calls) == 3 and slept == [2.0, 5.0]


def test_a_bad_json_answer_is_retried():
    llm = FakeLlmClient(["not json", '{"lines": ["fine"]}'])
    transcript, _, slept = _page(llm)
    assert transcript.lines == ["fine"] and len(slept) == 1


def test_spent_retries_give_page_failed_after_the_retry_count():
    llm = FakeLlmClient(fail_with=PlatformUnavailable("502"))
    transcript, stats, slept = _page(llm, retries=2)
    assert transcript.reason == PAGE_FAILED and "platform_unavailable" in transcript.detail
    assert len(llm.calls) == 3 and slept == [2.0, 5.0] and stats.window_retries == 2


def test_zero_retries_fail_at_the_first_error_without_waiting():
    llm = FakeLlmClient(fail_with=PlatformUnavailable("502"))
    transcript, _, slept = _page(llm, retries=0)
    assert transcript.reason == PAGE_FAILED and len(llm.calls) == 1 and slept == []


def test_a_non_retryable_error_is_not_retried():
    llm = FakeLlmClient(fail_with=PlatformError("bad request", status=400, kind="bad_request"))
    transcript, _, slept = _page(llm)
    assert transcript.reason == PAGE_FAILED and len(llm.calls) == 1 and slept == []


def test_a_refusal_by_policy_gives_page_failed_without_a_retry():
    llm = FakeLlmClient(fail_with=GovernanceRefused("model not allowed", code="MODEL_NOT_ALLOWED"))
    transcript, _, slept = _page(llm)
    assert transcript.reason == PAGE_FAILED and "refused by the platform" in transcript.detail
    assert len(llm.calls) == 1 and slept == []


@pytest.mark.parametrize("error", [CredentialExpired("expired", status=401), BudgetExceeded("limit")])
def test_credential_and_budget_errors_are_raised_again(error):
    llm = FakeLlmClient(fail_with=error)
    with pytest.raises(type(error)):
        _page(llm)
    assert len(llm.calls) == 1


def test_an_image_over_the_cap_gives_image_too_large_with_no_call(monkeypatch):
    monkeypatch.setattr(llm_module, "MAX_IMAGE_BYTES", 4)
    llm = FakeLlmClient()
    transcript, stats, _ = _page(llm)
    assert transcript.reason == IMAGE_TOO_LARGE and "limit is 4" in transcript.detail
    assert llm.calls == [] and stats.model_calls == 0


def test_check_runs_before_each_attempt_and_its_error_stops_the_page():
    calls = []

    def check():
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("cancel requested")

    llm = FakeLlmClient(fail_with=PlatformUnavailable("502"))
    with pytest.raises(RuntimeError, match="cancel"):
        _page(llm, check=check)
    assert len(llm.calls) == 1


def test_vision_messages_without_text_has_image_parts_only():
    messages = vision_messages(IMAGES)
    assert messages[1]["content"][0]["type"] == "image_url" and len(messages[1]["content"]) == 1
    assert messages[0]["role"] == "system" and "JSON" in messages[0]["content"]
