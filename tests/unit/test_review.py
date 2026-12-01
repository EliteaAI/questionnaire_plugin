"""Question review domain: the lock, the reads and every change to the question rows of a run in review."""

import datetime as dt

import pytest
from plugins.questionnaire_plugin.core.contexts import service as contexts
from plugins.questionnaire_plugin.core.db.models import Run, RunQuestion
from plugins.questionnaire_plugin.core.runs import lifecycle, review
from plugins.questionnaire_plugin.core.runs.review import ReviewRefused
from sqlalchemy import select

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
        assert (run.review_editor_id, run.review_editor_name) == (8, None)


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
        error = refused(review.confirm_check, session, PROJECT, run, 8, NOW)
        assert (error.status, error.editor) == (409, {"id": 7, "name": "Ann"})


@pytest.mark.parametrize("caller, at", [(7, NOW), (8, NOW + dt.timedelta(seconds=120))], ids=["holder", "expired"])
def test_confirm_clears_the_lock(session_factory, caller, at):
    with session_factory() as session:
        run = make_run(session)
        make_row(session, run, 1)
        review.claim(session, PROJECT, run.id, 7, "Ann", NOW)
        review.confirm_check(session, PROJECT, run, caller, at)
        assert (run.review_editor_id, run.review_editor_name, run.review_lock_until) == (None, None, None)


@pytest.mark.parametrize("rows", [0, 1], ids=["no-rows", "all-excluded"])
def test_confirm_with_no_question_left_is_refused(session_factory, rows):
    with session_factory() as session:
        run = make_run(session)
        if rows:
            make_row(session, run, 1, excluded_by_user=True)
        error = refused(review.confirm_check, session, PROJECT, run, 7, NOW)
        assert (error.status, error.message) == (409, "no question left to answer")


# ------------------------------------------------------------------ reads


def test_summary_counts_rows_groups_files_and_marks(session_factory):
    with session_factory() as session:
        run = make_run(session, language="hu", review_group_contexts={"A": [3]})
        first = make_row(session, run, 1, group="A")
        make_row(session, run, 2, group="B", excluded_by_user=True)
        make_row(session, run, 3, group="A", file=DOCX, duplicate_of_id=first.id)
        make_row(session, run, 4, group=None)
        other = make_run(session)
        make_row(session, other, 1, group="C", file="other.xlsx")
        assert review.summary(session, PROJECT, run) == {
            "summary": {"questions": 4, "groups": 2, "files": 2, "excluded": 1, "duplicates": 1, "language": "hu"},
            "groups": ["A", "B"], "files": [XLSX, DOCX], "group_contexts": {"A": [3]},
        }


def test_summary_of_a_run_without_rows_is_zero(session_factory):
    with session_factory() as session:
        run = make_run(session)
        assert review.summary(session, PROJECT, run)["summary"] == {
            "questions": 0, "groups": 0, "files": 0, "excluded": 0, "duplicates": 0, "language": None}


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
        review.edit_question(session, PROJECT, run, row.id, {"number": "4.1", "group": "Access"})
        assert (row.client_number, row.number_generated, row.group) == ("4.1", False, "Access")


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
    ({"text": ["a"]}, "text is text without control characters"),
    ({"text": None}, "text is text without control characters"),
    ({"number": "1" * 65}, "number is 1 to 64 characters"),
    ({"number": ""}, "number is 1 to 64 characters"),
    ({"number": "4.\n1"}, "number is text without control characters"),
    ({"number": 4}, "number is text without control characters"),
    ({"group": "g" * 256}, "group is 1 to 255 characters"),
    ({"group": ""}, "group is 1 to 255 characters"),
    ({"other": 1}, "body must be an object with group, number, text"),
    (["text"], "body must be an object with group, number, text"),
], ids=["empty-body", "empty-text", "blank-text", "text-over-cap", "nul", "list-text", "null-text", "number-over-cap",
        "empty-number", "number-control", "int-number", "group-over-cap", "empty-group", "unknown-key", "list-body"])
def test_edit_refuses_bad_input_and_changes_nothing(session_factory, body, message):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, text="Keep?")
        error = refused(review.edit_question, session, PROJECT, run, row.id, body)
        assert (error.status, error.message) == (400, message)
        assert (row.text_original, row.review_state) == ("Keep?", "extracted")


def test_edit_keeps_tabs_and_line_breaks_in_the_text(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1)
        review.edit_question(session, PROJECT, run, row.id, {"text": "a\tb\r\nc"})
        assert row.text_original == "a\tb\r\nc"


def test_edit_of_a_row_of_another_run_is_not_found(session_factory):
    with session_factory() as session:
        run = make_run(session)
        foreign = make_row(session, make_run(session), 1)
        assert refused(review.edit_question, session, PROJECT, run, foreign.id, {"text": "x"}).status == 404


def test_edit_can_clear_the_group(session_factory):
    with session_factory() as session:
        run = make_run(session)
        row = make_row(session, run, 1, group="A")
        review.edit_question(session, PROJECT, run, row.id, {"group": None})
        assert row.group is None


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


def test_add_with_a_number_and_group_from_the_body(session_factory):
    with session_factory() as session:
        run = make_run(session)
        anchor = make_row(session, run, 1, group="G")
        added = review.add_question(session, PROJECT, run,
                                    {"after_id": anchor.id, "text": "new", "number": "7.2", "group": "H"})
        assert (added.client_number, added.number_generated, added.group, added.ordinal) == ("7.2", False, "H", 2)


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
