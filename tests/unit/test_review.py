"""Question review domain: the lock, the reads and every change to the question rows of a run in review."""

import datetime as dt
from types import SimpleNamespace

import pytest
from plugins.questionnaire_plugin.core.contexts import service as contexts
from plugins.questionnaire_plugin.core.db.models import Run, RunQuestion
from plugins.questionnaire_plugin.core.extraction.questions import normalise_text
from plugins.questionnaire_plugin.core.runs import lifecycle, review
from plugins.questionnaire_plugin.core.runs.review import ReviewRefused
from plugins.questionnaire_plugin.core.runs.settings_store import set_setting
from sqlalchemy import event, select
from sqlalchemy.dialects.postgresql import psycopg

PROJECT = 1
NOW = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.UTC)
XLSX = "brind.xlsx"
DOCX = "policy.docx"


def make_run(session, status=lifecycle.REVIEW_PENDING, project=PROJECT, **extra):
    run = Run(project_id=project, name="Run", status=status, **extra)
    session.add(run)
    session.flush()
    return run


def make_row(session, run, ordinal, text="Q?", number=None, file=XLSX, sheet="Sheet1", group=None, **extra):
    row = RunQuestion(project_id=run.project_id, run_id=run.id, ordinal=ordinal, client_number=number,
                      text_original=text, group=group, location={"file": file, "sheet": sheet, "row": ordinal + 1},
                      **extra)
    session.add(row)
    session.flush()
    return row


def rows_of(session, run):
    return session.execute(select(RunQuestion).where(RunQuestion.run_id == run.id)
                           .order_by(RunQuestion.ordinal)).scalars().all()


def refused(call, *args):
    with pytest.raises(ReviewRefused) as info:
        call(*args)
    return info.value


# ------------------------------------------------------------------ lock


@pytest.mark.parametrize("until, live", [
    (None, False),
    (NOW - dt.timedelta(seconds=1), False),
    (NOW, False),
    (NOW + dt.timedelta(seconds=1), True),
], ids=["no-lock", "before-now", "at-now", "after-now"])
def test_lock_live_splits_at_the_deadline(until, live):
    assert review.lock_live(Run(review_lock_until=until), NOW) is live


def test_lock_live_reads_a_naive_deadline_as_utc():
    assert review.lock_live(Run(review_lock_until=(NOW + dt.timedelta(seconds=5)).replace(tzinfo=None)), NOW)


def test_claim_takes_a_free_lock_for_two_minutes(session_factory):
    with session_factory() as session:
        run = make_run(session)
        review.claim(session, PROJECT, run.id, 7, "Ann", NOW)
        session.commit()
        assert (run.review_editor_id, run.review_editor_name) == (7, "Ann")
        assert review.lock_view(run, 7, NOW) == {"editor_id": 7, "editor_name": "Ann",
                                                 "until": (NOW + dt.timedelta(seconds=120)).isoformat(), "mine": True}


def test_claim_by_the_holder_renews_and_keeps_the_name(session_factory):
    with session_factory() as session:
        run = make_run(session)
        review.claim(session, PROJECT, run.id, 7, "Ann", NOW)
        later = NOW + dt.timedelta(seconds=60)
        review.claim(session, PROJECT, run.id, 7, None, later)
        assert run.review_editor_name == "Ann"
        assert review.lock_live(run, later + dt.timedelta(seconds=119))


def test_claim_of_a_live_lock_by_another_editor_names_the_holder(session_factory):
    with session_factory() as session:
        run = make_run(session)
        review.claim(session, PROJECT, run.id, 7, "Ann", NOW)
        error = refused(review.claim, session, PROJECT, run.id, 8, "Bob", NOW + dt.timedelta(seconds=119))
        assert (error.status, error.message, error.editor) == (409, review.HELD, {"id": 7, "name": "Ann"})
        assert review.lock_view(run, 8, NOW) == {"editor_id": 7, "editor_name": "Ann",
                                                 "until": (NOW + dt.timedelta(seconds=120)).isoformat(), "mine": False}


def test_claim_after_expiry_moves_the_lock_and_drops_the_old_name(session_factory):
    with session_factory() as session:
        run = make_run(session)
        review.claim(session, PROJECT, run.id, 7, "Ann", NOW)
        review.claim(session, PROJECT, run.id, 8, None, NOW + dt.timedelta(seconds=120))
        assert (run.review_editor_id, run.review_editor_name) == (8, "User 8")


def test_claim_without_a_name_on_a_free_lock_stores_the_editor_label(session_factory):
    with session_factory() as session:
        run = make_run(session)
        review.claim(session, PROJECT, run.id, 7, None, NOW)
        assert (run.review_editor_id, run.review_editor_name) == (7, review.editor_label(7))
        assert review.editor_label(7) == "User 7"


def test_claim_by_a_live_holder_with_no_stored_name_stores_the_editor_label(session_factory):
    with session_factory() as session:
        run = make_run(session, review_editor_id=7, review_editor_name=None, review_lock_until=NOW + dt.timedelta(seconds=30))
        review.claim(session, PROJECT, run.id, 7, None, NOW)
        assert run.review_editor_name == "User 7"


def test_claim_with_a_name_replaces_the_label_of_a_live_holder(session_factory):
    with session_factory() as session:
        run = make_run(session, review_editor_id=7, review_editor_name="User 7",
                       review_lock_until=NOW + dt.timedelta(seconds=30))
        review.claim(session, PROJECT, run.id, 7, "Ann", NOW)
        assert run.review_editor_name == "Ann"


def test_claim_reads_the_lock_from_the_database_not_from_a_loaded_row(session_factory):
    with session_factory() as session:
        run = make_run(session)
        session.commit()
        with session_factory() as other:
            review.claim(other, PROJECT, run.id, 7, "Ann", NOW)
            other.commit()
        assert run.review_editor_id is None          # the loaded copy is stale on purpose
        assert refused(review.claim, session, PROJECT, run.id, 8, "Bob", NOW).status == 409


@pytest.mark.parametrize("status", [lifecycle.CHECKING_CONFIG, lifecycle.FINISHED, lifecycle.CANCELLED])
def test_claim_outside_review_is_refused_as_confirmed(session_factory, status):
    with session_factory() as session:
        run = make_run(session, status=status)
        error = refused(review.claim, session, PROJECT, run.id, 7, "Ann", NOW)
        assert (error.status, error.message) == (409, review.CONFIRMED)


def test_claim_of_a_run_of_another_project_is_not_found(session_factory):
    with session_factory() as session:
        run = make_run(session, project=2)
        assert refused(review.claim, session, PROJECT, run.id, 7, "Ann", NOW).status == 404


def test_lock_view_is_empty_after_the_deadline(session_factory):
    with session_factory() as session:
        run = make_run(session)
        review.claim(session, PROJECT, run.id, 7, "Ann", NOW)
        assert review.lock_view(run, 7, NOW + dt.timedelta(seconds=120)) == {
            "editor_id": None, "editor_name": None, "until": None, "mine": False}


@pytest.mark.parametrize("until", [None, NOW - dt.timedelta(seconds=1)], ids=["no-deadline", "past-deadline"])
def test_lock_view_hides_a_left_over_holder_when_the_lock_is_not_live(until):
    run = Run(review_editor_id=7, review_editor_name="Ann", review_lock_until=until)
    assert review.lock_view(run, 7, NOW) == {"editor_id": None, "editor_name": None, "until": None, "mine": False}


def test_release_drops_only_the_callers_lock(session_factory):
    with session_factory() as session:
        run = make_run(session)
        review.claim(session, PROJECT, run.id, 7, "Ann", NOW)
        assert review.release(session, PROJECT, run.id, 8) is False
        assert run.review_editor_id == 7
        assert review.release(session, PROJECT, run.id, 7) is True
        assert (run.review_editor_id, run.review_editor_name, run.review_lock_until) == (None, None, None)
        assert review.release(session, PROJECT, run.id, 7) is False


def test_confirm_is_refused_while_another_editor_holds_the_lock(session_factory):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1)
        review.claim(session, PROJECT, run.id, 7, "Ann", NOW)
        error = refused(review.confirm_check, session, PROJECT, run, 8, NOW, 0)
        assert (error.status, error.editor) == (409, {"id": 7, "name": "Ann"})


@pytest.mark.parametrize("seen, status", [(None, 400), (1, 409), (0, None)], ids=["missing", "stale", "current"])
def test_confirm_checks_the_revision_and_never_adds_to_it(session_factory, seen, status):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1)
        if status is None:
            review.confirm_check(session, PROJECT, run, 7, NOW, seen)
        else:
            error = refused(review.confirm_check, session, PROJECT, run, 7, NOW, seen)
            assert (error.status, error.revision) == (status, 0 if status == 409 else None)
        assert run.review_revision == 0


@pytest.mark.parametrize("caller, at", [(7, NOW), (8, NOW + dt.timedelta(seconds=120))], ids=["holder", "expired"])
def test_confirm_clears_the_lock(session_factory, caller, at):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1)
        review.claim(session, PROJECT, run.id, 7, "Ann", NOW)
        review.confirm_check(session, PROJECT, run, caller, at, 0)
        assert (run.review_editor_id, run.review_editor_name, run.review_lock_until) == (None, None, None)


