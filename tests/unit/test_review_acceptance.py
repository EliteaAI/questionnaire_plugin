"""Review results end to end: an exclude made through the review routes reaches the Excel, and the table of a
list of 3,400 rows is read page by page, on the server and in the page."""

import datetime as dt
import io
import time

import openpyxl
from plugins.questionnaire_plugin.core.db.models import Run, RunAnswer, RunQuestion
from plugins.questionnaire_plugin.core.export.service import build_workbook
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.tests.unit import test_review_api, test_ui_review
from plugins.questionnaire_plugin.tests.unit.test_api_authz import P1, VIEWER, hdr
from plugins.questionnaire_plugin.tests.unit.test_review_api import seed, write
from sqlalchemy import insert

env = test_review_api.env
bundle = test_ui_review.bundle
TOTAL = 3400
NOW = dt.datetime(2026, 11, 9, 14, 5, tzinfo=dt.UTC)


def _answers_sheet(session_factory, rid):
    with session_factory() as s:
        run = s.get(Run, rid)
        data = build_workbook(s, P1, run).data
    rows = [[cell.value for cell in row] for row in openpyxl.load_workbook(io.BytesIO(data))["Answers"].iter_rows()]
    header = rows[0]
    return {r[0]: dict(zip(header, r)) for r in rows[1:]}


def _store_answers(session_factory, rid, ids, numbers):
    with session_factory() as s:
        s.add_all([RunAnswer(project_id=P1, run_id=rid, run_question_id=ids[n], status="answered", created_at=NOW,
                             answer_en=f"Answer {n}", answer_local=f"Antwort {n}") for n in numbers])
        s.commit()


def test_rows_excluded_in_the_review_are_listed_in_the_excel_as_excluded_by_user_without_an_answer(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    excluded = write(c, "POST", f"/backend/runs/{rid}/review/exclude", {"ids": [ids["K01"], ids["W01"]]})
    assert excluded.status_code == 200 and excluded.get_json() == {"updated": 2}
    # An attempt that is stored for an excluded row must not reach the file.
    _store_answers(sf, rid, ids, ["K01", "K03", "K02", "W02"])
    sheet = _answers_sheet(sf, rid)
    assert list(sheet) == ["K01", "K02", "K03", "W01", "W02"]
    for number in ("K01", "K03", "W01"):
        row = sheet[number]
        assert row["Status"] == "Excluded by user"
        answer_columns = [k for k in row if str(k).startswith("Answer (")]
        assert len(answer_columns) == 2 and all(row[k] is None for k in answer_columns)
        assert row["References"] is None
    for number in ("K02", "W02"):
        assert sheet[number]["Status"] == "answered" and sheet[number]["Answer (English)"] == f"Answer {number}"


def test_a_row_included_again_in_the_review_is_no_longer_excluded_in_the_excel(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    _store_answers(sf, rid, ids, ["K03"])
    assert _answers_sheet(sf, rid)["K03"]["Status"] == "Excluded by user"
    included = write(c, "POST", f"/backend/runs/{rid}/review/include", {"ids": [ids["K03"]]})
    assert included.status_code == 200 and included.get_json() == {"updated": 1}
    row = _answers_sheet(sf, rid)["K03"]
    assert row["Status"] == "answered" and row["Answer (English)"] == "Answer K03"


def test_a_deleted_row_is_not_in_the_excel_and_an_excluded_one_is(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    assert write(c, "POST", f"/backend/runs/{rid}/review/delete", {"ids": [ids["K01"]]}).status_code == 200
    sheet = _answers_sheet(sf, rid)
    assert "K01" not in sheet and sheet["K03"]["Status"] == "Excluded by user"


def _seed_large(sf):
    with sf() as s:
        run = Run(project_id=P1, name="Large", status=lifecycle.REVIEW_PENDING)
        s.add(run)
        s.flush()
        rid = run.id
        s.execute(insert(RunQuestion), [
            {"project_id": P1, "run_id": rid, "ordinal": i, "client_number": f"N{i:04d}",
             "text_original": f"Question {i} about the controls", "group": f"Group {i % 40}",
             "location": {"file": "brind.xlsx", "sheet": "Sheet1", "row": i + 1}}
            for i in range(1, TOTAL + 1)])
        s.commit()
    return rid


def test_a_list_of_3400_rows_is_read_one_bounded_page_at_a_time(env):
    c, sf, _ = env
    rid = _seed_large(sf)

    def page(query):
        started = time.perf_counter()
        response = c.get(f"/backend/runs/{rid}/review/questions{query}", headers=hdr(VIEWER))
        elapsed = time.perf_counter() - started
        assert response.status_code == 200 and elapsed < 2.0, (query, elapsed)
        return response.get_json()

    first = page("")
    assert (len(first["items"]), first["total"], first["offset"]) == (50, TOTAL, 0)
    assert first["items"][0]["client_number"] == "N0001"
    # A caller cannot ask for the whole list in one read.
    assert len(page("?limit=100000")["items"]) == 200
    last = page(f"?offset={TOTAL - 50}")
    assert [item["client_number"] for item in last["items"]][-1] == f"N{TOTAL:04d}" and len(last["items"]) == 50
    past = page(f"?offset={TOTAL}")
    assert past["items"] == [] and past["total"] == TOTAL
    filtered = page("?group=Group+7&limit=200")
    assert filtered["total"] == 85 and len(filtered["items"]) == 85


def test_a_change_in_a_list_of_3400_rows_answers_in_under_two_seconds(env):
    c, sf, _ = env
    rid = _seed_large(sf)
    first_page = c.get(f"/backend/runs/{rid}/review/questions?limit=200", headers=hdr(VIEWER)).get_json()["items"]
    ids = [item["id"] for item in first_page]
    started = time.perf_counter()
    edited = write(c, "PATCH", f"/backend/runs/{rid}/review/questions/{ids[0]}", {"text": "Is the handbook current?"})
    excluded = write(c, "POST", f"/backend/runs/{rid}/review/exclude", {"ids": ids})
    elapsed = time.perf_counter() - started
    assert edited.status_code == 200 and excluded.status_code == 200 and excluded.get_json() == {"updated": 200}
    assert elapsed < 2.0, elapsed
    summary = c.get(f"/backend/runs/{rid}/review", headers=hdr(VIEWER)).get_json()["summary"]
    assert summary["questions"] == TOTAL - 200


def test_the_table_of_3400_rows_shows_one_page_and_walks_to_the_last_one(bundle):
    seen = bundle("""
world.total = 3400
world.rows = Array.from({ length: 50 }, (_, i) => row(i + 1))
await open()
const shown = () => all('TableRow').length - 1
const caption = () => all('Typography').filter(t => t.props['aria-live'] === 'polite' && / of /.test(textOf(t.children))).map(t => textOf(t.children))
const first = { rows: shown(), caption: caption(), previous: button('Previous').props.disabled }
for (let page = 1; page < 68; page++) await click('Next')
out({ first, last: { rows: shown(), caption: caption(), next: button('Next').props.disabled }, offset: lists().at(-1) })
""")
    assert seen["first"] == {"rows": 50, "caption": ["1–50 of 3400"], "previous": True}
    assert seen["last"] == {"rows": 50, "caption": ["3351–3400 of 3400"], "next": True}
    assert seen["offset"] == "limit=50&offset=3350"
