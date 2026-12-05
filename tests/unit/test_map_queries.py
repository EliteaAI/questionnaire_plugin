"""The two questions the answering engine asks the knowledge map."""

import datetime as dt

import pytest
from plugins.questionnaire_plugin.core.db.models import (
    CatalogItem,
    CatalogRelation,
    Source,
    Topic,
    TopicChunk,
)
from plugins.questionnaire_plugin.core.sources.map_queries import (
    MAX_NEIGHBOURS,
    MAX_TOPIC_MATCHES,
    ChunkRef,
    neighbours,
    topic_matches,
)

P, OTHER = 1, 2


def _item(s, key, *, project=P, source=None, removed=False):
    if source is None:
        source = s.query(Source).filter_by(project_id=project).first()
    if source is None:
        source = Source(project_id=project, name=f"src-{project}", type="uploaded_files", scope={})
        s.add(source)
        s.flush()
    item = CatalogItem(project_id=project, source_id=source.id, item_key=key, kind="file", name=key, metadata_={},
                       removed_at=dt.datetime.now(dt.UTC) if removed else None)
    s.add(item)
    s.flush()
    return item


def _topic(s, item, label, summary="", chunks=("c1",)):
    topic = Topic(project_id=item.project_id, item_id=item.id, label=label, summary=summary)
    s.add(topic)
    s.flush()
    s.add_all(TopicChunk(project_id=item.project_id, topic_id=topic.id, chunk_id=c, page_number=2,
                         section_number="1.1") for c in chunks)


def _link(s, start, end, confidence, kind="text_link"):
    s.add(CatalogRelation(project_id=start.project_id, from_item_id=start.id, to_item_id=end.id, kind=kind,
                          confidence=confidence))


def test_topics_are_ranked_by_the_share_of_question_words_they_hold(session_factory):
    with session_factory() as s:
        a, b = _item(s, "a"), _item(s, "b")
        _topic(s, a, "Backup schedule", "Backups run nightly.")
        _topic(s, b, "Backup restore test", "A restore is tested.", chunks=("c7", "c8"))
        _topic(s, b, "Holidays", "Office closing days.")
        s.commit()
        found = topic_matches(s, P, [a.source_id], "How is the BACKUP restore tested?")
        assert [(m.item_key, m.label) for m in found] == [("b", "Backup restore test"), ("a", "Backup schedule")]
        assert found[0].score > found[1].score and found[0].url is None and found[0].source_id == a.source_id
        assert found[0].chunks == (ChunkRef("c7", 2, "1.1"), ChunkRef("c8", 2, "1.1"))


def test_words_match_without_regard_to_case_in_any_alphabet(session_factory):
    with session_factory() as s:
        item = _item(s, "a")
        _topic(s, item, "STRASSE und Zugänge")
        s.commit()
        assert [m.score for m in topic_matches(s, P, [item.source_id], "straße ZUGÄNGE")] == [1.0]


@pytest.mark.parametrize("question", ["", "?!", "unrelated"])
def test_a_question_that_shares_no_word_matches_nothing(session_factory, question):
    with session_factory() as s:
        item = _item(s, "a")
        _topic(s, item, "Backup")
        s.commit()
        assert topic_matches(s, P, [item.source_id], question) == []
        assert topic_matches(s, P, [], "Backup") == []


def test_topics_of_removed_items_other_sources_and_other_projects_stay_hidden(session_factory):
    with session_factory() as s:
        live, gone = _item(s, "live"), _item(s, "gone", removed=True)
        second = Source(project_id=P, name="second", type="uploaded_files", scope={})
        s.add(second)
        s.flush()
        outside, foreign = _item(s, "outside", source=second), _item(s, "foreign", project=OTHER)
        for item in (live, gone, outside, foreign):
            _topic(s, item, "Backup")
        s.commit()
        ids = [live.source_id, foreign.source_id]
        assert [m.item_key for m in topic_matches(s, P, ids, "backup")] == ["live"]


@pytest.mark.parametrize("limit, count", [(-1, 1), (0, 1), (1, 1), (50, 50), (500, MAX_TOPIC_MATCHES)])
def test_the_topic_limit_is_kept_in_range(session_factory, limit, count):
    with session_factory() as s:
        item = _item(s, "a")
        for n in range(MAX_TOPIC_MATCHES + 1):
            _topic(s, item, f"Backup {n}")
        s.commit()
        assert len(topic_matches(s, P, [item.source_id], "backup", limit)) == count


def test_neighbours_follow_links_in_both_directions_up_to_two_hops(session_factory):
    with session_factory() as s:
        a, b, c, d, e = (_item(s, key) for key in "abcde")
        gone = _item(s, "gone", removed=True)
        _link(s, a, b, 0.5)
        _link(s, a, b, 1.0, "curated")
        _link(s, c, a, 0.8, "page_link")
        _link(s, b, d, 0.9, "issue_link")
        _link(s, c, d, 0.5)
        _link(s, d, e, 1.0, "parent")          # three hops from a
        _link(s, a, gone, 1.0)
        _link(s, b, c, 1.0)                    # c is already one hop away
        s.commit()
        one = neighbours(s, P, a.id, 1)
        assert [(n.item_key, n.confidence, n.kind, n.hops) for n in one] == [
            ("b", 1.0, "curated", 1), ("c", 0.8, "page_link", 1)]
        two = neighbours(s, P, a.id, 2)
        assert [(n.item_key, n.confidence, n.hops) for n in two] == [("b", 1.0, 1), ("c", 0.8, 1), ("d", 0.9, 2)]
        assert [n.item_key for n in neighbours(s, P, e.id, 1)] == ["d"]


@pytest.mark.parametrize("hops, keys", [(-3, ["b"]), (0, ["b"]), (2, ["b", "c"]), (9, ["b", "c"])])
def test_the_hop_count_is_kept_in_range(session_factory, hops, keys):
    with session_factory() as s:
        a, b, c, d = (_item(s, key) for key in "abcd")
        _link(s, a, b, 1.0)
        _link(s, b, c, 1.0)
        _link(s, c, d, 1.0)
        s.commit()
        assert [n.item_key for n in neighbours(s, P, a.id, hops)] == keys


@pytest.mark.parametrize("limit, count", [(0, 1), (7, 7), (1000, MAX_NEIGHBOURS)])
def test_the_neighbour_limit_is_kept_in_range(session_factory, limit, count):
    with session_factory() as s:
        centre = _item(s, "centre")
        for n in range(MAX_NEIGHBOURS + 1):
            _link(s, centre, _item(s, f"n{n}"), 0.5)
        s.commit()
        assert len(neighbours(s, P, centre.id, 2, limit)) == count


def test_neighbours_of_a_removed_missing_or_foreign_item_are_empty(session_factory):
    with session_factory() as s:
        a, b = _item(s, "a"), _item(s, "b")
        gone = _item(s, "gone", removed=True)
        _link(s, a, b, 1.0)
        _link(s, gone, b, 1.0)
        s.commit()
        assert neighbours(s, OTHER, a.id, 2) == []
        assert neighbours(s, P, gone.id, 2) == []
        assert neighbours(s, P, 999_999, 2) == []