@pytest.mark.parametrize("rows", [0, 1], ids=["no-rows", "all-excluded"])
def test_confirm_with_no_question_left_is_refused(session_factory, rows):
    with session_factory() as session:
        run = make_run(session)
        if rows:
            make_row(session, run, 1, excluded_by_user=True)
        error = refused(review.confirm_check, session, PROJECT, run, 7, NOW, 0)
        assert (error.status, error.message) == (409, "no question left to answer")


# ------------------------------------------------------------------ reads


def test_summary_counts_only_the_questions_that_will_be_answered(session_factory):
    with session_factory() as session:
        run = make_run(session, language="hu", review_group_contexts={"A": [3]})
        first = make_row(session, run, 1, group="A")
        make_row(session, run, 2, group="B", excluded_by_user=True)
        make_row(session, run, 3, group="A", file=DOCX, duplicate_of_id=first.id)
        make_row(session, run, 4, group=None)
        other = make_run(session)
        make_row(session, other, 1, group="C", file="other.xlsx")
        # Row 2 is excluded: it is in the excluded count and in no other count. The filter lists keep its group.
        assert review.summary(session, PROJECT, run) == {
            "summary": {"questions": 3, "groups": 1, "files": 2, "excluded": 1, "duplicates": 1, "language": "hu"},
            "groups": ["A", "B"], "files": [XLSX, DOCX], "group_contexts": {"A": [3]},
            "group_context_ids": {"A": []},          # no version 3 is stored, so it names no context
        }


def test_summary_shows_the_review_language_before_the_run_language(session_factory):
    with session_factory() as session:
        run = make_run(session, language="hu", review_language="fr")
        assert review.summary(session, PROJECT, run)["summary"]["language"] == "fr"
        assert run.language == "hu"
        only_review = make_run(session, review_language="fr")
        assert review.summary(session, PROJECT, only_review)["summary"]["language"] == "fr"


def test_summary_counts_a_file_only_when_one_of_its_rows_is_answered(session_factory):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1, group="A", excluded_by_user=True)
        make_row(session, run, 2, group="A", file=DOCX, excluded_by_user=True)
        assert review.summary(session, PROJECT, run)["summary"] == {
            "questions": 0, "groups": 0, "files": 0, "excluded": 2, "duplicates": 0, "language": None}


def test_summary_names_the_context_of_each_group_version_old_and_deleted_ones_too(session_factory):
    with session_factory() as session:
        run = make_run(session)
        policy = make_context(session, "Policy")
        old = version_of(session, policy)
        new = edit_context(session, policy, "Policy, second text")
        glossary = make_context(session, "Glossary")
        gone = version_of(session, glossary)
        contexts.soft_delete_context(session, glossary)
        foreign = contexts.create_context(session, 2, 7, {"name": "Foreign", "text": "other project"})
        theirs = contexts.current_version_ids(session, 2, [foreign.id])[foreign.id]
        stored = {"A": [gone, old, theirs], "Prüfung\n2": [new]}
        run.review_group_contexts = stored
        session.flush()
        found = review.summary(session, PROJECT, run)
        assert gone != glossary.id and new != policy.id          # a version id is not a context id
        assert found["group_context_ids"] == {"A": [glossary.id, policy.id], "Prüfung\n2": [policy.id]}
        assert found["group_contexts"] == stored


def test_summary_of_a_run_without_rows_is_zero(session_factory):
    with session_factory() as session:
        run = make_run(session)
        assert review.summary(session, PROJECT, run)["summary"] == {
            "questions": 0, "groups": 0, "files": 0, "excluded": 0, "duplicates": 0, "language": None}


def test_summary_orders_the_file_names_by_the_selected_expression_on_postgresql(session_factory):
    statements = []
    with session_factory() as session:
        run = make_run(session)
        event.listen(session, "do_orm_execute", lambda state: statements.append(state.statement))
        review.summary(session, PROJECT, run)
    compiled = [str(s.compile(dialect=psycopg.dialect())) for s in statements]
    [files] = [sql for sql in compiled if "location ->>" in sql and "ORDER BY" in sql]
    selected = files.split("SELECT DISTINCT ", 1)[1].split(" AS anon", 1)[0]
    ordered = files.split("ORDER BY ", 1)[1].strip()
    # PostgreSQL takes the label or the very same expression; a second bind parameter makes it another expression.
    assert ordered in (selected, "anon_1"), files
    assert files.count("location ->> %(location_1)s") == files.count("location ->>"), files


def test_list_pages_in_ordinal_order_with_the_total(session_factory):
    with session_factory() as session:
        run = make_run(session)
        for ordinal in (3, 1, 2):
            make_row(session, run, ordinal, text=f"Q{ordinal}")
        page = review.list_questions(session, PROJECT, run, limit=2, offset=1)
        assert ([r.text_original for r in page["items"]], page["total"]) == (["Q2", "Q3"], 3)
        assert review.list_questions(session, PROJECT, run, limit=2, offset=3)["items"] == []


def test_list_filters_by_group_file_duplicates_and_excluded(session_factory):
    with session_factory() as session:
        run = make_run(session)
        first = make_row(session, run, 1, text="a", group="A")
        make_row(session, run, 2, text="b", group="B", file=DOCX)
        make_row(session, run, 3, text="c", group="A", duplicate_of_id=first.id)
        make_row(session, run, 4, text="d", excluded_by_user=True)

        def texts(**filters):
            return [r.text_original for r in review.list_questions(session, PROJECT, run, limit=50, offset=0,
                                                                   **filters)["items"]]
        assert texts(group="A") == ["a", "c"]
        assert texts(file=DOCX) == ["b"]
        assert texts(duplicates=True) == ["c"]
        assert texts(excluded=True) == ["d"]
        assert texts(group="A", duplicates=True) == ["c"]


@pytest.mark.parametrize("q, found", [
    ("50%", ["Is 50% of data kept?"]),
    ("a_b", ["Name a_b here"]),
    ("ÉLET", ["Az élet szép?"]),
    ("4.1", ["Plain"]),
    ("zzz", []),
], ids=["percent", "underscore", "non-ascii-case", "number", "none"])
def test_list_search_matches_text_and_number_literally(session_factory, q, found):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1, text="Is 50% of data kept?")
        make_row(session, run, 2, text="Is 500 of data kept?")
        make_row(session, run, 3, text="Name a_b here")
        make_row(session, run, 4, text="Name axb here")
        make_row(session, run, 5, text="Az élet szép?")
        make_row(session, run, 6, text="Plain", number="4.1")
        if q == "ÉLET" and session.get_bind().dialect.name == "sqlite":
            pytest.skip("SQLite lower() folds ASCII only; PostgreSQL folds every letter")
        items = review.list_questions(session, PROJECT, run, limit=50, offset=0, q=q)["items"]
        assert [r.text_original for r in items] == found


def test_list_reads_only_rows_of_the_run_and_project(session_factory):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1, text="mine")
        make_row(session, make_run(session), 1, text="other run")
        assert [r.text_original for r in review.list_questions(session, PROJECT, run, limit=50, offset=0)["items"]] \
            == ["mine"]


def test_list_names_the_distinct_contexts_of_each_row_old_and_deleted_ones_too(session_factory):
    with session_factory() as session:
        run = make_run(session)
        policy = make_context(session, "Policy")
        old = version_of(session, policy)
        new = edit_context(session, policy, "Policy, second text")
        glossary = make_context(session, "Glossary")
        gone = version_of(session, glossary)
        contexts.soft_delete_context(session, glossary)
        foreign = contexts.create_context(session, 2, 7, {"name": "Foreign", "text": "other project"})
        theirs = contexts.current_version_ids(session, 2, [foreign.id])[foreign.id]
        make_row(session, run, 1, context_version_ids=[gone, old, theirs, new, gone, 999])
        make_row(session, run, 2, context_version_ids=[new])
        make_row(session, run, 3)
        make_row(session, run, 4, context_version_ids=[999])
        assert gone != glossary.id and new != policy.id          # a version id is not a context id
        rows = review.list_questions(session, PROJECT, run, limit=50, offset=0)["items"]
        assert [r.context_ids for r in rows] == [[glossary.id, policy.id], [policy.id], [], []]
        assert rows[0].context_version_ids == [gone, old, theirs, new, gone, 999]
        assert review.list_questions(session, PROJECT, run, limit=50, offset=4)["items"] == []


# ------------------------------------------------------------------ edit


def test_edit_text_writes_the_original_and_drops_the_translation(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text="Old?", text_english="Old in English?")
        review.edit_question(session, PROJECT, run, row.id, {"text": "  New?  "})
        assert (row.text_original, row.text_english, row.review_state) == ("New?", None, "edited")


def test_edit_number_is_no_longer_generated(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, number="gen-1", number_generated=True)
        review.edit_question(session, PROJECT, run, row.id, {"number": "4.1"})
        assert (row.client_number, row.number_generated) == ("4.1", False)


@pytest.mark.parametrize("text", ["Old?", "  Old?  ", "Old?\t"], ids=["same", "edge-spaces", "edge-tab"])
def test_edit_with_the_same_text_keeps_the_translation_and_the_state(session_factory, text):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text="Old?", text_english="Old in English?")
        assert review.edit_question(session, PROJECT, run, row.id, {"text": text}) is row
        assert (row.text_original, row.text_english, row.review_state) == ("Old?", "Old in English?", "extracted")


