"""Question review routes: the list, the one-editor lock, every change, and who may call them."""

import datetime as dt
import time

import pytest
from plugins.questionnaire_plugin.core.db.base import utcnow
from plugins.questionnaire_plugin.core.db.models import (
    Run,
    RunEvent,
    RunQuestion,
    Source,
)
from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
from plugins.questionnaire_plugin.core.platform.roles import StaticRoleResolver
from plugins.questionnaire_plugin.core.runs import lifecycle
from plugins.questionnaire_plugin.core.runs.settings_store import set_setting
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.tests.conftest import make_plugin_app
from plugins.questionnaire_plugin.tests.unit.test_api_authz import (
    ADMIN,
    EDITOR,
    P1,
    P2,
    SECRET,
    STRANGER,
    VIEWER,
    hdr,
)
from plugins.questionnaire_plugin.tests.unit.test_runs_api import KEY
from sqlalchemy import insert, select

NAMES = {EDITOR: "Eddie Editor", ADMIN: "Ada Admin"}
HELD = "another editor is reviewing the questions"
CONFIRMED = "the questions are confirmed"
FREE = {"editor_id": None, "editor_name": None, "until": None, "mine": False}
# number, text, group, file, sheet
ROWS = [
    ("K01", "Is there a handbook?", "Vendor", "brind.xlsx", "Sheet1"),
    ("K02", "How often is it reviewed?", "Vendor", "brind.xlsx", "Sheet1"),
    ("K03", "Is 100% of the data encrypted?", "Site", "brind.xlsx", "Sheet2"),
    ("W01", "Who approves the policy?", "Policy", "policy.docx", "Table 1"),
    ("W02", "Is the approval_recorded flag set?", "Policy", "policy.docx", "Text"),
]


@pytest.fixture
def env(session_factory, sqlite_url):
    settings = Settings(database_url=sqlite_url, ui_host_shared_secret=SECRET, platform_api_url="http://platform",
                        credential_key=KEY)
    roles = StaticRoleResolver({(P1, ADMIN): ["admin"], (P1, EDITOR): ["editor"], (P1, VIEWER): ["viewer"],
                                (P2, ADMIN): ["admin"]})
    lookups = []

    def user_name_of(user_id):
        lookups.append(user_id)
        return NAMES.get(user_id)

    app, _ = make_plugin_app(session_factory, settings, roles, platform=FakePlatformClient(), user_name_of=user_name_of)
    with session_factory() as s:
        s.add(Source(project_id=P1, name="Lib", type="uploaded_files", scope={}, status="ok"))
        s.commit()
    return app.test_client(), session_factory, lookups


def seed(sf, status=lifecycle.REVIEW_PENDING, **fields):
    """A run in ``status`` with the rows of ``ROWS``: K02 is marked a duplicate of K01 and K03 is excluded. The
    progress counts the rows, as extraction leaves it, unless the caller gives its own."""
    fields.setdefault("progress", {"total": len(ROWS)})
    with sf() as s:
        run = Run(project_id=P1, name="Brind", status=status, language="de", **fields)
        s.add(run)
        s.flush()
        rows = {}
        for ordinal, (number, text, group, file, sheet) in enumerate(ROWS, start=1):
            rows[number] = RunQuestion(project_id=P1, run_id=run.id, ordinal=ordinal, client_number=number,
                                       text_original=text, group=group,
                                       location={"file": file, "sheet": sheet, "row": ordinal + 1})
            s.add(rows[number])
            s.flush()
        rows["K02"].duplicate_of_id = rows["K01"].id
        rows["K03"].excluded_by_user = True
        s.commit()
        return run.id, {number: row.id for number, row in rows.items()}


def hold(sf, rid, user, seconds, name="Holder"):
    with sf() as s:
        run = s.get(Run, rid)
        run.review_editor_id, run.review_editor_name = user, name
        run.review_lock_until = utcnow() + dt.timedelta(seconds=seconds)
        s.commit()


def stored_lock(sf, rid):
    with sf() as s:
        run = s.get(Run, rid)
        return run.review_editor_id, run.review_editor_name


def context_id(c):
    created = c.post("/backend/contexts", json={"name": "Glossary", "text": "Acme means Acme Corp."}, headers=hdr(EDITOR))
    assert created.status_code == 201, created.get_json()
    return created.get_json()["id"]


def numbers(c, rid, query="", user=VIEWER):
    page = c.get(f"/backend/runs/{rid}/review/questions{query}", headers=hdr(user))
    assert page.status_code == 200, page.get_json()
    return [item["client_number"] for item in page.get_json()["items"]]


WRITES = ["lock", "add", "edit", "delete", "exclude", "include", "merge", "split", "contexts", "group_contexts"]


def write_call(name, rid, ids, context):
    """Method, path and body of one review write on the seeded rows; each one succeeds on a free lock."""
    base = f"/backend/runs/{rid}/review"
    return {
        "lock": ("POST", f"{base}/lock", None),
        "add": ("POST", f"{base}/questions", {"after_id": ids["K01"], "text": "Is there a deputy?"}),
        "edit": ("PATCH", f"{base}/questions/{ids['K01']}", {"text": "Is there a written handbook?"}),
        "delete": ("POST", f"{base}/delete", {"ids": [ids["K02"]]}),
        "exclude": ("POST", f"{base}/exclude", {"ids": [ids["K01"]]}),
        "include": ("POST", f"{base}/include", {"ids": [ids["K03"]]}),
        "merge": ("POST", f"{base}/merge", {"ids": [ids["K01"], ids["K02"]]}),
        "split": ("POST", f"{base}/split", {"id": ids["K01"], "texts": ["Is there a handbook?", "Who owns it?"]}),
        "contexts": ("POST", f"{base}/contexts", {"ids": [ids["K01"]], "context_ids": [context]}),
        "group_contexts": ("POST", f"{base}/group-contexts", {"group": "Vendor", "context_ids": [context]}),
    }[name]


def send(c, call, user=EDITOR, project=P1):
    """One review write with the revision that a read of the review gives just before, like the page does."""
    method, path, body = call
    run_path = "/".join(path.split("/")[:4]) + "/review"
    read = c.get(run_path, headers=hdr(user, project=project)).get_json() or {}
    return c.open(path, method=method, json=body, headers=hdr(user, project=project),
                  query_string={"revision": read.get("revision", 0)})


def write(c, method, path, body=None, user=EDITOR):
    return send(c, (method, path, body), user)


