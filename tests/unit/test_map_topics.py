"""Topic extraction over the fake model client, and the settings that feed it."""

import json

import pytest
from plugins.questionnaire_plugin.core.defaults import (
    default_for,
    default_settings,
    is_known_key,
)
from plugins.questionnaire_plugin.core.platform.errors import (
    BudgetExceeded,
    CredentialExpired,
    PlatformUnavailable,
)
from plugins.questionnaire_plugin.core.platform.llm import FakeLlmClient
from plugins.questionnaire_plugin.core.sources.map_topics import (
    MAX_TOPIC_LABEL,
    NO_USABLE_TOPIC,
    MapChunk,
    TopicCost,
    extract_topics,
    prompt_version,
)

CHUNKS = [MapChunk("c1", "Backups run nightly.", page_number=3, section_number="2.1"),
          MapChunk("c2", "Restore tests run monthly.")]


def _answer(*topics):
    return json.dumps({"topics": list(topics)})


def _extract(response, *, chunks=CHUNKS, max_topics=8):
    llm = FakeLlmClient([response])
    return llm, extract_topics(llm, "m1", "List topics.", chunks, max_topics, name="Handbook.pdf")


def test_topics_come_with_label_summary_chunks_and_cost():
    llm, out = _extract(_answer({"label": "Backups", "summary": "Nightly.", "chunks": [1, 2]}))
    assert out.error is None
    (topic,) = out.topics
    assert (topic.label, topic.summary) == ("Backups", "Nightly.")
    assert [c.chunk_id for c in topic.chunks] == ["c1", "c2"]
    assert out.cost == TopicCost("m1", 1, 10, 5)
    system, user = llm.calls[0]
    assert system["content"] == "List topics."
    assert "Document: Handbook.pdf" in user["content"] and "at most 8 topics" in user["content"]
    assert "[1] page 3, section 2.1\nBackups run nightly." in user["content"]
    assert "[2]\nRestore tests run monthly." in user["content"]


@pytest.mark.parametrize("cap, expected", [(0, []), (1, ["a"]), (2, ["a", "b"]), (3, ["a", "b"])])
def test_no_more_topics_than_the_cap_are_kept(cap, expected):
    _, out = _extract(_answer({"label": "a", "chunks": [1]}, {"label": "b", "chunks": [2]}), max_topics=cap)
    assert [t.label for t in out.topics] == expected


@pytest.mark.parametrize("numbers", [[], [0], [3], [-1], ["1"], [True], [1.0], None, "1"])
def test_a_topic_without_a_chunk_of_the_item_is_dropped(numbers):
    _, out = _extract(_answer({"label": "lost", "chunks": numbers}, {"label": "kept", "chunks": [2, 2, 9]}))
    assert [t.label for t in out.topics] == ["kept"]
    assert [c.chunk_id for c in out.topics[0].chunks] == ["c2"]


def test_labels_are_cut_and_hold_only_text_the_database_stores():
    _, out = _extract(_answer({"label": "é" * (MAX_TOPIC_LABEL + 1), "chunks": [1]},
                              {"label": " Sicher\x00ung \ud800 ", "summary": 7, "chunks": [1]},
                              {"label": "   ", "chunks": [1]}, {"label": 5, "chunks": [1]}, "not a topic"))
    assert [t.label for t in out.topics] == ["é" * MAX_TOPIC_LABEL, "Sicherung"]
    assert out.topics[1].summary == ""


def test_a_bare_list_answer_is_read():
    _, out = _extract(json.dumps([{"label": "a", "chunks": [1]}]))
    assert [t.label for t in out.topics] == ["a"]


@pytest.mark.parametrize("response", ['{"topics": []}', '{"other": 1}', '"text"', '{"topics": "no"}'])
def test_an_answer_with_no_usable_topic_is_a_failure_that_still_costs(response):
    _, out = _extract(response)
    assert out.topics == [] and out.error == NO_USABLE_TOPIC and out.cost == TopicCost("m1", 1, 10, 5)


@pytest.mark.parametrize("response", ["not json at all", None])
def test_a_model_error_returns_a_failure_and_counts_the_call(response):
    llm = FakeLlmClient([response or "{}"], fail_with=None if response else PlatformUnavailable("secret body"),
                        fail_times=0 if response else 1)
    out = extract_topics(llm, "m1", "p", CHUNKS, 8)
    assert out.topics == [] and out.cost.model_calls == 1 and out.cost.tokens_in == 0
    assert out.error.startswith("the model call failed") and "secret body" not in out.error


@pytest.mark.parametrize("error", [CredentialExpired("401"), BudgetExceeded("limit")])
def test_an_error_that_no_later_call_can_pass_is_raised(error):
    llm = FakeLlmClient(["{}"], fail_with=error, fail_times=1)
    with pytest.raises(type(error)):
        extract_topics(llm, "m1", "p", CHUNKS, 8)


def test_cost_adds_up_and_keeps_a_known_model():
    total = TopicCost()
    total.add(TopicCost("m1", 1, 10, 5))
    total.add(TopicCost(None, 1, 0, 0))
    assert total == TopicCost("m1", 2, 10, 5)


def test_prompt_version_follows_the_text():
    assert prompt_version("a prompt") == prompt_version("a prompt")
    assert prompt_version("a prompt") != prompt_version("a prompt.")
    assert prompt_version("") == 0
    assert 0 <= prompt_version("Überblick \U0001f600") < 2**31


def test_prompt_version_fits_a_signed_column_when_the_checksum_does_not():
    # The CRC-32 of "a" is 0xE8B7BE43, above the signed 32-bit range.
    assert prompt_version("a") == 0xE8B7BE43 - 2**31


def test_shipped_settings_hold_the_map_keys_and_the_topic_prompt():
    settings = default_settings()
    assert settings["map.communities"] is False
    assert (settings["map.topics_per_item"], settings["map.chunks_per_item"], settings["model.topics"]) == (8, 40, "")
    assert is_known_key("prompt.topics") and '"topics"' in default_for("prompt.topics")