def test_edit_with_a_text_of_another_case_is_a_new_text(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text="Old?", text_english="Old in English?")
        review.edit_question(session, PROJECT, run, row.id, {"text": "OLD?"})
        assert (row.text_original, row.text_english, row.review_state) == ("OLD?", None, "edited")


def test_edit_of_the_number_only_keeps_the_translation_and_marks_the_row_edited(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text="Old?", number="gen-1", number_generated=True,
                       text_english="Old in English?")
        review.edit_question(session, PROJECT, run, row.id, {"number": "4.1"})
        assert (row.text_english, row.review_state, row.number_generated) == ("Old in English?", "edited", False)


def test_edit_with_the_stored_number_changes_nothing(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, number="gen-1", number_generated=True)
        review.edit_question(session, PROJECT, run, row.id, {"number": " gen-1 "})
        assert (row.client_number, row.number_generated, row.review_state) == ("gen-1", True, "extracted")


def test_edit_of_the_text_and_the_stored_number_marks_only_the_text_as_changed(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text="Old?", number="gen-1", number_generated=True, text_english="Old?")
        review.edit_question(session, PROJECT, run, row.id, {"text": "New?", "number": "gen-1"})
        assert (row.text_original, row.text_english, row.number_generated, row.review_state) == (
            "New?", None, True, "edited")


def test_edit_with_the_same_text_and_a_new_number_keeps_the_translation(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text="Old?", number="1", text_english="Old in English?")
        review.edit_question(session, PROJECT, run, row.id, {"text": "Old?", "number": "2"})
        assert (row.text_english, row.client_number, row.review_state) == ("Old in English?", "2", "edited")


def test_edit_keeps_a_multibyte_text_of_exactly_the_limit(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1)
        text = "é" * 3999 + "😀"
        review.edit_question(session, PROJECT, run, row.id, {"text": text})
        assert row.text_original == text


@pytest.mark.parametrize("body, message", [
    ({}, "nothing to change"),
    ({"text": ""}, "text is 1 to 4000 characters"),
    ({"text": "   "}, "text is 1 to 4000 characters"),
    ({"text": "x" * 4001}, "text is 1 to 4000 characters"),
    ({"text": "a\x00b"}, "text is text without control characters"),
    ({"text": "\x01\x92"}, "text is 1 to 4000 characters"),
    ({"text": ["a"]}, "text is text without control characters"),
    ({"text": None}, "text is text without control characters"),
    ({"number": "1" * 65}, "number is 1 to 64 characters"),
    ({"number": ""}, "number is 1 to 64 characters"),
    ({"number": "4.\n1"}, "number is text without control characters"),
    ({"number": 4}, "number is text without control characters"),
    ({"group": "Access"}, "body must be an object with number, text"),
    ({"group": None}, "body must be an object with number, text"),
    ({"text": "New?", "group": "Access"}, "body must be an object with number, text"),
    ({"other": 1}, "body must be an object with number, text"),
    (["text"], "body must be an object with number, text"),
], ids=["empty-body", "empty-text", "blank-text", "text-over-cap", "nul", "only-controls", "list-text", "null-text",
        "number-over-cap", "empty-number", "number-control", "int-number", "group", "null-group", "group-with-text",
        "unknown-key", "list-body"])
def test_edit_refuses_bad_input_and_changes_nothing(session_factory, body, message):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text="Keep?")
        error = refused(review.edit_question, session, PROJECT, run, row.id, body)
        assert (error.status, error.message) == (400, message)
        assert (row.text_original, row.review_state) == ("Keep?", "extracted")


@pytest.mark.parametrize("bad", [chr(0xD800), chr(0xDFFF), chr(0xFFFE), chr(0xFFFF)],
                         ids=["high-surrogate", "low-surrogate", "u-fffe", "u-ffff"])
@pytest.mark.parametrize("write", [
    lambda s, run, row, bad: review.edit_question(s, PROJECT, run, row.id, {"text": f"a{bad}"}),
    lambda s, run, row, bad: review.edit_question(s, PROJECT, run, row.id, {"number": f"1{bad}"}),
    lambda s, run, row, bad: review.add_question(s, PROJECT, run, {"after_id": row.id, "text": f"{bad}a"}),
    lambda s, run, row, bad: review.add_question(s, PROJECT, run, {"after_id": row.id, "text": "a", "number": bad}),
    lambda s, run, row, bad: review.split_question(s, PROJECT, run, {"id": row.id, "texts": ["a", f"b{bad}"]}),
], ids=["edit-text", "edit-number", "add-text", "add-number", "split-text"])
def test_writes_refuse_characters_the_database_or_the_workbook_cannot_take(session_factory, write, bad):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text="Keep?")
        assert refused(write, session, run, row, bad).status == 400
        assert [r.text_original for r in rows_of(session, run)] == ["Keep?"]


def test_edit_keeps_the_characters_next_to_the_refused_ones(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1)
        text = "".join(chr(code) for code in (0xD7FF, 0xE000, 0xFFFD, 0x1FFFF))
        review.edit_question(session, PROJECT, run, row.id, {"text": text})
        assert row.text_original == text


def test_edit_keeps_tabs_and_line_breaks_in_the_text(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1)
        review.edit_question(session, PROJECT, run, row.id, {"text": "a\tb\r\nc"})
        assert row.text_original == "a\tb\r\nc"


@pytest.mark.parametrize("code", [0x01, 0x0B, 0x1F, 0x7F, 0x80, 0x92, 0x9F],
                         ids=["first-c0", "vertical-tab", "last-c0", "delete", "first-c1", "cp1252-quote", "last-c1"])
def test_writes_turn_a_hidden_control_character_of_the_text_into_a_space(session_factory, code):
    stored = f"Who{chr(code)}logs?"
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text=stored)
        review.edit_question(session, PROJECT, run, row.id, {"text": f"{stored} Why?"})
        assert row.text_original == "Who logs? Why?"
        added = review.add_question(session, PROJECT, run, {"after_id": row.id, "text": stored})
        assert added.text_original == "Who logs?"
        parts = review.split_question(session, PROJECT, run,
                                      {"id": row.id, "texts": [stored, f"{chr(code)}Why{chr(code)}now?{chr(code)}"]})
        assert [r.text_original for r in parts] == ["Who logs?", "Why now?"]


def test_edit_of_a_row_of_another_run_is_not_found(session_factory):
    with session_factory() as session:
        run = make_run(session)
        foreign = make_row(session, make_run(session), 1)
        assert refused(review.edit_question, session, PROJECT, run, foreign.id, {"text": "x"}).status == 404


def test_edit_of_the_text_and_the_number_keeps_the_group(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, group="A")
        review.edit_question(session, PROJECT, run, row.id, {"text": "New?", "number": "9"})
        assert row.group == "A"


# ------------------------------------------------------------------ numbers and order


@pytest.mark.parametrize("numbers, expected", [
    ([], "gen-1"),
    (["gen-1", "gen-2"], "gen-3"),
    (["gen-9", "gen-10"], "gen-11"),
    (["gen-x", "GEN-40", "gen-", "4.1", None], "gen-1"),
], ids=["none", "two", "numeric-not-text-order", "not-generated"])
def test_next_generated_number_is_one_past_the_highest(session_factory, numbers, expected):
    with session_factory() as session:
        run = make_run(session)
        for ordinal, number in enumerate(numbers, 1):
            make_row(session, run, ordinal, number=number)
        make_row(session, make_run(session), 1, number="gen-99")
        assert review.next_generated_number(session, PROJECT, run) == expected


def test_shift_ordinals_moves_only_rows_after_the_anchor(session_factory):
    with session_factory() as session:
        run = make_run(session)
        for ordinal in (1, 2, 3, 5):
            make_row(session, run, ordinal, text=f"Q{ordinal}")
        other = make_row(session, make_run(session), 2, text="other")
        review.shift_ordinals(session, PROJECT, run, 2, step=2)
        session.commit()
        assert [(r.text_original, r.ordinal) for r in rows_of(session, run)] == [
            ("Q1", 1), ("Q2", 2), ("Q3", 5), ("Q5", 7)]
        assert other.ordinal == 2


@pytest.mark.parametrize("after", [0, 3], ids=["before-first", "after-last"])
def test_shift_ordinals_at_the_ends(session_factory, after):
    with session_factory() as session:
        run = make_run(session)
        for ordinal in (1, 2, 3):
            make_row(session, run, ordinal)
        review.shift_ordinals(session, PROJECT, run, after)
        session.commit()
        expected = [2, 3, 4] if after == 0 else [1, 2, 3]
        assert [r.ordinal for r in rows_of(session, run)] == expected


# ------------------------------------------------------------------ add


def test_add_after_a_row_copies_its_place_and_generates_a_number(session_factory):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1, text="one", number="gen-4")
        anchor = make_row(session, run, 2, text="two", sheet="Access", group="G", file_context="File note")
        make_row(session, run, 3, text="three")
        added = review.add_question(session, PROJECT, run, {"after_id": anchor.id, "text": "new"})
        session.commit()
        assert [r.text_original for r in rows_of(session, run)] == ["one", "two", "new", "three"]
        assert (added.client_number, added.number_generated, added.review_state) == ("gen-5", True, "added")
        assert (added.group, added.file_context, added.location) == (
            "G", "File note", {"file": XLSX, "sheet": "Access", "row": None})