def question_rows(sf, rid):
    with sf() as s:
        return [(q.client_number, q.text_original, q.excluded_by_user, list(q.context_version_ids or []))
                for q in s.execute(select(RunQuestion).where(RunQuestion.run_id == rid)
                                   .order_by(RunQuestion.ordinal)).scalars()]


# ------------------------------------------------------------------ reads


def test_review_summary_shows_counts_filters_and_a_free_lock_to_a_viewer(env):
    c, sf, _ = env
    rid, _ids = seed(sf)
    response = c.get(f"/backend/runs/{rid}/review", headers=hdr(VIEWER))
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    # K03 is excluded and the only row of "Site": it is in the excluded count, not in the other counts.
    assert body["summary"] == {"questions": 4, "groups": 2, "files": 2, "excluded": 1, "duplicates": 1, "language": "de"}
    assert (body["groups"], body["files"]) == (["Policy", "Site", "Vendor"], ["brind.xlsx", "policy.docx"])
    assert (body["lock"], body["group_contexts"]) == (FREE, {})


def test_review_summary_shows_the_live_holder_and_hides_an_expired_one(env):
    c, sf, _ = env
    rid, _ids = seed(sf)
    hold(sf, rid, ADMIN, 60, "Ada Admin")
    lock = c.get(f"/backend/runs/{rid}/review", headers=hdr(EDITOR)).get_json()["lock"]
    assert (lock["editor_id"], lock["editor_name"], lock["mine"]) == (ADMIN, "Ada Admin", False) and lock["until"]
    assert c.get(f"/backend/runs/{rid}/review", headers=hdr(ADMIN)).get_json()["lock"]["mine"] is True
    hold(sf, rid, ADMIN, -1, "Ada Admin")
    assert c.get(f"/backend/runs/{rid}/review", headers=hdr(EDITOR)).get_json()["lock"] == FREE


