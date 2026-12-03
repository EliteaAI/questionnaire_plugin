"""The start of a sync takes one claim for every source type, and a run entry that never searches a source does not
block "Sync now" of it."""

import pytest
from plugins.questionnaire_plugin.core.db.models import Run, Source, SourceSync
from plugins.questionnaire_plugin.core.platform.client import IndexMeta
from plugins.questionnaire_plugin.core.platform.errors import PlatformError
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.sources.service import SourceService, SyncRunning
from plugins.questionnaire_plugin.tests.unit.test_source_types import (
    P,
    _fake,
    _finish_sync_of,
    _other,
    _own_toolkit,
    _sync,
    _synced_listed_source,
    _uploaded,
)


def _start(session_factory, fake, sid):
    """A second caller: its own session, the outcome or the refusal."""
    with session_factory() as session:
        try:
            outcome = SourceService(fake).start_sync(session, P, session.get(Source, sid), trigger="manual")
            session.commit()
            return outcome
        except SyncRunning as exc:
            session.rollback()
            return exc


def _on_first_call(fake, method, seen, call):
    """Run ``call`` once, inside the first platform call of ``method``: the start that makes it has not ended yet."""
    original = getattr(fake, method)

    def wrapper(*args, **kwargs):
        if not seen:
            seen.append(call())
        return original(*args, **kwargs)

    setattr(fake, method, wrapper)


def _source_state(session_factory, sid):
    with session_factory() as s:
        row = s.get(Source, sid)
        return row.sync_state, row.sync_lock_owner, row.sync_lock_until


def test_a_second_start_while_uploaded_files_are_listed_gets_sync_running(session_factory):
    fake = _fake()
    sid = _uploaded(session_factory, fake, ("a.pdf", b"x"))
    seen = []
    _on_first_call(fake, "list_artifacts", seen, lambda: _start(session_factory, fake, sid))
    outcome = _sync(session_factory, fake, sid)
    assert isinstance(seen[0], SyncRunning), seen
    assert outcome.status == "running" and len(fake.started_tasks) == 1
    with session_factory() as s:
        assert s.query(SourceSync).filter_by(source_id=sid).count() == 1


def test_a_second_start_while_an_other_toolkit_is_read_gets_sync_running(session_factory):
    fake = _fake()
    tid = _own_toolkit(fake, IndexMeta(state="in_progress", indexed=1, total=5, index_name="idx"))
    sid = _other(session_factory, fake, tid)
    seen = []
    _on_first_call(fake, "index_meta", seen, lambda: _start(session_factory, fake, sid))
    outcome = _sync(session_factory, fake, sid)
    assert isinstance(seen[0], SyncRunning), seen
    assert outcome.status == "running"
    with session_factory() as s:
        assert s.query(SourceSync).filter_by(source_id=sid).count() == 1


def test_a_start_after_a_running_uploaded_files_sync_is_refused(session_factory):
    fake = _fake()
    sid = _uploaded(session_factory, fake, ("a.pdf", b"x"))
    _sync(session_factory, fake, sid)
    with pytest.raises(SyncRunning, match="already running"):
        _sync(session_factory, fake, sid)
    assert len(fake.started_tasks) == 1


def test_a_failed_uploaded_files_start_frees_the_claim_and_the_next_start_goes_on(session_factory):
    fake = _fake()
    sid = _uploaded(session_factory, fake, ("a.pdf", b"x"))
    fake.fail_with, fake.fail_on = PlatformError("boom", kind="tool_failed"), {"test_toolkit_tool"}
    with pytest.raises(PlatformError):
        _sync(session_factory, fake, sid)
    assert _source_state(session_factory, sid) == ("error", None, None)
    fake.fail_with = None
    assert _sync(session_factory, fake, sid).status == "running"


def test_a_failed_start_keeps_the_good_index_of_uploaded_files(session_factory):
    fake = _fake()
    sid = _uploaded(session_factory, fake, ("a.pdf", b"x"))
    _sync(session_factory, fake, sid)
    _finish_sync_of(session_factory, fake, sid)
    fake.fail_with, fake.fail_on = PlatformError("slow", kind="timeout"), {"list_artifacts"}
    with pytest.raises(PlatformError):
        _sync(session_factory, fake, sid)
    with session_factory() as s:
        row = s.get(Source, sid)
        assert (row.status, row.sync_state, row.sync_lock_owner, row.sync_lock_until) == ("ok", "idle", None, None)
    fake.fail_with = None
    assert _sync(session_factory, fake, sid).status == "finished"


def test_a_failed_other_toolkit_start_frees_the_claim(session_factory):
    fake = _fake()
    tid = _own_toolkit(fake, IndexMeta(state="completed", indexed=3, total=3, index_name="idx"))
    sid = _other(session_factory, fake, tid)
    fake.fail_with, fake.fail_on = PlatformError("boom", kind="tool_failed"), {"index_meta"}
    with pytest.raises(PlatformError):
        _sync(session_factory, fake, sid)
    assert _source_state(session_factory, sid) == ("error", None, None)
    fake.fail_with = None
    assert _sync(session_factory, fake, sid).status == "finished"


def test_a_refused_other_toolkit_start_stores_its_error_and_frees_the_claim(session_factory):
    fake = _fake()
    tid = _own_toolkit(fake, IndexMeta(state="completed", index_name="idx"))
    sid = _other(session_factory, fake, tid)
    fake.index_states[tid] = []
    with pytest.raises(ValueError, match="not found"):
        _sync(session_factory, fake, sid)
    with session_factory() as s:
        row = s.get(Source, sid)
        assert (row.status, row.sync_state, row.sync_lock_until) == ("error", "error", None)
        assert "not found" in row.error


def _run_with_entry(session_factory, sid, entry):
    with session_factory() as s:
        s.add(Run(project_id=P, name="Run", status=lifecycle.WAITING_USER, source_ids=[sid], files=[],
                  sources_snapshot={str(sid): entry}))
        s.commit()


@pytest.mark.parametrize("entry, blocks", [
    ({"decision": "left_out", "index_name": None}, False),
    ({"decision": "sync_failed", "reusable": False, "index_name": "qsrc1"}, False),
    ({"decision": "sync_failed", "reusable": True, "index_name": "qsrc1"}, True),
    ({"decision": "last_index", "index_name": "qsrc1"}, True),
    ({"decision": "up_to_date", "index_name": "qsrc1"}, True),
    ({"index_name": "qsrc1"}, True),
], ids=["left-out", "failed-not-reusable", "failed-reusable", "last-index", "synced", "no-decision"])
@pytest.mark.parametrize("source_type", ["confluence", "jira"])
def test_a_run_entry_that_never_searches_the_source_does_not_block_sync_now(session_factory, source_type, entry, blocks):
    fake, sid = _synced_listed_source(session_factory, source_type)
    _run_with_entry(session_factory, sid, entry)
    if blocks:
        with pytest.raises(SyncRunning, match="is using this source"):
            _sync(session_factory, fake, sid)
    else:
        assert _sync(session_factory, fake, sid).status == "running"