def test_add_with_a_number_from_the_body_takes_the_group_of_the_anchor(session_factory):
    with session_factory() as session:
        run = make_run(session)
        anchor = make_row(session, run, 1, group="G")
        added = review.add_question(session, PROJECT, run, {"after_id": anchor.id, "text": "new", "number": "7.2"})
        assert (added.client_number, added.number_generated, added.group, added.ordinal) == ("7.2", False, "G", 2)


@pytest.mark.parametrize("group", ["H", "", None], ids=["name", "empty", "null"])
def test_add_refuses_a_group_in_the_body(session_factory, group):
    with session_factory() as session:
        run = make_run(session)
        anchor = make_row(session, run, 1, group="G")
        error = refused(review.add_question, session, PROJECT, run, {"after_id": anchor.id, "text": "new", "group": group})
        assert (error.status, error.message) == (400, "body must be an object with after_id, number, text")
        assert [r.text_original for r in rows_of(session, run)] == ["Q?"]


@pytest.mark.parametrize("body, status", [
    ({"text": "x"}, 400),
    ({"after_id": True, "text": "x"}, 400),
    ({"after_id": "1", "text": "x"}, 400),
    ({"after_id": 0, "text": "x"}, 400),
    ({"after_id": 2**31, "text": "x"}, 400),
    ({"after_id": 999, "text": "x"}, 404),
], ids=["no-anchor", "bool-id", "text-id", "zero-id", "id-over-cap", "unknown-id"])
def test_add_refuses_a_bad_anchor(session_factory, body, status):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1)
        assert refused(review.add_question, session, PROJECT, run, body).status == status
        assert len(rows_of(session, run)) == 1


# ------------------------------------------------------------------ delete and exclude


def test_delete_removes_rows_and_clears_marks_that_point_at_them(session_factory):
    with session_factory() as session:
        run = make_run(session)
        first = make_row(session, run, 1, text="first")
        dupe = make_row(session, run, 2, text="dupe", duplicate_of_id=first.id)
        make_row(session, run, 3, text="third")
        assert review.delete_questions(session, PROJECT, run, {"ids": [first.id]}) == 1
        session.commit()
        assert [r.text_original for r in rows_of(session, run)] == ["dupe", "third"]
        assert dupe.duplicate_of_id is None


@pytest.mark.parametrize("ids, status", [
    ([], 400), ("1", 400), ([1, 1], 400), (list(range(1, 202)), 400), ([None], 400), ([999], 404),
], ids=["empty", "text", "duplicate", "over-cap", "none-item", "unknown"])
def test_delete_refuses_bad_ids_and_deletes_nothing(session_factory, ids, status):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1)
        assert refused(review.delete_questions, session, PROJECT, run, {"ids": ids}).status == status
        assert len(rows_of(session, run)) == 1


def test_delete_with_an_id_of_another_run_deletes_nothing(session_factory):
    with session_factory() as session:
        run = make_run(session)
        mine = make_row(session, run, 1)
        foreign = make_row(session, make_run(session), 1)
        assert refused(review.delete_questions, session, PROJECT, run, {"ids": [mine.id, foreign.id]}).status == 404
        session.commit()
        assert len(session.execute(select(RunQuestion)).scalars().all()) == 2


def test_exclude_and_include_flip_the_flag(session_factory):
    with session_factory() as session:
        run = make_run(session)
        rows = [make_row(session, run, i) for i in (1, 2, 3)]
        ids = [rows[0].id, rows[2].id]
        assert review.set_excluded(session, PROJECT, run, {"ids": ids}, True) == 2
        assert [r.excluded_by_user for r in rows] == [True, False, True]
        assert review.set_excluded(session, PROJECT, run, {"ids": ids[:1]}, False) == 1
        assert [r.excluded_by_user for r in rows] == [False, False, True]


def test_ids_take_the_cap_of_one_page(session_factory):
    with session_factory() as session:
        run = make_run(session)
        rows = [make_row(session, run, i) for i in range(1, 201)]
        assert review.set_excluded(session, PROJECT, run, {"ids": [r.id for r in rows]}, True) == 200


# ------------------------------------------------------------------ merge


def test_merge_of_excel_rows_in_one_sheet_across_groups(session_factory):
    with session_factory() as session:
        run = make_run(session)
        second = make_row(session, run, 2, text="Second", number="1.2", group="B")
        first = make_row(session, run, 1, text="First", number="1.1", group="A", note="Check scope",
                         text_english="First in English", context_version_ids=[1, 2])
        dupe = make_row(session, run, 3, text="Third", number="1.3", group="A", duplicate_of_id=second.id)
        second.context_version_ids = [2, 3]
        merged = review.merge_questions(session, PROJECT, run, {"ids": [second.id, first.id]})
        session.commit()
        assert merged.id == first.id
        assert (merged.text_original, merged.text_english, merged.client_number) == ("First\n\nSecond", None, "1.1")
        assert merged.note == "Check scope\nMerged numbers: 1.2"
        assert (merged.context_version_ids, merged.review_state) == ([1, 2, 3], "merged")
        assert [r.id for r in rows_of(session, run)] == [first.id, dupe.id]
        assert dupe.duplicate_of_id is None


def test_merge_of_excel_rows_in_two_sheets_is_refused(session_factory):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1, sheet="One")
        b = make_row(session, run, 2, sheet="Two")
        error = refused(review.merge_questions, session, PROJECT, run, {"ids": [a.id, b.id]})
        assert (error.status, error.message) == (400, "rows must be in one file and sheet")
        assert len(rows_of(session, run)) == 2


def test_merge_of_rows_in_two_files_is_refused(session_factory):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1, file=XLSX)
        b = make_row(session, run, 2, file="other.xlsx")
        assert refused(review.merge_questions, session, PROJECT, run, {"ids": [a.id, b.id]}).message == \
            "rows must be in one file and sheet"


def test_merge_of_word_rows_in_one_group_across_text_and_table(session_factory):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1, text="Intro", file=DOCX, sheet="Text", group="Access", number="2")
        b = make_row(session, run, 2, text="Row", file=DOCX, sheet="Table 1", group="Access")
        merged = review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id]})
        assert (merged.text_original, merged.client_number, merged.note) == ("Intro\n\nRow", "2", None)


def test_merge_of_word_rows_in_two_groups_of_one_table_is_refused(session_factory):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1, file=DOCX, sheet="Table 1", group="Access")
        b = make_row(session, run, 2, file=DOCX, sheet="Table 1", group="Backup")
        error = refused(review.merge_questions, session, PROJECT, run, {"ids": [a.id, b.id]})
        assert (error.status, error.message) == (400, "rows must be in one file and group")


@pytest.mark.parametrize("flags", [(True, False), (False, True)], ids=["excluded-first", "included-first"])
def test_merge_of_an_excluded_and_an_included_row_is_refused_until_both_match(session_factory, flags):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1, text="First", number="1", note="Kept", excluded_by_user=flags[0])
        b = make_row(session, run, 2, text="Second", number="2", excluded_by_user=flags[1])
        ids = {"ids": [a.id, b.id]}
        error = refused(review.merge_questions, session, PROJECT, run, ids)
        assert (error.status, error.message) == (
            400, "include or exclude the rows first: excluded and included rows cannot be merged")
        session.expire_all()
        assert [(r.text_original, r.excluded_by_user, r.note, r.review_state) for r in rows_of(session, run)] == [
            ("First", flags[0], "Kept", "extracted"), ("Second", flags[1], None, "extracted")]
        review.set_excluded(session, PROJECT, run, ids, flags[0])
        merged = review.merge_questions(session, PROJECT, run, ids)
        assert (merged.text_original, merged.excluded_by_user) == ("First\n\nSecond", flags[0])
        assert len(rows_of(session, run)) == 1


def test_merge_with_an_upper_case_suffix_follows_the_file_type(session_factory):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1, file="POLICY.DOCX", sheet="Table 1", group="G")
        b = make_row(session, run, 2, file="POLICY.DOCX", sheet="Table 2", group="G")
        assert review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id]}).id == a.id


def test_merge_of_another_file_type_is_refused(session_factory):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1, file="notes.pdf")
        b = make_row(session, run, 2, file="notes.pdf")
        assert refused(review.merge_questions, session, PROJECT, run, {"ids": [a.id, b.id]}).message == \
            "these rows cannot be merged"


@pytest.mark.parametrize("first, second, ok", [
    (1999, 1999, True),       # 1999 + 2 + 1999 = 4000
    (2000, 1999, False),
], ids=["at-cap", "one-over-cap"])
def test_merge_text_limit_counts_the_blank_line(session_factory, first, second, ok):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1, text="a" * first)
        b = make_row(session, run, 2, text="b" * second)
        if ok:
            assert len(review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id]}).text_original) == 4000
        else:
            error = refused(review.merge_questions, session, PROJECT, run, {"ids": [a.id, b.id]})
            assert (error.status, error.message) == (400, "the merged text is too long")
            assert len(rows_of(session, run)) == 2


@pytest.mark.parametrize("last, ok", [(21, True), (22, False)], ids=["at-cap", "one-over-cap"])
def test_merge_unites_contexts_up_to_the_limit(session_factory, last, ok):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1, context_version_ids=list(range(1, 15)))
        b = make_row(session, run, 2, context_version_ids=list(range(10, last)))
        if ok:
            merged = review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id]})
            assert merged.context_version_ids == list(range(1, 21))
        else:
            assert refused(review.merge_questions, session, PROJECT, run, {"ids": [a.id, b.id]}).status == 400
            assert len(rows_of(session, run)) == 2