def test_question_list_pages_in_order_and_shows_the_review_fields(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    page = c.get(f"/backend/runs/{rid}/review/questions?limit=2&offset=1", headers=hdr(VIEWER)).get_json()
    assert (page["total"], page["limit"], page["offset"]) == (5, 2, 1)
    assert [i["client_number"] for i in page["items"]] == ["K02", "K03"]
    first = page["items"][0]
    assert (first["duplicate_of_id"], first["note"], first["review_state"]) == (ids["K01"], None, "extracted")
    clamped = c.get(f"/backend/runs/{rid}/review/questions?limit=9999&offset=-4", headers=hdr(VIEWER)).get_json()
    assert (clamped["limit"], clamped["offset"], len(clamped["items"])) == (200, 0, 5)
    assert c.get(f"/backend/runs/{rid}/review/questions?limit=abc", headers=hdr(VIEWER)).get_json()["limit"] == 50


@pytest.mark.parametrize("query,expected", [
    ("?group=Vendor", ["K01", "K02"]),
    ("?file=policy.docx", ["W01", "W02"]),
    ("?duplicates=1", ["K02"]),
    ("?excluded=1", ["K03"]),
    ("?q=HANDBOOK", ["K01"]),
    ("?q=w0", ["W01", "W02"]),
    ("?q=100%25", ["K03"]),
    ("?q=%25", ["K03"]),
    ("?q=_", ["W02"]),
    ("?q=%5C", []),
    ("?group=Vendor&q=often", ["K02"]),
    ("?group=Nobody", []),
    ("?duplicates=0&excluded=0", ["K01", "K02", "K03", "W01", "W02"]),
], ids=["group", "file", "duplicates", "excluded", "search_case", "search_number", "search_percent_text",
        "search_percent_alone", "search_underscore", "search_backslash", "group_and_search", "unknown_group", "flags_off"])
def test_question_list_filters_and_searches_literally(env, query, expected):
    c, sf, _ = env
    rid, _ids = seed(sf)
    assert numbers(c, rid, query) == expected


@pytest.mark.parametrize("query", ["?q=" + "x" * 201, "?group=" + "g" * 256, "?file=" + "f" * 256],
                         ids=["search", "group", "file"])
def test_question_list_refuses_a_filter_over_its_bound(env, query):
    c, sf, _ = env
    rid, _ids = seed(sf)
    refused = c.get(f"/backend/runs/{rid}/review/questions{query}", headers=hdr(VIEWER))
    assert refused.status_code == 400, refused.get_json()


@pytest.mark.parametrize("query", ["?q=%00", "?q=hand%00book", "?group=Vendor%00", "?file=%00brind.xlsx"],
                         ids=["search_only_nul", "search_inside", "group_last", "file_first"])
def test_question_list_refuses_a_nul_in_a_filter_before_any_read(env, query):
    c, _sf, _ = env
    # No such run: a 400 and not a 404 shows that the value is refused before the run is read.
    refused = c.get(f"/backend/runs/9999/review/questions{query}", headers=hdr(VIEWER))
    assert refused.status_code == 400, refused.get_json()
    assert refused.get_json()["error"] == "group, file and the search take no NUL character"


def test_question_list_accepts_a_search_at_its_bound(env):
    c, sf, _ = env
    rid, _ids = seed(sf)
    assert numbers(c, rid, "?q=" + "x" * 200) == []


def test_review_reads_of_a_confirmed_run_still_answer(env):
    c, sf, _ = env
    rid, _ids = seed(sf, status=lifecycle.FINISHED)
    assert c.get(f"/backend/runs/{rid}/review", headers=hdr(VIEWER)).get_json()["summary"]["questions"] == 4
    assert len(numbers(c, rid)) == 5


def test_question_list_of_3400_rows_answers_each_filter_in_under_two_seconds(env):
    c, sf, _ = env
    with sf() as s:
        run = Run(project_id=P1, name="Large", status=lifecycle.REVIEW_PENDING)
        s.add(run)
        s.flush()
        rid = run.id
        s.execute(insert(RunQuestion), [
            {"project_id": P1, "run_id": rid, "ordinal": i, "client_number": f"N{i:04d}",
             "text_original": f"Question {i} about 50% of the controls_{i % 7}?", "group": f"Group {i % 40}",
             "location": {"file": "brind.xlsx" if i % 2 else "other.xlsx", "sheet": "Sheet1", "row": i + 1},
             "excluded_by_user": i % 10 == 0}
            for i in range(1, 3401)])
        s.commit()
    for query in ("", "?offset=3350", "?group=Group+7", "?file=other.xlsx", "?duplicates=1", "?excluded=1",
                  "?q=50%25", "?q=controls_3", "?q=N3399"):
        started = time.perf_counter()
        page = c.get(f"/backend/runs/{rid}/review/questions{query}", headers=hdr(VIEWER))
        elapsed = time.perf_counter() - started
        assert page.status_code == 200 and elapsed < 2.0, (query, elapsed)
    assert c.get(f"/backend/runs/{rid}/review/questions?excluded=1", headers=hdr(VIEWER)).get_json()["total"] == 340
    assert c.get(f"/backend/runs/{rid}/review", headers=hdr(VIEWER)).get_json()["summary"]["questions"] == 3060


# ------------------------------------------------------------------ who may call


@pytest.mark.parametrize("name", WRITES)
def test_a_viewer_is_refused_every_review_write(env, name):
    c, sf, _ = env
    rid, ids = seed(sf)
    refused = send(c, write_call(name, rid, ids, 1), user=VIEWER)
    assert refused.status_code == 403, refused.get_json()
    assert stored_lock(sf, rid) == (None, None)


@pytest.mark.parametrize("name", [*WRITES, "unlock", "summary", "list"])
def test_review_routes_hide_a_run_of_another_project(env, name):
    c, sf, _ = env
    rid, ids = seed(sf)
    call = {"unlock": ("POST", f"/backend/runs/{rid}/review/unlock", None),
            "summary": ("GET", f"/backend/runs/{rid}/review", None),
            "list": ("GET", f"/backend/runs/{rid}/review/questions", None)}.get(name) or write_call(name, rid, ids, 1)
    response = send(c, call, user=ADMIN, project=P2)
    assert response.status_code == 404, response.get_json()
    method, path, body = call
    assert c.open(path, method=method, json=body).status_code == 403      # no proxy secret
    assert c.open(path, method=method, json=body, headers=hdr(STRANGER)).status_code == 403      # no role
    assert stored_lock(sf, rid) == (None, None)


@pytest.mark.parametrize("name", WRITES)
def test_every_review_write_is_refused_while_another_editor_holds_the_lock(env, name):
    c, sf, _ = env
    rid, ids = seed(sf)
    hold(sf, rid, ADMIN, 60, "Ada Admin")
    before = question_rows(sf, rid)
    refused = send(c, write_call(name, rid, ids, context_id(c)))
    assert refused.status_code == 409, refused.get_json()
    assert refused.get_json()["editor"] == {"id": ADMIN, "name": "Ada Admin"} and refused.get_json()["error"] == HELD
    assert question_rows(sf, rid) == before and stored_lock(sf, rid) == (ADMIN, "Ada Admin")


@pytest.mark.parametrize("status", [lifecycle.CHECKING_CONFIG, lifecycle.ANSWERING, lifecycle.FINISHED,
                                    lifecycle.CANCELLED])
@pytest.mark.parametrize("name", WRITES)
def test_every_review_write_is_refused_once_the_questions_are_confirmed(env, name, status):
    c, sf, lookups = env
    rid, ids = seed(sf, status=status)
    before = question_rows(sf, rid)
    refused = send(c, write_call(name, rid, ids, context_id(c)))
    assert refused.status_code == 409 and refused.get_json()["error"] == CONFIRMED, refused.get_json()
    assert question_rows(sf, rid) == before and stored_lock(sf, rid) == (None, None)
    assert lookups == []        # no platform call for a run that is not in review


@pytest.mark.parametrize("name", WRITES)
def test_every_review_write_takes_a_free_lock_with_the_editor_name(env, name):
    c, sf, lookups = env
    rid, ids = seed(sf)
    done = send(c, write_call(name, rid, ids, context_id(c)))
    assert done.status_code == (201 if name == "add" else 200), done.get_json()
    assert stored_lock(sf, rid) == (EDITOR, "Eddie Editor") and lookups == [EDITOR]


@pytest.mark.parametrize("name", WRITES)
def test_every_review_write_takes_over_an_expired_lock(env, name):
    c, sf, _ = env
    rid, ids = seed(sf)
    hold(sf, rid, ADMIN, -1, "Ada Admin")
    done = send(c, write_call(name, rid, ids, context_id(c)))
    assert done.status_code in (200, 201), done.get_json()
    assert stored_lock(sf, rid) == (EDITOR, "Eddie Editor")


@pytest.mark.parametrize("name", [n for n in WRITES if n != "lock"])
@pytest.mark.parametrize("body", [{}, [], "text", {"unknown": 1}], ids=["empty", "list", "string", "unknown_key"])
def test_every_review_write_refuses_a_bad_body_and_takes_no_lock(env, name, body):
    c, sf, _ = env
    rid, ids = seed(sf)
    method, path, _good = write_call(name, rid, ids, 1)
    before = question_rows(sf, rid)
    refused = c.open(path, method=method, json=body, headers=hdr(EDITOR))
    assert refused.status_code == 400, refused.get_json()
    assert c.open(path, method=method, data="not json", headers=hdr(EDITOR)).status_code == 400
    assert question_rows(sf, rid) == before and stored_lock(sf, rid) == (None, None)


# ------------------------------------------------------------------ the lock


def test_lock_names_the_holder_refuses_a_second_editor_and_unlock_frees_only_your_own(env):
    c, sf, _ = env
    rid, _ids = seed(sf)
    taken = c.post(f"/backend/runs/{rid}/review/lock", headers=hdr(EDITOR))
    assert taken.status_code == 200, taken.get_json()
    lock = taken.get_json()
    assert (lock["editor_id"], lock["editor_name"], lock["mine"]) == (EDITOR, "Eddie Editor", True)
    until = dt.datetime.fromisoformat(lock["until"])
    assert dt.timedelta(seconds=110) < until - utcnow() <= dt.timedelta(seconds=120)
    second = c.post(f"/backend/runs/{rid}/review/lock", headers=hdr(ADMIN))
    assert second.status_code == 409 and second.get_json()["editor"] == {"id": EDITOR, "name": "Eddie Editor"}
    assert c.post(f"/backend/runs/{rid}/review/unlock", headers=hdr(ADMIN)).status_code == 204
    assert stored_lock(sf, rid) == (EDITOR, "Eddie Editor")
    assert c.post(f"/backend/runs/{rid}/review/unlock", headers=hdr(EDITOR)).status_code == 204
    assert c.get(f"/backend/runs/{rid}/review", headers=hdr(ADMIN)).get_json()["lock"] == FREE
    assert c.post(f"/backend/runs/{rid}/review/lock", headers=hdr(ADMIN)).get_json()["editor_name"] == "Ada Admin"
    assert c.post(f"/backend/runs/{rid}/review/unlock", headers=hdr(VIEWER)).status_code == 403


def test_lock_shows_the_user_id_when_the_platform_knows_no_name(env, monkeypatch):
    c, sf, _ = env
    rid, _ids = seed(sf)
    monkeypatch.delitem(NAMES, EDITOR)
    lock = c.post(f"/backend/runs/{rid}/review/lock", headers=hdr(EDITOR)).get_json()
    assert lock["editor_name"] == f"User {EDITOR}" and stored_lock(sf, rid) == (EDITOR, f"User {EDITOR}")


def test_the_holder_renews_the_lock_without_a_second_name_lookup(env):
    c, sf, lookups = env
    rid, ids = seed(sf)
    assert c.post(f"/backend/runs/{rid}/review/lock", headers=hdr(EDITOR)).status_code == 200
    with sf() as s:
        first = s.get(Run, rid).review_lock_until
    assert send(c, write_call("edit", rid, ids, 1)).status_code == 200
    assert c.post(f"/backend/runs/{rid}/review/lock", headers=hdr(EDITOR)).status_code == 200
    with sf() as s:
        assert s.get(Run, rid).review_lock_until >= first
    assert lookups == [EDITOR] and stored_lock(sf, rid) == (EDITOR, "Eddie Editor")


def test_unlock_of_a_confirmed_run_changes_nothing(env):
    c, sf, _ = env
    rid, _ids = seed(sf, status=lifecycle.ANSWERING)
    assert c.post(f"/backend/runs/{rid}/review/unlock", headers=hdr(EDITOR)).status_code == 204
    with sf() as s:
        assert s.get(Run, rid).status == lifecycle.ANSWERING


def test_a_refused_change_by_the_holder_keeps_the_lock(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    assert c.post(f"/backend/runs/{rid}/review/lock", headers=hdr(EDITOR)).status_code == 200
    refused = write(c, "PATCH", f"/backend/runs/{rid}/review/questions/{ids['K01']}", {"text": ""})
    assert refused.status_code == 400 and refused.get_json()["error"] != "revision is required: reload the page"
    assert stored_lock(sf, rid) == (EDITOR, "Eddie Editor")


# ------------------------------------------------------------------ the changes


def test_saved_review_changes_show_after_the_user_leaves_and_comes_back(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    edited = write(c, "PATCH", f"/backend/runs/{rid}/review/questions/{ids['K01']}",
                   {"text": "Is there a written handbook?", "number": "K-01"})
    assert edited.status_code == 200, edited.get_json()
    assert (edited.get_json()["client_number"], edited.get_json()["review_state"]) == ("K-01", "edited")
    added = write(c, "POST", f"/backend/runs/{rid}/review/questions", {"after_id": ids["K01"], "text": "Is there a deputy?"})
    assert added.status_code == 201 and added.get_json()["client_number"] == "gen-1", added.get_json()
    assert added.get_json()["number_generated"] is True and added.get_json()["review_state"] == "added"
    split = write(c, "POST", f"/backend/runs/{rid}/review/split", {"id": ids["W01"], "texts": ["Who approves it?", "When?"]})
    assert split.status_code == 200, split.get_json()
    assert [i["client_number"] for i in split.get_json()["items"]] == ["W01", "gen-2"]
    assert c.post(f"/backend/runs/{rid}/review/unlock", headers=hdr(EDITOR)).status_code == 204
    back = c.application.test_client()
    page = back.get(f"/backend/runs/{rid}/review/questions", headers=hdr(EDITOR)).get_json()
    assert [(i["client_number"], i["text_original"]) for i in page["items"]] == [
        ("K-01", "Is there a written handbook?"), ("gen-1", "Is there a deputy?"), ("K02", "How often is it reviewed?"),
        ("K03", "Is 100% of the data encrypted?"), ("W01", "Who approves it?"), ("gen-2", "When?"),
        ("W02", "Is the approval_recorded flag set?")]
    assert back.get(f"/backend/runs/{rid}/review", headers=hdr(EDITOR)).get_json()["lock"] == FREE


def test_delete_exclude_and_include_report_how_many_rows_changed(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    excluded = write(c, "POST", f"/backend/runs/{rid}/review/exclude", {"ids": [ids["K01"], ids["W01"]]})
    assert excluded.status_code == 200 and excluded.get_json() == {"updated": 2}, excluded.get_json()
    included = write(c, "POST", f"/backend/runs/{rid}/review/include", {"ids": [ids["K03"]]})
    assert included.get_json() == {"updated": 1}
    deleted = write(c, "POST", f"/backend/runs/{rid}/review/delete", {"ids": [ids["K01"]]})
    assert deleted.status_code == 200 and deleted.get_json() == {"deleted": 1}, deleted.get_json()
    assert numbers(c, rid, "?excluded=1") == ["W01"]
    assert numbers(c, rid, "?duplicates=1") == []        # K02 pointed at the deleted K01
    missing = write(c, "POST", f"/backend/runs/{rid}/review/delete", {"ids": [ids["K01"]]})
    assert missing.status_code == 404 and missing.get_json()["error"] == "question not found"


@pytest.mark.parametrize("ids_of", [lambda i: [i["K01"]] * 2, lambda i: [], lambda i: [i["K01"], 0], lambda i: ["1"],
                                    lambda i: list(range(1, 202))],
                         ids=["duplicate", "empty", "zero", "string", "over_the_cap"])
def test_bulk_writes_refuse_bad_ids(env, ids_of):
    c, sf, _ = env
    rid, ids = seed(sf)
    refused = write(c, "POST", f"/backend/runs/{rid}/review/exclude", {"ids": ids_of(ids)})
    assert refused.status_code == 400 and refused.get_json()["error"] != "revision is required: reload the page"


def test_bulk_write_takes_200_ids_and_refuses_an_id_of_another_run(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    _other, other_ids = seed(sf)
    refused = write(c, "POST", f"/backend/runs/{rid}/review/exclude", {"ids": [ids["K01"], other_ids["K01"]]})
    assert refused.status_code == 404, refused.get_json()
    at_cap = write(c, "POST", f"/backend/runs/{rid}/review/exclude", {"ids": list(range(1, 201))})
    assert at_cap.status_code == 404, at_cap.get_json()        # within the cap: refused only for the unknown ids


def test_merge_joins_rows_of_one_sheet_and_refuses_two_sheets(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    refused = write(c, "POST", f"/backend/runs/{rid}/review/merge", {"ids": [ids["K02"], ids["K03"]]})
    assert refused.status_code == 400 and refused.get_json()["error"] == "rows must be in one file and sheet"
    merged = write(c, "POST", f"/backend/runs/{rid}/review/merge", {"ids": [ids["K02"], ids["K01"]]})
    assert merged.status_code == 200, merged.get_json()
    body = merged.get_json()
    assert (body["client_number"], body["review_state"], body["note"]) == ("K01", "merged", "Merged numbers: K02")
    assert body["text_original"] == "Is there a handbook?\n\nHow often is it reviewed?"
    docx = write(c, "POST", f"/backend/runs/{rid}/review/merge", {"ids": [ids["W01"], ids["W02"]]})
    assert docx.status_code == 200 and docx.get_json()["client_number"] == "W01", docx.get_json()
    assert numbers(c, rid) == ["K01", "K03", "W01"]


def test_row_and_group_contexts_are_saved_on_the_review(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    context = context_id(c)
    rows = write(c, "POST", f"/backend/runs/{rid}/review/contexts", {"ids": [ids["K01"], ids["K02"]], "context_ids": [context]})
    assert rows.status_code == 200 and rows.get_json() == {"updated": 2}, rows.get_json()
    group = write(c, "POST", f"/backend/runs/{rid}/review/group-contexts", {"group": "Vendor", "context_ids": [context]})
    assert group.status_code == 200, group.get_json()
    version_ids = group.get_json()["context_version_ids"]
    assert group.get_json()["group"] == "Vendor" and len(version_ids) == 1
    assert c.get(f"/backend/runs/{rid}/review", headers=hdr(VIEWER)).get_json()["group_contexts"] == {"Vendor": version_ids}
    listed = c.get(f"/backend/runs/{rid}/review/questions?group=Vendor", headers=hdr(VIEWER)).get_json()["items"]
    assert [i["context_version_ids"] for i in listed] == [version_ids, version_ids]
    unknown = write(c, "POST", f"/backend/runs/{rid}/review/group-contexts", {"group": "Nobody", "context_ids": [context]})
    assert unknown.status_code == 404, unknown.get_json()
    gone = write(c, "POST", f"/backend/runs/{rid}/review/contexts", {"ids": [ids["K01"]], "context_ids": [999]})
    assert gone.status_code == 400, gone.get_json()


def test_question_list_names_the_contexts_of_each_row_and_keeps_the_other_fields(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    context = context_id(c)
    before = c.get(f"/backend/runs/{rid}/review/questions", headers=hdr(VIEWER)).get_json()["items"]
    assert [i["context_ids"] for i in before] == [[]] * 5
    url = f"/backend/runs/{rid}/questions/{ids['K01']}/contexts"
    saved = write(c, "PUT", url, {"context_ids": [context]})
    assert saved.status_code == 200, saved.get_json()
    version_ids = saved.get_json()["context_version_ids"]
    assert c.delete(f"/backend/contexts/{context}", headers=hdr(ADMIN)).status_code < 300
    listed = c.get(f"/backend/runs/{rid}/review/questions", headers=hdr(VIEWER)).get_json()["items"]
    assert [i["context_ids"] for i in listed] == [[context], [], [], [], []]
    assert set(listed[0]) == set(saved.get_json()) | {"context_ids"}
    assert listed[0] == {**before[0], "context_version_ids": version_ids, "context_ids": [context]}
    assert listed[1:] == before[1:]
    dropped = write(c, "PUT", url, {"context_ids": []})
    assert dropped.status_code == 200, dropped.get_json()
    again = c.get(f"/backend/runs/{rid}/review/questions", headers=hdr(VIEWER)).get_json()["items"]
    assert again == before


def sized_context(c, name, size):
    created = c.post("/backend/contexts", json={"name": name, "text": "x" * size}, headers=hdr(EDITOR))
    assert created.status_code == 201, created.get_json()
    return created.get_json()["id"]


def over_limit_question(c, sf, attach, file_chars=1900):
    """K01 with a file context that fills most of the lowest size limit (2,000), the contexts named in ``attach``
    saved while the limit is still the default, and then the limit lowered to 2,000."""
    rid, ids = seed(sf)
    with sf() as s:
        s.get(RunQuestion, ids["K01"]).file_context = "f" * file_chars
        s.commit()
    url = f"/backend/runs/{rid}/questions/{ids['K01']}/contexts"
    saved = write(c, "PUT", url, {"context_ids": attach})
    assert saved.status_code == 200, saved.get_json()
    with sf() as s:
        set_setting(s, P1, "context.max_chars_per_question", 2000, EDITOR)
        s.commit()
    return url


def test_question_contexts_can_be_removed_while_the_joined_text_is_over_the_limit(env):
    c, sf, _ = env
    first, second = sized_context(c, "First", 1500), sized_context(c, "Second", 1500)
    url = over_limit_question(c, sf, [first, second])
    fewer = write(c, "PUT", url, {"context_ids": [first]})
    assert fewer.status_code == 200 and len(fewer.get_json()["context_version_ids"]) == 1, fewer.get_json()
    none = write(c, "PUT", url, {"context_ids": []})
    assert none.status_code == 200 and none.get_json()["context_version_ids"] == [], none.get_json()


def test_question_contexts_swap_that_grows_over_the_limit_is_refused(env):
    c, sf, _ = env
    small, large = sized_context(c, "Small", 100), sized_context(c, "Large", 1500)
    url = over_limit_question(c, sf, [small], file_chars=1000)
    swapped = write(c, "PUT", url, {"context_ids": [large]})
    assert swapped.status_code == 400 and swapped.get_json()["error"] != "revision is required: reload the page"
    rid = url.split("/")[3]
    stored = c.get(f"/backend/runs/{rid}/review/questions", headers=hdr(VIEWER)).get_json()["items"][0]
    assert stored["context_ids"] == [small]


def test_question_contexts_added_over_the_limit_are_refused(env):
    c, sf, _ = env
    large = sized_context(c, "Large", 1500)
    url = over_limit_question(c, sf, [])
    added = write(c, "PUT", url, {"context_ids": [large]})
    assert added.status_code == 400 and added.get_json()["error"] != "revision is required: reload the page"


def test_edit_of_an_unknown_question_is_not_found(env):
    c, sf, _ = env
    rid, _ids = seed(sf)
    missing = c.patch(f"/backend/runs/{rid}/review/questions/9999", json={"text": "Q?"}, headers=hdr(EDITOR),
                      query_string={"revision": 0})
    assert missing.status_code == 404 and missing.get_json()["error"] == "question not found", missing.get_json()


# ------------------------------------------------------------------ the revision

REVISION_WRITES = [name for name in WRITES if name != "lock"]
MALFORMED = ["", "²", "٣", "１", " 1", "1 ", "1\n", "-1", "+1", "1.0", "1e3", "0x1", "1\x00", "12345678901"]


def revision_of(sf, rid):
    with sf() as s:
        return s.get(Run, rid).review_revision


def send_revision(c, call, revision, user=EDITOR):
    """``send`` with ``?revision=``; ``None`` sends no query at all."""
    method, path, body = call
    query = {} if revision is None else {"revision": revision}
    return c.open(path, method=method, json=body, headers=hdr(user), query_string=query)


@pytest.mark.parametrize("name", REVISION_WRITES)
def test_every_review_write_needs_the_current_revision_and_adds_one(env, name):
    c, sf, _ = env
    rid, ids = seed(sf, review_revision=3)
    call = write_call(name, rid, ids, context_id(c))
    before = question_rows(sf, rid)
    missing = send_revision(c, call, None)
    assert missing.status_code == 400 and missing.get_json()["error"] == "revision is required: reload the page"
    assert stored_lock(sf, rid) == (None, None)      # the missing revision rolled back the lock it took
    for stale in (0, 2, 4):
        refused = send_revision(c, call, stale)
        assert refused.status_code == 409, (stale, refused.get_json())
    # A stale revision keeps the renewal of the lock, and nothing else changed.
    assert question_rows(sf, rid) == before and stored_lock(sf, rid) == (EDITOR, "Eddie Editor")
    assert revision_of(sf, rid) == 3
    done = send_revision(c, call, 3)
    assert done.status_code == (201 if name == "add" else 200), done.get_json()
    assert revision_of(sf, rid) == 4 and stored_lock(sf, rid) == (EDITOR, "Eddie Editor")
    again = send_revision(c, call, 3)
    assert again.status_code == 409 and revision_of(sf, rid) == 4, again.get_json()


@pytest.mark.parametrize("value", MALFORMED, ids=[f"malformed-{i}" for i in range(len(MALFORMED))])
def test_a_malformed_revision_answers_400_and_takes_no_lock(env, value):
    c, sf, _ = env
    rid, ids = seed(sf, review_revision=1)
    call = write_call("edit", rid, ids, 1)
    before = question_rows(sf, rid)
    refused = send_revision(c, call, value)
    assert refused.status_code == 400, (value, refused.get_json())
    assert question_rows(sf, rid) == before and stored_lock(sf, rid) == (None, None) and revision_of(sf, rid) == 1


def test_a_revision_of_ten_digits_is_read_and_one_of_leading_zeros_equals_the_number(env):
    c, sf, _ = env
    rid, ids = seed(sf, review_revision=1)
    call = write_call("edit", rid, ids, 1)
    assert send_revision(c, call, "9999999999").status_code == 409
    assert revision_of(sf, rid) == 1
    assert send_revision(c, call, "0000000001").status_code == 200
    assert revision_of(sf, rid) == 2


def test_a_revision_of_zero_is_a_value_and_not_a_missing_one(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    done = send_revision(c, write_call("edit", rid, ids, 1), 0)
    assert done.status_code == 200 and revision_of(sf, rid) == 1, done.get_json()


def test_a_body_that_the_rules_refuse_leaves_the_revision_and_the_lock_as_they_were(env):
    c, sf, _ = env
    rid, ids = seed(sf, review_revision=2)
    method, path, _good = write_call("edit", rid, ids, 1)
    refused = c.open(path, method=method, json={"text": ""}, headers=hdr(EDITOR), query_string={"revision": 2})
    assert refused.status_code == 400, refused.get_json()
    assert revision_of(sf, rid) == 2 and stored_lock(sf, rid) == (None, None)


def test_lock_and_unlock_never_change_the_revision_and_ignore_a_bad_one(env):
    c, sf, _ = env
    rid, ids = seed(sf, review_revision=7)
    lock = write_call("lock", rid, ids, 1)
    assert send(c, lock).status_code == 200
    assert send_revision(c, lock, "²").status_code == 200
    assert send_revision(c, lock, 99).status_code == 200
    assert c.post(f"/backend/runs/{rid}/review/unlock", headers=hdr(EDITOR)).status_code == 204
    assert revision_of(sf, rid) == 7


@pytest.mark.parametrize("status", [lifecycle.REVIEW_PENDING, lifecycle.FINISHED])
def test_both_reads_return_the_revision_at_the_top_level(env, status):
    c, sf, _ = env
    rid, _ids = seed(sf, status=status, review_revision=5)
    summary = c.get(f"/backend/runs/{rid}/review", headers=hdr(VIEWER)).get_json()
    assert summary["revision"] == 5 and "revision" not in summary["summary"]
    assert c.get(f"/backend/runs/{rid}/review/questions", headers=hdr(VIEWER)).get_json()["revision"] == 5


def test_a_new_run_reads_revision_zero(env):
    c, sf, _ = env
    rid, _ids = seed(sf)
    assert c.get(f"/backend/runs/{rid}/review", headers=hdr(VIEWER)).get_json()["revision"] == 0
    assert c.get(f"/backend/runs/{rid}/review/questions", headers=hdr(VIEWER)).get_json()["revision"] == 0


def question_contexts_call(c, rid, ids):
    return "PUT", f"/backend/runs/{rid}/questions/{ids['K01']}/contexts", {"context_ids": [context_id(c)]}


def test_a_stale_write_answers_409_with_the_current_revision_even_when_it_is_zero(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    refused = send_revision(c, write_call("edit", rid, ids, 1), 5)
    assert refused.status_code == 409 and refused.get_json()["revision"] == 0, refused.get_json()


def test_a_stale_write_by_the_holder_extends_the_lock_and_a_refused_body_does_not_change_it(env):
    c, sf, _ = env
    rid, ids = seed(sf, review_revision=3)
    hold(sf, rid, EDITOR, 5, "Eddie Editor")
    with sf() as s:
        near_end = s.get(Run, rid).review_lock_until
    stale = send_revision(c, write_call("edit", rid, ids, 1), 2)
    assert stale.status_code == 409, stale.get_json()
    with sf() as s:
        extended = s.get(Run, rid).review_lock_until
    assert extended > near_end and revision_of(sf, rid) == 3
    method, path, _good = write_call("edit", rid, ids, 1)
    bad = c.open(path, method=method, json={"text": ""}, headers=hdr(EDITOR), query_string={"revision": 3})
    assert bad.status_code == 400, bad.get_json()
    with sf() as s:
        assert s.get(Run, rid).review_lock_until == extended and revision_of(sf, rid) == 3


def test_question_contexts_in_review_need_the_current_revision_and_add_one(env):
    c, sf, _ = env
    rid, ids = seed(sf, review_revision=3)
    call = question_contexts_call(c, rid, ids)
    before = question_rows(sf, rid)
    missing = send_revision(c, call, None)
    assert missing.status_code == 400 and missing.get_json()["error"] == "revision is required: reload the page"
    stale = send_revision(c, call, 2)
    assert stale.status_code == 409 and stale.get_json()["revision"] == 3, stale.get_json()
    # The refusals rolled back the lock they took, and nothing else changed.
    assert question_rows(sf, rid) == before and stored_lock(sf, rid) == (None, None) and revision_of(sf, rid) == 3
    done = send_revision(c, call, 3)
    assert done.status_code == 200, done.get_json()
    assert revision_of(sf, rid) == 4 and stored_lock(sf, rid) == (EDITOR, "Eddie Editor")
    assert send_revision(c, call, 3).status_code == 409 and revision_of(sf, rid) == 4


def test_question_contexts_of_a_draft_run_need_no_revision_and_leave_it_as_it_is(env):
    c, sf, _ = env
    rid, ids = seed(sf, status=lifecycle.DRAFT, review_revision=3)
    done = send_revision(c, question_contexts_call(c, rid, ids), None)
    assert done.status_code == 200, done.get_json()
    assert revision_of(sf, rid) == 3 and stored_lock(sf, rid) == (None, None)


@pytest.mark.parametrize("status", [lifecycle.CHECKING_CONFIG, lifecycle.ANSWERING, lifecycle.FINISHED,
                                    lifecycle.CANCELLED])
@pytest.mark.parametrize("revision", [None, 0, 3], ids=["missing", "stale", "current"])
@pytest.mark.parametrize("name", REVISION_WRITES)
def test_a_write_to_a_confirmed_or_cancelled_run_answers_409_confirmed_whatever_revision_it_sends(
        env, name, revision, status):
    c, sf, lookups = env
    rid, ids = seed(sf, status=status, review_revision=3)
    before = question_rows(sf, rid)
    refused = send_revision(c, write_call(name, rid, ids, context_id(c)), revision)
    assert refused.status_code == 409 and refused.get_json()["error"] == CONFIRMED, refused.get_json()
    assert question_rows(sf, rid) == before and revision_of(sf, rid) == 3 and stored_lock(sf, rid) == (None, None)
    assert lookups == []


def test_unlock_of_a_cancelled_run_answers_204_and_leaves_the_revision(env):
    c, sf, _ = env
    rid, _ids = seed(sf, status=lifecycle.CANCELLED, review_revision=3)
    assert c.post(f"/backend/runs/{rid}/review/unlock", headers=hdr(EDITOR)).status_code == 204
    assert revision_of(sf, rid) == 3


@pytest.mark.parametrize("revision", [None, 0], ids=["missing", "stale"])
@pytest.mark.parametrize("name", REVISION_WRITES)
def test_a_write_while_another_editor_holds_the_lock_answers_409_held_before_any_revision_answer(env, name, revision):
    c, sf, _ = env
    rid, ids = seed(sf, review_revision=3)
    hold(sf, rid, ADMIN, 60, "Ada Admin")
    before = question_rows(sf, rid)
    refused = send_revision(c, write_call(name, rid, ids, context_id(c)), revision)
    assert refused.status_code == 409 and refused.get_json()["error"] == HELD, refused.get_json()
    assert question_rows(sf, rid) == before and revision_of(sf, rid) == 3 and stored_lock(sf, rid) == (ADMIN, "Ada Admin")


def test_a_second_tab_of_the_same_editor_cannot_overwrite_a_newer_text(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    url = f"/backend/runs/{rid}/review/questions/{ids['K01']}"
    seen_by_tab_a = c.get(f"/backend/runs/{rid}/review", headers=hdr(EDITOR)).get_json()["revision"]
    tab_b = c.patch(url, json={"text": "Newer text from tab B?"}, headers=hdr(EDITOR), query_string={"revision": seen_by_tab_a})
    assert tab_b.status_code == 200, tab_b.get_json()
    tab_a = c.patch(url, json={"text": "Old dialog of tab A?"}, headers=hdr(EDITOR), query_string={"revision": seen_by_tab_a})
    assert tab_a.status_code == 409 and tab_a.get_json()["revision"] == seen_by_tab_a + 1, tab_a.get_json()
    assert question_rows(sf, rid)[0][1] == "Newer text from tab B?" and revision_of(sf, rid) == seen_by_tab_a + 1
    assert stored_lock(sf, rid) == (EDITOR, "Eddie Editor")


def test_an_editor_whose_lock_expired_cannot_overwrite_the_change_of_another_editor(env):
    c, sf, _ = env
    rid, ids = seed(sf)
    url = f"/backend/runs/{rid}/review/questions/{ids['K01']}"
    seen_by_editor = c.get(f"/backend/runs/{rid}/review", headers=hdr(EDITOR)).get_json()["revision"]
    assert c.post(f"/backend/runs/{rid}/review/lock", headers=hdr(EDITOR)).status_code == 200
    hold(sf, rid, EDITOR, -1, "Eddie Editor")      # the tab of the editor sleeps past the lock
    admin = c.patch(url, json={"text": "Admin change?"}, headers=hdr(ADMIN), query_string={"revision": seen_by_editor})
    assert admin.status_code == 200, admin.get_json()
    assert c.post(f"/backend/runs/{rid}/review/unlock", headers=hdr(ADMIN)).status_code == 204
    stale = c.patch(url, json={"text": "Old dialog after sleep?"}, headers=hdr(EDITOR),
                    query_string={"revision": seen_by_editor})
    assert stale.status_code == 409 and stale.get_json()["revision"] == seen_by_editor + 1, stale.get_json()
    assert question_rows(sf, rid)[0][1] == "Admin change?" and revision_of(sf, rid) == seen_by_editor + 1
    assert stored_lock(sf, rid) == (EDITOR, "Eddie Editor")


@pytest.mark.parametrize("holder", [EDITOR, ADMIN], ids=["same-editor", "other-editor"])
@pytest.mark.parametrize("name", REVISION_WRITES)
def test_an_expired_lock_is_taken_again_when_the_revision_did_not_change(env, name, holder):
    c, sf, _ = env
    rid, ids = seed(sf, review_revision=3)
    hold(sf, rid, holder, -1, NAMES[holder])
    done = send_revision(c, write_call(name, rid, ids, context_id(c)), 3)
    assert done.status_code == (201 if name == "add" else 200), done.get_json()
    assert revision_of(sf, rid) == 4 and stored_lock(sf, rid) == (EDITOR, "Eddie Editor")


# ------------------------------------------------------------------ the language of the review

def language_call(rid, code="fr"):
    return "POST", f"/backend/runs/{rid}/language", {"language": code}


def review_language_of(sf, rid):
    with sf() as s:
        run = s.get(Run, rid)
        return run.language, run.review_language


def test_the_language_in_review_needs_the_current_revision_and_adds_one(env):
    c, sf, _ = env
    rid, _ids = seed(sf, review_revision=3)
    call = language_call(rid)
    missing = send_revision(c, call, None)
    assert missing.status_code == 400 and missing.get_json()["error"] == "revision is required: reload the page"
    for stale in (0, 2, 4):
        refused = send_revision(c, call, stale)
        assert refused.status_code == 409 and refused.get_json()["revision"] == 3, (stale, refused.get_json())
    # The language route rolls back the lock it took on each refusal.
    assert review_language_of(sf, rid) == ("de", None) and stored_lock(sf, rid) == (None, None)
    assert revision_of(sf, rid) == 3
    done = send_revision(c, call, 3)
    assert done.status_code == 200, done.get_json()
    assert (done.get_json()["language"], done.get_json()["review_language"]) == ("de", "fr")
    assert review_language_of(sf, rid) == ("de", "fr") and revision_of(sf, rid) == 4
    assert stored_lock(sf, rid) == (EDITOR, "Eddie Editor")


def test_the_same_language_again_in_review_adds_one_to_the_revision_and_writes_no_event(env):
    c, sf, _ = env
    rid, _ids = seed(sf, review_revision=3)
    assert send_revision(c, language_call(rid), 3).status_code == 200
    again = send_revision(c, language_call(rid), 4)
    assert again.status_code == 200 and revision_of(sf, rid) == 5, again.get_json()
    with sf() as s:
        assert s.query(RunEvent).filter_by(run_id=rid, stage="review_language").count() == 1


def test_the_language_in_review_is_refused_to_a_viewer_and_changes_nothing(env):
    c, sf, _ = env
    rid, _ids = seed(sf, review_revision=3)
    refused = send_revision(c, language_call(rid), 3, user=VIEWER)
    assert refused.status_code == 403
    assert review_language_of(sf, rid) == ("de", None) and revision_of(sf, rid) == 3
    assert stored_lock(sf, rid) == (None, None)


@pytest.mark.parametrize("revision", [None, 0, 3], ids=["missing", "stale", "current"])
def test_the_language_in_review_answers_409_held_while_another_editor_holds_the_lock(env, revision):
    c, sf, _ = env
    rid, _ids = seed(sf, review_revision=3)
    hold(sf, rid, ADMIN, 60, "Ada Admin")
    refused = send_revision(c, language_call(rid), revision)
    assert refused.status_code == 409 and refused.get_json()["error"] == HELD, refused.get_json()
    assert review_language_of(sf, rid) == ("de", None) and revision_of(sf, rid) == 3
    assert stored_lock(sf, rid) == (ADMIN, "Ada Admin")


def test_the_language_in_review_takes_over_an_expired_lock(env):
    c, sf, _ = env
    rid, _ids = seed(sf, review_revision=3)
    hold(sf, rid, ADMIN, -1, "Ada Admin")
    done = send_revision(c, language_call(rid), 3)
    assert done.status_code == 200 and stored_lock(sf, rid) == (EDITOR, "Eddie Editor")


@pytest.mark.parametrize("status", [lifecycle.ANSWERING, lifecycle.FINISHED, lifecycle.CANCELLED, lifecycle.PAUSED])
def test_the_language_after_review_needs_no_revision_and_leaves_the_review_alone(env, status):
    c, sf, lookups = env
    rid, _ids = seed(sf, status=status, review_revision=3, progress={"total": 5})
    done = send_revision(c, language_call(rid), None)
    assert done.status_code == 200, done.get_json()
    assert review_language_of(sf, rid) == ("fr", None) and revision_of(sf, rid) == 3
    assert stored_lock(sf, rid) == (None, None) and lookups == []


def test_the_review_summary_shows_the_language_of_the_review_after_the_change(env):
    c, sf, _ = env
    rid, _ids = seed(sf, progress={"total": 5})
    assert c.get(f"/backend/runs/{rid}/review", headers=hdr(VIEWER)).get_json()["summary"]["language"] == "de"
    assert send_revision(c, language_call(rid), 0).status_code == 200
    summary = c.get(f"/backend/runs/{rid}/review", headers=hdr(VIEWER)).get_json()
    assert summary["summary"]["language"] == "fr" and summary["revision"] == 1


# ------------------------------------------------------------------ names that the lock stores

def test_a_question_contexts_write_that_finds_the_run_in_review_after_the_name_read_stores_the_label(env, monkeypatch):
    from plugins.questionnaire_plugin.routes import runs as runs_routes
    c, sf, _ = env
    rid, ids = seed(sf, review_revision=3)
    # The run was a draft when the route looked for the name, so the lookup gave none.
    monkeypatch.setattr(runs_routes, "review_editor_name", lambda module, actor, run_id: None)
    done = send_revision(c, question_contexts_call(c, rid, ids), 3)
    assert done.status_code == 200, done.get_json()
    assert stored_lock(sf, rid) == (EDITOR, f"User {EDITOR}")
    shown = c.get(f"/backend/runs/{rid}/review", headers=hdr(VIEWER)).get_json()["lock"]
    assert shown["editor_name"] == f"User {EDITOR}"


# ------------------------------------------------------------------ cancel under a lock

def test_cancel_of_a_run_in_review_ignores_the_lock_and_the_revision_and_stops_the_holder(env):
    c, sf, _ = env
    rid, ids = seed(sf, review_revision=3)
    hold(sf, rid, ADMIN, 60, "Ada Admin")
    cancelled = c.post(f"/backend/runs/{rid}/cancel", headers=hdr(EDITOR))
    assert cancelled.status_code == 202 and cancelled.get_json()["status"] == lifecycle.CANCELLED, cancelled.get_json()
    holder = send_revision(c, write_call("edit", rid, ids, 1), 3, user=ADMIN)
    assert holder.status_code == 409 and holder.get_json()["error"] == CONFIRMED, holder.get_json()
    assert revision_of(sf, rid) == 3
