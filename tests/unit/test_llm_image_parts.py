"""Image parts in chat messages: the prompt guard counts text only, and one image has its own size cap."""

import json

import httpx
import pytest
from plugins.questionnaire_plugin.core.platform import llm as llm_module
from plugins.questionnaire_plugin.core.platform.client import PlatformAuth
from plugins.questionnaire_plugin.core.platform.errors import PlatformError
from plugins.questionnaire_plugin.core.platform.llm import (
    MAX_IMAGE_BYTES,
    MAX_PROMPT_CHARS,
    LlmClient,
    image_part,
    prompt_chars,
)


def _client(handler) -> LlmClient:
    return LlmClient("http://platform.test", PlatformAuth(token="token-for-tests"), 1,
                     http_client=httpx.Client(transport=httpx.MockTransport(handler)), default_model="m")


def _completion(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={
        "id": "c1", "object": "chat.completion", "created": 1, "model": "m",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}})


def test_image_part_is_a_data_url_of_the_given_type():
    part = image_part(b"\xff\xd8abc", "image/jpeg")
    assert part == {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,/9hhYmM="}}


def test_image_part_accepts_the_cap_and_refuses_one_byte_more():
    assert image_part(b"x" * MAX_IMAGE_BYTES, "image/png")["type"] == "image_url"
    with pytest.raises(PlatformError, match="limit is") as caught:
        image_part(b"x" * (MAX_IMAGE_BYTES + 1), "image/png")
    assert caught.value.kind == "image_too_large" and caught.value.retryable is False


def test_image_cap_is_read_when_the_part_is_built(monkeypatch):
    monkeypatch.setattr(llm_module, "MAX_IMAGE_BYTES", 10)
    assert image_part(b"x" * 10, "image/png")
    with pytest.raises(PlatformError):
        image_part(b"x" * 11, "image/png")


def test_prompt_chars_counts_text_parts_and_strings_not_images():
    big = image_part(b"x" * 1_000_000, "image/jpeg")
    messages = [{"role": "system", "content": "abc"},
                {"role": "user", "content": [{"type": "text", "text": "hello"}, big]}]
    assert prompt_chars(messages) == 8


@pytest.mark.parametrize("content", [None, "", [], [{"type": "text"}], [{"type": "text", "text": None}], ["plain"]])
def test_prompt_chars_survives_odd_content(content):
    assert prompt_chars([{"role": "user", "content": content}]) >= 0


def test_a_one_megabyte_image_does_not_trip_the_prompt_guard():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _completion(request)

    client = _client(handler)
    messages = [{"role": "user", "content": [{"type": "text", "text": "read it"},
                                             image_part(b"x" * 1_000_000, "image/jpeg")]}]
    assert len(json.dumps(messages)) > MAX_PROMPT_CHARS      # the old guard summed str(content) and refused this
    assert client.complete(messages).text == "ok"
    sent = seen[0]["messages"][0]["content"]
    assert sent[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_a_long_text_still_trips_the_prompt_guard_beside_an_image():
    requests = []
    client = _client(lambda request: requests.append(request) or _completion(request))
    messages = [{"role": "user", "content": [{"type": "text", "text": "x" * (MAX_PROMPT_CHARS + 1)},
                                             image_part(b"x", "image/png")]}]
    with pytest.raises(PlatformError) as caught:
        client.complete(messages)
    assert caught.value.kind == "prompt_too_large" and requests == []