def test_merge_needs_two_rows(session_factory):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1)
        assert refused(review.merge_questions, session, PROJECT, run, {"ids": [a.id]}).status == 400


def test_merge_without_other_numbers_adds_no_note_line(session_factory):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1, number="1")
        b = make_row(session, run, 2, number=None)
        assert review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id]}).note is None


def test_merge_keeps_the_notes_of_all_rows_in_ordinal_order(session_factory):
    with session_factory() as session:
        run = make_run(session)
        c = make_row(session, run, 3, number="1.3", note="Prüfung der Größe")
        a = make_row(session, run, 1, number="1.1", note="First note")
        b = make_row(session, run, 2, number="1.2", note="Second note")
        merged = review.merge_questions(session, PROJECT, run, {"ids": [c.id, b.id, a.id]})
        assert merged.note == "First note\nSecond note\nPrüfung der Größe\nMerged numbers: 1.2, 1.3"


@pytest.mark.parametrize("empty", [None, "", "  \n "], ids=["none", "empty", "blank"])
def test_merge_skips_empty_notes(session_factory, empty):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1, number="1", note=empty)
        b = make_row(session, run, 2, number="2", note="Kept")
        c = make_row(session, run, 3, number="3", note=empty)
        merged = review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id, c.id]})
        assert merged.note == "Kept\nMerged numbers: 2, 3"


def test_repeated_merge_keeps_the_earlier_merged_number(session_factory):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1, number="1")
        b = make_row(session, run, 2, number="2")
        c = make_row(session, run, 3, number="3")
        d = make_row(session, run, 4, number="4")
        review.merge_questions(session, PROJECT, run, {"ids": [c.id, d.id]})
        review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id]})
        merged = review.merge_questions(session, PROJECT, run, {"ids": [a.id, c.id]})
        assert merged.note == "Merged numbers: 2\nMerged numbers: 4\nMerged numbers: 3"
        assert [r.id for r in rows_of(session, run)] == [a.id]


# ------------------------------------------------------------------ split


def test_split_keeps_the_number_and_adds_a_generated_row(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text="A and B?", number="3.1", group="G", file_context="ctx",
                       text_english="A and B in English?", context_version_ids=[5], excluded_by_user=True)
        make_row(session, run, 2, text="Next", number="gen-2")
        first, second = review.split_question(session, PROJECT, run, {"id": row.id, "texts": ["A?", "B?"]})
        session.commit()
        assert [r.text_original for r in rows_of(session, run)] == ["A?", "B?", "Next"]
        assert (first.client_number, first.number_generated, first.text_english, first.review_state) == (
            "3.1", False, None, "split")
        assert (second.client_number, second.number_generated, second.review_state) == ("gen-3", True, "split")
        assert (second.group, second.file_context, second.location) == (
            "G", "ctx", {"file": XLSX, "sheet": "Sheet1", "row": None})
        assert (second.context_version_ids, second.excluded_by_user) == ([5], True)


def test_split_that_keeps_the_first_text_keeps_its_translation(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text="Old?", text_english="Old in English?")
        first, second = review.split_question(session, PROJECT, run, {"id": row.id, "texts": ["Old?", "More?"]})
        assert (first.text_original, first.text_english, first.review_state) == ("Old?", "Old in English?", "split")
        assert second.text_english is None


@pytest.mark.parametrize("texts", [["only"], ["a", "b", "c"], "a b", ["a", ""], ["a", "x" * 4001], ["a", None]],
                         ids=["one", "three", "text", "empty", "over-cap", "none"])
def test_split_refuses_bad_texts(session_factory, texts):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text="Keep")
        assert refused(review.split_question, session, PROJECT, run, {"id": row.id, "texts": texts}).status == 400
        assert [r.text_original for r in rows_of(session, run)] == ["Keep"]


# ------------------------------------------------------------------ contexts


def make_context(session, name):
    return contexts.create_context(session, PROJECT, 7, {"name": name, "text": f"{name} text"})


def version_of(session, context):
    return contexts.current_version_ids(session, PROJECT, [context.id])[context.id]


def test_row_contexts_add_to_each_row_without_duplicates(session_factory):
    with session_factory() as session:
        run = make_run(session)
        glossary, policy = make_context(session, "Glossary"), make_context(session, "Policy")
        g, p = version_of(session, glossary), version_of(session, policy)
        a = make_row(session, run, 1, context_version_ids=[g])
        b = make_row(session, run, 2)
        updated = review.add_row_contexts(session, PROJECT, run, {"ids": [a.id, b.id], "context_ids": [policy.id, glossary.id]})
        assert updated == 2
        assert (a.context_version_ids, b.context_version_ids) == ([g, p], [p, g])


def test_row_contexts_over_the_limit_name_the_row_and_change_nothing(session_factory):
    with session_factory() as session:
        run = make_run(session)
        extra = make_context(session, "Extra")
        a = make_row(session, run, 1)
        full = make_row(session, run, 2, number="9.9", context_version_ids=list(range(1000, 1020)))
        error = refused(review.add_row_contexts, session, PROJECT, run, {"ids": [a.id, full.id], "context_ids": [extra.id]})
        assert (error.status, error.message) == (400, "question 9.9 would have more than 20 contexts")
        assert a.context_version_ids == []


@pytest.mark.parametrize("context_ids", ["x", [0], [True], list(range(1, 22))], ids=["text", "zero", "bool", "over-cap"])
def test_row_contexts_refuse_bad_context_ids(session_factory, context_ids):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1)
        assert refused(review.add_row_contexts, session, PROJECT, run, {"ids": [a.id], "context_ids": context_ids}).status == 400


def test_row_contexts_refuse_a_deleted_context(session_factory):
    with session_factory() as session:
        run = make_run(session)
        gone = make_context(session, "Gone")
        contexts.soft_delete_context(session, gone)
        a = make_row(session, run, 1)
        error = refused(review.add_row_contexts, session, PROJECT, run, {"ids": [a.id], "context_ids": [gone.id]})
        assert (error.status, error.message) == (400, "unknown context")


def test_group_contexts_replace_the_list_of_the_group(session_factory):
    with session_factory() as session:
        run = make_run(session, review_group_contexts={"B": [1]})
        glossary, policy = make_context(session, "Glossary"), make_context(session, "Policy")
        make_row(session, run, 1, group="A")
        review.set_group_contexts(session, PROJECT, run, {"group": "A", "context_ids": [glossary.id]})
        result = review.set_group_contexts(session, PROJECT, run, {"group": "A", "context_ids": [policy.id]})
        session.commit()
        session.refresh(run)
        assert result == {"group": "A", "context_version_ids": [version_of(session, policy)]}
        assert run.review_group_contexts == {"B": [1], "A": [version_of(session, policy)]}


def test_group_contexts_with_an_empty_list_clear_the_group(session_factory):
    with session_factory() as session:
        run = make_run(session, review_group_contexts={"A": [1], "B": [2]})
        make_row(session, run, 1, group="A")
        review.set_group_contexts(session, PROJECT, run, {"group": "A", "context_ids": []})
        session.commit()
        session.refresh(run)
        assert run.review_group_contexts == {"B": [2]}


@pytest.mark.parametrize("group, status", [("Unknown", 404), ("", 400), (None, 400), (["A"], 400)],
                         ids=["unknown", "empty", "none", "list"])
def test_group_contexts_refuse_a_group_the_run_does_not_have(session_factory, group, status):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1, group="A")
        make_row(session, make_run(session), 1, group="Unknown")
        assert refused(review.set_group_contexts, session, PROJECT, run, {"group": group, "context_ids": []}).status \
            == status
        assert run.review_group_contexts == {}


# ------------------------------------------------------------------ group names as extraction stores them

# A Word heading with a line break, and a joined heading cut at the column width right after a space.
STORED_GROUPS = ["Access control\nand logging", "g" * 254 + " "]
STORED_IDS = ["line-break", "cut-at-a-space"]


@pytest.mark.parametrize("group", STORED_GROUPS, ids=STORED_IDS)
def test_group_contexts_take_a_stored_group_name_unchanged(session_factory, group):
    with session_factory() as session:
        run = make_run(session)
        policy = make_context(session, "Policy")
        make_row(session, run, 1, file=DOCX, group=group)
        result = review.set_group_contexts(session, PROJECT, run, {"group": group, "context_ids": [policy.id]})
        assert result["group"] == group
        assert run.review_group_contexts == {group: [version_of(session, policy)]}


@pytest.mark.parametrize("group, status", [
    ("A\x00", 400), ("A\ud800", 400), ("g" * 256, 400), (" A", 404), ("a", 404),
], ids=["nul", "surrogate", "over-cap", "not-trimmed", "other-case"])
def test_group_contexts_match_the_stored_name_exactly(session_factory, group, status):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1, group="A")
        assert refused(review.set_group_contexts, session, PROJECT, run, {"group": group, "context_ids": []}).status \
            == status


@pytest.mark.parametrize("group", STORED_GROUPS, ids=STORED_IDS)
def test_add_keeps_the_stored_group_of_the_anchor(session_factory, group):
    with session_factory() as session:
        run = make_run(session)
        anchor = make_row(session, run, 1, file=DOCX, group=group)
        added = review.add_question(session, PROJECT, run, {"after_id": anchor.id, "text": "new"})
        assert added.group == group


@pytest.mark.parametrize("group", STORED_GROUPS, ids=STORED_IDS)
def test_edit_keeps_the_stored_group(session_factory, group):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, file=DOCX, group=group)
        review.edit_question(session, PROJECT, run, row.id, {"text": "new"})
        assert row.group == group


# ------------------------------------------------------------------ merge keeps the file contexts


def test_merge_joins_the_distinct_file_contexts_in_ordinal_order(session_factory):
    with session_factory() as session:
        run = make_run(session)
        c = make_row(session, run, 3, file_context="Über die Größe")
        a = make_row(session, run, 1, file_context="Scope")
        b = make_row(session, run, 2, file_context="Scope")
        d = make_row(session, run, 4, file_context=" \n ")
        merged = review.merge_questions(session, PROJECT, run, {"ids": [d.id, c.id, b.id, a.id]})
        session.commit()
        assert merged.file_context == "Scope\n\nÜber die Größe"


def test_merge_takes_the_file_context_of_a_later_row(session_factory):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1)
        b = make_row(session, run, 2, file_context="Only here")
        assert review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id]}).file_context == "Only here"


def test_merge_without_file_contexts_leaves_none(session_factory):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1)
        b = make_row(session, run, 2, file_context="")
        assert review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id]}).file_context is None


# ------------------------------------------------------------------ the size limit of one question

LIMIT = 2000                                    # the smallest value the setting takes
HEADER = len("Question context:\n")


def make_sized_context(session, name, chars):
    return contexts.create_context(session, PROJECT, 7, {"name": name, "text": "é" * chars})


@pytest.mark.parametrize("over, ok", [(0, True), (1, False)], ids=["at-limit", "one-over-limit"])
def test_row_contexts_hold_the_size_limit_of_the_project(session_factory, over, ok):
    with session_factory() as session:
        set_setting(session, PROJECT, "context.max_chars_per_question", LIMIT, 7)
        run = make_run(session)
        big = make_sized_context(session, "Big", LIMIT - HEADER + over)
        a, b = make_row(session, run, 1, number="1"), make_row(session, run, 2, number="2")
        body = {"ids": [b.id, a.id], "context_ids": [big.id]}
        if ok:
            assert review.add_row_contexts(session, PROJECT, run, body) == 2
        else:
            error = refused(review.add_row_contexts, session, PROJECT, run, body)
            assert (error.status, error.message) == (
                400, "the question, run and file contexts of question 1 pass the size limit")
            assert (a.context_version_ids, b.context_version_ids) == ([], [])


@pytest.mark.parametrize("where", ["file", "run", "held"])
def test_row_contexts_count_every_block_of_the_row_and_change_no_row(session_factory, where):
    with session_factory() as session:
        set_setting(session, PROJECT, "context.max_chars_per_question", LIMIT, 7)
        run = make_run(session, extra_context="r" * 1500 if where == "run" else None)
        held = make_sized_context(session, "Held", 1500)
        extra = make_sized_context(session, "Extra", 600)
        a = make_row(session, run, 1, number="1", **({} if where == "run" else {"sheet": "S"}))
        full = make_row(session, run, 2, number="2",
                        file_context="f" * 1500 if where == "file" else None,
                        context_version_ids=[version_of(session, held)] if where == "held" else [])
        before = list(full.context_version_ids or [])
        error = refused(review.add_row_contexts, session, PROJECT, run,
                        {"ids": [a.id, full.id], "context_ids": [extra.id]})
        # The run context is part of every row, so there the first row is already over.
        assert f"of question {'1' if where == 'run' else '2'} pass the size limit" in error.message
        assert (a.context_version_ids or [], full.context_version_ids or []) == ([], before)


def test_row_contexts_take_a_row_that_is_already_over_the_limit_when_the_call_adds_nothing(session_factory):
    with session_factory() as session:
        set_setting(session, PROJECT, "context.max_chars_per_question", LIMIT, 7)
        run = make_run(session)
        big = make_sized_context(session, "Big", 3000)
        small = make_sized_context(session, "Small", 1)
        a = make_row(session, run, 1, context_version_ids=[version_of(session, big)])
        same = {"ids": [a.id], "context_ids": [big.id]}
        assert review.add_row_contexts(session, PROJECT, run, same) == 1
        assert a.context_version_ids == [version_of(session, big)]
        assert refused(review.add_row_contexts, session, PROJECT, run,
                       {"ids": [a.id], "context_ids": [small.id]}).status == 400
        assert a.context_version_ids == [version_of(session, big)]


def test_row_contexts_without_a_setting_hold_the_default_limit(session_factory):
    with session_factory() as session:
        run = make_run(session)
        big = [make_sized_context(session, name, 15000) for name in ("One", "Two")]
        a = make_row(session, run, 1)
        error = refused(review.add_row_contexts, session, PROJECT, run,
                        {"ids": [a.id], "context_ids": [c.id for c in big]})
        assert error.status == 400


@pytest.mark.parametrize("over, ok", [(0, True), (1, False)], ids=["at-limit", "one-over-limit"])
def test_merge_holds_the_size_limit_of_the_project(session_factory, over, ok):
    with session_factory() as session:
        set_setting(session, PROJECT, "context.max_chars_per_question", LIMIT, 7)
        run = make_run(session)
        one = make_sized_context(session, "One", 1000)
        two = make_sized_context(session, "Two", LIMIT - HEADER - 1000 - len("\n\n") + over)
        a = make_row(session, run, 1, text="a", context_version_ids=[version_of(session, one)])
        b = make_row(session, run, 2, text="b", context_version_ids=[version_of(session, two)])
        if ok:
            assert len(review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id]}).context_version_ids) == 2
        else:
            error = refused(review.merge_questions, session, PROJECT, run, {"ids": [a.id, b.id]})
            assert (error.status, error.message) == (
                400, "the question, run and file contexts of the merged question pass the size limit")
            assert [(r.text_original, len(r.context_version_ids)) for r in rows_of(session, run)] == [("a", 1), ("b", 1)]


def test_merge_counts_the_joined_file_contexts_against_the_limit(session_factory):
    with session_factory() as session:
        set_setting(session, PROJECT, "context.max_chars_per_question", LIMIT, 7)
        run = make_run(session)
        a = make_row(session, run, 1, file_context="a" * 1000)
        b = make_row(session, run, 2, file_context="b" * 1000)
        assert refused(review.merge_questions, session, PROJECT, run, {"ids": [a.id, b.id]}).status == 400
        assert [r.file_context for r in rows_of(session, run)] == ["a" * 1000, "b" * 1000]


def test_merge_takes_rows_that_the_run_context_alone_puts_over_the_limit(session_factory):
    with session_factory() as session:
        set_setting(session, PROJECT, "context.max_chars_per_question", LIMIT, 7)
        run = make_run(session, extra_context="r" * 5000)
        a = make_row(session, run, 1, text="a")
        b = make_row(session, run, 2, text="b")
        assert review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id]}).text_original == "a\n\nb"
        assert len(rows_of(session, run)) == 1


@pytest.mark.parametrize("adds, ok", [(False, True), (True, False)],
                         ids=["as-long-as-the-longest-row", "longer-than-every-row"])
def test_merge_over_the_limit_is_refused_only_when_longer_than_every_row(session_factory, adds, ok):
    with session_factory() as session:
        set_setting(session, PROJECT, "context.max_chars_per_question", LIMIT, 7)
        run = make_run(session)
        long, small = make_sized_context(session, "Long", 3000), make_sized_context(session, "Small", 1)
        a = make_row(session, run, 1, text="a", context_version_ids=[version_of(session, small)] if adds else [])
        b = make_row(session, run, 2, text="b", context_version_ids=[version_of(session, long)])
        body = {"ids": [a.id, b.id]}
        if ok:
            merged = review.merge_questions(session, PROJECT, run, body)
            assert merged.context_version_ids == [version_of(session, long)]
        else:
            assert refused(review.merge_questions, session, PROJECT, run, body).status == 400
            assert [r.text_original for r in rows_of(session, run)] == ["a", "b"]


# ------------------------------------------------------------------ one version of each context


def edit_context(session, context, text):
    contexts.update_context(session, PROJECT, context, {"text": text})
    return version_of(session, context)


def test_row_contexts_replace_an_older_version_of_the_same_context(session_factory):
    with session_factory() as session:
        run = make_run(session)
        policy, glossary = make_context(session, "Policy"), make_context(session, "Glossary")
        old, g = version_of(session, policy), version_of(session, glossary)
        a = make_row(session, run, 1, context_version_ids=[old, g])
        new = edit_context(session, policy, "Policy, second text")
        review.add_row_contexts(session, PROJECT, run, {"ids": [a.id], "context_ids": [policy.id]})
        assert a.context_version_ids == [new, g]


def test_row_contexts_count_a_replaced_version_once_against_the_limits(session_factory):
    with session_factory() as session:
        set_setting(session, PROJECT, "context.max_chars_per_question", LIMIT, 7)
        run = make_run(session)
        big = make_sized_context(session, "Big", 1500)
        a = make_row(session, run, 1, context_version_ids=[version_of(session, big), *range(1000, 1019)])
        new = edit_context(session, big, "n" * 1500)
        review.add_row_contexts(session, PROJECT, run, {"ids": [a.id], "context_ids": [big.id]})
        assert a.context_version_ids == [new, *range(1000, 1019)]


@pytest.mark.parametrize("newest_first", [False, True], ids=["newest-on-the-later-row", "newest-on-the-first-row"])
def test_merge_keeps_only_the_newest_version_of_each_context(session_factory, newest_first):
    with session_factory() as session:
        run = make_run(session)
        policy, glossary = make_context(session, "Policy"), make_context(session, "Glossary")
        old, g = version_of(session, policy), version_of(session, glossary)
        new = edit_context(session, policy, "Policy, second text")
        a = make_row(session, run, 1, context_version_ids=[new if newest_first else old, g])
        b = make_row(session, run, 2, context_version_ids=[old if newest_first else new])
        assert review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id]}).context_version_ids == [new, g]


# ------------------------------------------------------------------ contexts of a group that goes


def grouped_run(session):
    """Sheet rows in two groups with contexts: two rows in A, one in B."""
    run = make_run(session)
    policy = make_context(session, "Policy")
    rows = [make_row(session, run, n, text=f"q{n}", group=g) for n, g in ((1, "A"), (2, "A"), (3, "B"))]
    for group in ("A", "B"):
        review.set_group_contexts(session, PROJECT, run, {"group": group, "context_ids": [policy.id]})
    return run, rows, policy


def stored_groups(session, run):
    session.commit()
    session.expire_all()
    return sorted(run.review_group_contexts)


def test_an_edit_keeps_the_contexts_of_every_group(session_factory):
    with session_factory() as session:
        run, rows, _ = grouped_run(session)
        review.edit_question(session, PROJECT, run, rows[2].id, {"text": "reworded?"})
        assert stored_groups(session, run) == ["A", "B"]


@pytest.mark.parametrize("gone, left", [([0], ["A", "B"]), ([0, 1], ["B"]), ([0, 1, 2], [])],
                         ids=["one-of-two", "whole-group", "every-row"])
def test_delete_drops_the_contexts_of_a_group_without_a_row(session_factory, gone, left):
    with session_factory() as session:
        run, rows, _ = grouped_run(session)
        review.delete_questions(session, PROJECT, run, {"ids": [rows[i].id for i in gone]})
        assert stored_groups(session, run) == left


def test_merge_drops_the_contexts_of_a_group_without_a_row(session_factory):
    with session_factory() as session:
        run, rows, _ = grouped_run(session)
        review.merge_questions(session, PROJECT, run, {"ids": [rows[1].id, rows[2].id]})
        assert stored_groups(session, run) == ["A"]


# ------------------------------------------------------------------ duplicate marks


def marked_rows(session):
    """Row 2 repeats row 1, row 3 repeats row 2, row 5 repeats row 4."""
    run = make_run(session)
    one = make_row(session, run, 1, text="one", group="G")
    two = make_row(session, run, 2, text="two", group="G", duplicate_of_id=one.id)
    make_row(session, run, 3, text="three", group="G", duplicate_of_id=two.id)
    four = make_row(session, run, 4, text="four", group="G")
    make_row(session, run, 5, text="five", group="G", duplicate_of_id=four.id)
    return run, rows_of(session, run)


def marks(session, run):
    session.commit()
    session.expire_all()
    return {r.text_original: r.duplicate_of_id is not None for r in rows_of(session, run)}


def test_edit_of_the_text_clears_the_marks_in_both_directions(session_factory):
    with session_factory() as session:
        run, rows = marked_rows(session)
        review.edit_question(session, PROJECT, run, rows[1].id, {"text": "rewritten"})
        assert marks(session, run) == {"one": False, "rewritten": False, "three": False, "four": False, "five": True}


@pytest.mark.parametrize("body", [{"text": "  two  "}, {"number": "7"}], ids=["same-text", "number"])
def test_edit_that_keeps_the_text_keeps_the_marks(session_factory, body):
    with session_factory() as session:
        run, rows = marked_rows(session)
        review.edit_question(session, PROJECT, run, rows[1].id, body)
        assert marks(session, run) == {"one": False, "two": True, "three": True, "four": False, "five": True}


def test_split_that_changes_the_text_clears_the_marks_in_both_directions(session_factory):
    with session_factory() as session:
        run, rows = marked_rows(session)
        review.split_question(session, PROJECT, run, {"id": rows[1].id, "texts": ["t", "wo"]})
        assert marks(session, run) == {
            "one": False, "t": False, "wo": False, "three": False, "four": False, "five": True}


def test_split_that_keeps_the_first_text_keeps_the_marks(session_factory):
    with session_factory() as session:
        run, rows = marked_rows(session)
        review.split_question(session, PROJECT, run, {"id": rows[1].id, "texts": ["two", "more"]})
        assert marks(session, run) == {
            "one": False, "two": True, "more": False, "three": True, "four": False, "five": True}


def test_merge_clears_the_marks_of_the_merged_row_in_both_directions(session_factory):
    with session_factory() as session:
        run, rows = marked_rows(session)
        review.merge_questions(session, PROJECT, run, {"ids": [rows[1].id, rows[3].id]})
        assert marks(session, run) == {"one": False, "two\n\nfour": False, "three": False, "five": False}


def targets(session, run):
    """Each row text with the text of the row it is marked a duplicate of, or ``None``."""
    session.commit()
    session.expire_all()
    rows = rows_of(session, run)
    by_id = {r.id: r.text_original for r in rows}
    return {r.text_original: by_id.get(r.duplicate_of_id) for r in rows}


def duplicate_texts(session, run):
    return [r.text_original for r in review.list_questions(session, PROJECT, run, limit=50, offset=0,
                                                           duplicates=True)["items"]]


def equal_rows(session):
    run = make_run(session)
    make_row(session, run, 1, text="Is there a handbook?")
    make_row(session, run, 2, text="Who owns it?")
    make_row(session, run, 3, text="Other")
    return run, rows_of(session, run)


@pytest.mark.parametrize("text, target", [
    ("Is there a handbook?", "Is there a handbook?"),
    ("  IS THERE a   handbook ", "Is there a handbook?"),
    ("Is there a handbook", "Is there a handbook?"),
    ("Is there a deputy?", None),
], ids=["same", "case-and-spaces", "punctuation", "different"])
def test_add_marks_a_row_that_equals_another_question(session_factory, text, target):
    with session_factory() as session:
        run, rows = equal_rows(session)
        added = review.add_question(session, PROJECT, run, {"after_id": rows[1].id, "text": text})
        assert targets(session, run)[added.text_original] == target
        assert (duplicate_texts(session, run) == [added.text_original]) is (target is not None)


def test_add_of_a_text_that_equals_a_later_row_keeps_the_first_row_as_the_original(session_factory):
    with session_factory() as session:
        run, rows = equal_rows(session)
        review.add_question(session, PROJECT, run, {"after_id": rows[0].id, "text": "who owns it"})
        assert targets(session, run) == {"Is there a handbook?": None, "who owns it": None, "Who owns it?": "who owns it",
                                         "Other": None}


def test_edit_marks_a_row_that_now_equals_another_and_the_table_shows_the_mark(session_factory):
    with session_factory() as session:
        run, rows = equal_rows(session)
        row = review.edit_question(session, PROJECT, run, rows[2].id, {"text": "WHO OWNS IT"})
        assert row.duplicate_of_id == rows[1].id
        assert targets(session, run) == {"Is there a handbook?": None, "Who owns it?": None, "WHO OWNS IT": "Who owns it?"}
        assert duplicate_texts(session, run) == ["WHO OWNS IT"]


def test_edit_to_the_text_of_a_later_row_marks_that_row_and_a_unique_text_ends_every_mark(session_factory):
    with session_factory() as session:
        run = make_run(session)
        one = make_row(session, run, 1, text="one")
        two = make_row(session, run, 2, text="two", duplicate_of_id=one.id)
        make_row(session, run, 3, text="three")
        review.edit_question(session, PROJECT, run, two.id, {"text": "Three"})
        assert targets(session, run) == {"one": None, "Three": None, "three": "Three"}
        review.edit_question(session, PROJECT, run, two.id, {"text": "unique"})
        assert targets(session, run) == {"one": None, "unique": None, "three": None}
        assert duplicate_texts(session, run) == []


def test_edit_of_the_first_row_to_equal_a_later_one_points_the_later_row_at_it(session_factory):
    with session_factory() as session:
        run, rows = equal_rows(session)
        review.edit_question(session, PROJECT, run, rows[0].id, {"text": "other!"})
        assert targets(session, run) == {"other!": None, "Who owns it?": None, "Other": "other!"}


def test_edit_of_a_number_leaves_the_marks_as_they_are(session_factory):
    with session_factory() as session:
        run = make_run(session)
        one = make_row(session, run, 1, text="same")
        make_row(session, run, 2, text="same", duplicate_of_id=one.id)
        review.edit_question(session, PROJECT, run, one.id, {"number": "9"})
        assert [r.duplicate_of_id for r in rows_of(session, run)] == [None, one.id]


def test_merge_marks_a_later_row_that_equals_the_merged_row(session_factory):
    with session_factory() as session:
        run = make_run(session)
        a = make_row(session, run, 1, text="x?")
        b = make_row(session, run, 2, text="y?")
        make_row(session, run, 3, text="X Y")
        review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id]})
        assert targets(session, run) == {"x?\n\ny?": None, "X Y": "x?\n\ny?"}
        assert duplicate_texts(session, run) == ["X Y"]


def test_merge_marks_the_merged_row_as_a_duplicate_of_an_earlier_row(session_factory):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1, text="x y")
        a = make_row(session, run, 2, text="x")
        b = make_row(session, run, 3, text="y")
        review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id]})
        assert targets(session, run) == {"x y": None, "x\n\ny": "x y"}
        assert duplicate_texts(session, run) == ["x\n\ny"]


def test_merge_of_a_marked_row_into_a_new_text_loses_the_mark(session_factory):
    with session_factory() as session:
        run = make_run(session)
        one = make_row(session, run, 1, text="one")
        a = make_row(session, run, 2, text="one", duplicate_of_id=one.id)
        b = make_row(session, run, 3, text="two")
        review.merge_questions(session, PROJECT, run, {"ids": [a.id, b.id]})
        assert targets(session, run) == {"one": None, "one\n\ntwo": None}


def test_split_marks_a_part_that_equals_another_question(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text="alpha beta")
        make_row(session, run, 2, text="Beta")
        review.split_question(session, PROJECT, run, {"id": row.id, "texts": ["alpha", "beta"]})
        assert targets(session, run) == {"alpha": None, "beta": None, "Beta": "beta"}
        assert duplicate_texts(session, run) == ["Beta"]


def test_split_marks_both_parts_that_equal_an_earlier_question(session_factory):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1, text="Alpha")
        row = make_row(session, run, 2, text="alpha alpha")
        review.split_question(session, PROJECT, run, {"id": row.id, "texts": ["alpha", "ALPHA."]})
        assert targets(session, run) == {"Alpha": None, "alpha": "Alpha", "ALPHA.": "Alpha"}


def test_split_that_keeps_the_first_text_marks_only_the_new_row(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text="same")
        review.split_question(session, PROJECT, run, {"id": row.id, "texts": ["same", "Same"]})
        assert targets(session, run) == {"same": None, "Same": "same"}


# ------------------------------------------------------------------ duplicate groups across the run


def three_equal(session):
    """Three rows with one normalised text and a fourth of another; the first is the original of the other two."""
    run = make_run(session)
    one = make_row(session, run, 1, text="Same?")
    make_row(session, run, 2, text="same", duplicate_of_id=one.id)
    make_row(session, run, 3, text="SAME!", duplicate_of_id=one.id)
    make_row(session, run, 4, text="Other?")
    return run, rows_of(session, run)


def assert_the_duplicate_rule(session, run):
    """Every row of the run: the first row of a normalised text has no mark, every later one points at that first row."""
    session.commit()
    session.expire_all()
    first_of = {}
    for row in rows_of(session, run):
        key = normalise_text(row.text_original)
        if key not in first_of:
            first_of[key] = row.id
            assert row.duplicate_of_id is None, f"{row.text_original!r} is the original of its text"
        else:
            assert row.duplicate_of_id == first_of[key], f"{row.text_original!r} points at the original of its text"


def test_add_after_the_first_of_three_equal_rows_keeps_the_first_as_the_original(session_factory):
    with session_factory() as session:
        run, rows = three_equal(session)
        review.add_question(session, PROJECT, run, {"after_id": rows[0].id, "text": "Same ?"})
        assert targets(session, run) == {"Same?": None, "Same ?": "Same?", "same": "Same?", "SAME!": "Same?",
                                         "Other?": None}


def test_edit_of_the_original_hands_the_group_to_the_next_row(session_factory):
    with session_factory() as session:
        run, rows = three_equal(session)
        review.edit_question(session, PROJECT, run, rows[0].id, {"text": "Changed?"})
        assert targets(session, run) == {"Changed?": None, "same": None, "SAME!": "same", "Other?": None}


def test_merge_of_the_original_hands_the_group_to_the_next_row(session_factory):
    with session_factory() as session:
        run, rows = three_equal(session)
        review.merge_questions(session, PROJECT, run, {"ids": [rows[0].id, rows[3].id]})
        assert targets(session, run) == {"Same?\n\nOther?": None, "same": None, "SAME!": "same"}


def test_split_of_the_original_into_new_texts_hands_the_group_to_the_next_row(session_factory):
    with session_factory() as session:
        run, rows = three_equal(session)
        review.split_question(session, PROJECT, run, {"id": rows[0].id, "texts": ["Alpha", "Beta"]})
        assert targets(session, run) == {"Alpha": None, "Beta": None, "same": None, "SAME!": "same", "Other?": None}


def test_split_that_keeps_the_old_text_as_the_second_part_makes_that_part_the_original(session_factory):
    with session_factory() as session:
        run, rows = three_equal(session)
        review.split_question(session, PROJECT, run, {"id": rows[0].id, "texts": ["New", "Same?"]})
        assert targets(session, run) == {"New": None, "Same?": None, "same": "Same?", "SAME!": "Same?", "Other?": None}


def test_split_that_keeps_the_first_text_keeps_the_original_of_equal_rows(session_factory):
    with session_factory() as session:
        run, rows = three_equal(session)
        review.split_question(session, PROJECT, run, {"id": rows[0].id, "texts": ["Same?", "Tail"]})
        assert targets(session, run) == {"Same?": None, "Tail": None, "same": "Same?", "SAME!": "Same?", "Other?": None}


def test_delete_of_the_original_hands_the_group_to_the_next_row(session_factory):
    with session_factory() as session:
        run, rows = three_equal(session)
        review.delete_questions(session, PROJECT, run, {"ids": [rows[0].id]})
        assert targets(session, run) == {"same": None, "SAME!": "same", "Other?": None}


@pytest.mark.parametrize("gone, left", [
    ([1], {"Same?": None, "SAME!": "Same?", "Other?": None}),
    ([2], {"Same?": None, "same": "Same?", "Other?": None}),
    ([0, 1], {"SAME!": None, "Other?": None}),
    ([0, 1, 2], {"Other?": None}),
], ids=["middle", "last-equal", "two-first", "whole-group"])
def test_delete_regroups_the_rows_that_are_left(session_factory, gone, left):
    with session_factory() as session:
        run, rows = three_equal(session)
        review.delete_questions(session, PROJECT, run, {"ids": [rows[i].id for i in gone]})
        assert targets(session, run) == left


def test_a_touched_text_regroups_equal_rows_of_other_files(session_factory):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1, text="Shared?", file="a.xlsx")
        make_row(session, run, 2, text="shared", file="b.xlsx")
        third = make_row(session, run, 3, text="Third?", file="b.xlsx")
        review.edit_question(session, PROJECT, run, third.id, {"text": "SHARED"})
        assert targets(session, run) == {"Shared?": None, "shared": "Shared?", "SHARED": "Shared?"}


def test_an_edit_that_keeps_the_text_leaves_marks_of_unequal_texts(session_factory):
    with session_factory() as session:
        run, rows = marked_rows(session)
        review.edit_question(session, PROJECT, run, rows[0].id, {"number": "5"})
        assert marks(session, run) == {"one": False, "two": True, "three": True, "four": False, "five": True}


def test_a_mixed_sequence_of_changes_keeps_the_rule_for_every_row(session_factory):
    with session_factory() as session:
        run, rows = three_equal(session)
        added = review.add_question(session, PROJECT, run, {"after_id": rows[1].id, "text": "same ?"})
        assert_the_duplicate_rule(session, run)
        review.edit_question(session, PROJECT, run, rows[0].id, {"text": "Fresh?"})
        assert_the_duplicate_rule(session, run)
        review.split_question(session, PROJECT, run, {"id": rows[1].id, "texts": ["Other?", "same"]})
        assert_the_duplicate_rule(session, run)
        review.merge_questions(session, PROJECT, run, {"ids": [rows[2].id, added.id]})
        assert_the_duplicate_rule(session, run)
        review.delete_questions(session, PROJECT, run, {"ids": [rows[0].id]})
        assert_the_duplicate_rule(session, run)
        review.edit_question(session, PROJECT, run, rows[3].id, {"text": "OTHER"})
        assert_the_duplicate_rule(session, run)


# ------------------------------------------------------------------ review revision


@pytest.mark.parametrize("seen, status, message, revision", [
    (None, 400, "revision is required: reload the page", None),
    (4, 409, "the list changed; read it again", 5),
    (6, 409, "the list changed; read it again", 5),
    (0, 409, "the list changed; read it again", 5),
], ids=["missing", "older", "newer", "zero"])
def test_check_revision_refuses_a_missing_or_different_revision(seen, status, message, revision):
    error = refused(review.check_revision, SimpleNamespace(review_revision=5), seen)
    assert (error.status, error.message, error.revision) == (status, message, revision)


def test_check_revision_carries_revision_zero_of_a_review_nobody_changed():
    error = refused(review.check_revision, SimpleNamespace(review_revision=0), 3)
    assert (error.status, error.revision) == (409, 0)


def test_check_revision_accepts_the_current_revision():
    assert review.check_revision(SimpleNamespace(review_revision=5), 5) is None
    assert review.check_revision(SimpleNamespace(review_revision=0), 0) is None


def test_bump_revision_adds_one_per_accepted_write():
    run = SimpleNamespace(review_revision=0)
    review.bump_revision(run)
    review.bump_revision(run)
    assert run.review_revision == 2


def test_a_refusal_has_no_revision_unless_one_is_given():
    assert ReviewRefused(409, "x").revision is None
    assert ReviewRefused(409, "x", revision=0).revision == 0
