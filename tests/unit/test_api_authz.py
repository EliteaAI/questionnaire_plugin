"""Authorization matrix over the real routes (PLAN.md §10.5): owner/admin, editor,
viewer, foreign project, unauthenticated, and a request that bypasses ui_host."""

import pytest

from plugins.questionnaire_plugin.core.db.models import Run
from plugins.questionnaire_plugin.core.platform.roles import StaticRoleResolver
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.tests.conftest import make_plugin_app

SECRET = "proxy-secret-proxy-secret"
ADMIN, EDITOR, VIEWER, STRANGER = 10, 11, 12, 13
P1, P2 = 1, 2


@pytest.fixture
def app(session_factory, sqlite_url):
    settings = Settings(database_url=sqlite_url, ui_host_shared_secret=SECRET)
    roles = StaticRoleResolver({
        (P1, ADMIN): ["admin"], (P1, EDITOR): ["editor"], (P1, VIEWER): ["viewer"],
        (P2, ADMIN): ["admin"],
    })
    flask_app, _module = make_plugin_app(session_factory, settings, roles)
    with session_factory() as s:
        s.add(Run(project_id=P1, name="p1 run")); s.add(Run(project_id=P2, name="p2 run")); s.commit()
    return flask_app


def hdr(user, project=P1, secret=SECRET):
    h = {"X-User-Id": str(user), "X-Project-Id": str(project)}
    if secret is not None:
        h["X-Questionnaire-Proxy-Secret"] = secret
    return h


def test_health_is_the_only_open_route(app):
    c = app.test_client()
    assert c.get("/health").status_code in (200, 503)
    assert c.get("/backend/runs").status_code == 403
    assert c.get("/ui/").status_code == 403
    assert c.get("/descriptor").status_code == 403


def test_wrong_or_missing_secret_is_refused_even_with_identity(app):
    c = app.test_client()
    assert c.get("/backend/me", headers=hdr(ADMIN, secret=None)).status_code == 403
    assert c.get("/backend/me", headers=hdr(ADMIN, secret="wrong-wrong-wrong-wrong")).status_code == 403


def test_bad_identity_headers(app):
    c = app.test_client()
    assert c.get("/backend/me", headers={"X-Questionnaire-Proxy-Secret": SECRET}).status_code == 400
    assert c.get("/backend/me", headers=hdr("abc")).status_code == 400
    assert c.get("/backend/me", headers=hdr(-1)).status_code == 400


def test_me_reports_roles(app):
    c = app.test_client()
    body = c.get("/backend/me", headers=hdr(ADMIN)).get_json()
    assert body == {"user_id": ADMIN, "project_id": P1, "roles": ["admin"], "is_admin": True, "can_edit": True}
    body = c.get("/backend/me", headers=hdr(VIEWER)).get_json()
    assert body["is_admin"] is False and body["can_edit"] is False


def test_non_member_and_foreign_project(app):
    c = app.test_client()
    assert c.get("/backend/runs", headers=hdr(STRANGER)).status_code == 403
    # a member of project 2 only: project 1 data is invisible
    assert c.get("/backend/runs", headers=hdr(EDITOR, project=P2)).status_code == 403
    runs = c.get("/backend/runs", headers=hdr(ADMIN, project=P2)).get_json()
    assert [r["name"] for r in runs["items"]] == ["p2 run"]
    p1_id = c.get("/backend/runs", headers=hdr(ADMIN, project=P1)).get_json()["items"][0]["id"]
    assert c.get(f"/backend/runs/{p1_id}", headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.delete(f"/backend/runs/{p1_id}", headers=hdr(ADMIN, project=P2)).status_code == 404


def test_viewer_is_read_only(app):
    c = app.test_client()
    assert c.get("/backend/runs", headers=hdr(VIEWER)).status_code == 200
    assert c.post("/backend/runs", json={"name": "x"}, headers=hdr(VIEWER)).status_code == 403
    assert c.get("/backend/settings", headers=hdr(VIEWER)).status_code == 403


def test_editor_can_create_but_not_delete_or_touch_settings(app):
    c = app.test_client()
    created = c.post("/backend/runs", json={"name": "new"}, headers=hdr(EDITOR))
    assert created.status_code == 201 and created.get_json()["status"] == "draft"
    rid = created.get_json()["id"]
    assert c.get(f"/backend/runs/{rid}", headers=hdr(EDITOR)).get_json()["events"][0]["message"] == "run created"
    assert c.delete(f"/backend/runs/{rid}", headers=hdr(EDITOR)).status_code == 403
    assert c.get("/backend/settings", headers=hdr(EDITOR)).status_code == 403
    assert c.put("/backend/settings/run.retries", json={"value": 5}, headers=hdr(EDITOR)).status_code == 403
    assert c.post("/backend/runs", json={"name": "x", "bogus": 1}, headers=hdr(EDITOR)).status_code == 400
    assert c.post("/backend/runs", data="not json", content_type="text/plain", headers=hdr(EDITOR)).status_code == 400


def test_admin_settings_and_delete(app):
    c = app.test_client()
    items = c.get("/backend/settings", headers=hdr(ADMIN)).get_json()["items"]
    retries = next(i for i in items if i["key"] == "run.retries")
    assert retries["is_default"] and retries["value"] == 3
    assert c.put("/backend/settings/run.retries", json={"value": 5}, headers=hdr(ADMIN)).get_json()["version"] == 1
    assert c.put("/backend/settings/run.retries", json={"value": 6}, headers=hdr(ADMIN)).get_json()["version"] == 2
    assert c.put("/backend/settings/nope", json={"value": 6}, headers=hdr(ADMIN)).status_code == 404
    assert c.put("/backend/settings/run.retries", json={"value": "three"}, headers=hdr(ADMIN)).status_code == 400
    assert c.put("/backend/settings/run.show_suggestions", json={"value": 1}, headers=hdr(ADMIN)).status_code == 400
    assert c.put("/backend/settings/search.cut_off", json={"value": 0.2}, headers=hdr(ADMIN)).status_code == 200
    assert c.put("/backend/settings/run.retries", json={"value": 6, "x": 1}, headers=hdr(ADMIN)).status_code == 400
    items = c.get("/backend/settings", headers=hdr(ADMIN)).get_json()["items"]
    assert next(i for i in items if i["key"] == "run.retries")["value"] == 6
    # project 2 does not see project 1's override
    items2 = c.get("/backend/settings", headers=hdr(ADMIN, project=P2)).get_json()["items"]
    assert next(i for i in items2 if i["key"] == "run.retries")["is_default"]
    assert c.post("/backend/settings/run.retries/reset", headers=hdr(ADMIN)).status_code == 200
    rid = c.get("/backend/runs", headers=hdr(ADMIN)).get_json()["items"][0]["id"]
    assert c.delete(f"/backend/runs/{rid}", headers=hdr(ADMIN)).status_code == 200
    assert c.get(f"/backend/runs/{rid}", headers=hdr(ADMIN)).status_code == 404


def test_descriptor_route_is_redacted(app):
    c = app.test_client()
    body = c.get("/descriptor", headers=hdr(VIEWER)).get_json()
    assert SECRET not in str(body)


# ------------------------------------------------------------------ M1 routes: full matrix (review fix 5)

STRANGER_ID = STRANGER


@pytest.fixture
def m1(session_factory, sqlite_url):
    """Project 1 holds one of everything the M1 routes address; project 2 has its own admin."""
    import datetime as dt
    from plugins.questionnaire_plugin.core.db.models import (
        Evaluation, GoldSet, RunAnswer, RunExport, RunQuestion, Source,
    )
    from plugins.questionnaire_plugin.core.platform.fake import FakePlatformClient
    settings = Settings(database_url=sqlite_url, ui_host_shared_secret=SECRET, platform_api_url="http://platform",
                        credential_key=__import__("cryptography.fernet", fromlist=["Fernet"]).Fernet.generate_key().decode())
    roles = StaticRoleResolver({(P1, ADMIN): ["admin"], (P1, EDITOR): ["editor"], (P1, VIEWER): ["viewer"],
                                (P2, ADMIN): ["admin"]})
    fake = FakePlatformClient()
    flask_app, _ = make_plugin_app(session_factory, settings, roles, platform=fake)
    now = dt.datetime.now(dt.timezone.utc)
    with session_factory() as s:
        src = Source(project_id=P1, name="Lib", type="uploaded_files", scope={}, status="ok", toolkit_id=1, index_name="qsrc1")
        run = Run(project_id=P1, name="r", status="answering", stage="answering", source_ids=[1],
                  files=[{"name": "a.xlsx", "size": 1, "key": "runs/1/input/a.xlsx"}])
        s.add_all([src, run]); s.flush()
        q = RunQuestion(project_id=P1, run_id=run.id, ordinal=1, client_number="K1", text_original="q", location={})
        s.add(q); s.flush()
        s.add(RunAnswer(project_id=P1, run_id=run.id, run_question_id=q.id, attempt=1, status="answered",
                        answer_en="a", created_at=now))
        export = RunExport(project_id=P1, run_id=run.id, kind="partial", artifact_key="runs/1/export/x.xlsx",
                           created_at=now, row_count=1)
        gold = GoldSet(project_id=P1, name="g")
        s.add_all([export, gold]); s.flush()
        ev = Evaluation(project_id=P1, gold_set_id=gold.id, run_id=run.id, scores={})
        s.add(ev); s.commit()
        ids = {"sid": src.id, "rid": run.id, "eid": export.id, "gid": gold.id, "evid": ev.id}
    fake.ensure_bucket(P1, "questionnaire-1-runs")
    fake.upload_artifact(P1, "questionnaire-1-runs", "runs/1/export/x.xlsx", b"PK")
    fake.ensure_bucket(P1, "questionnaire-1-src-1")
    return flask_app.test_client(), ids


# (method, path, body) for every route added in M1 that addresses an object of project 1
M1_OBJECT_READS = [
    ("GET", "/backend/sources/{sid}", None),
    ("GET", "/backend/sources/{sid}/syncs", None),
    ("GET", "/backend/sources/{sid}/catalog", None),
    ("GET", "/backend/runs/{rid}/answers", None),
    ("GET", "/backend/runs/{rid}/sources/{sid}/items", None),
    ("GET", "/backend/runs/{rid}/exports", None),
    ("GET", "/backend/runs/{rid}/exports/{eid}/download", None),
]
M1_OBJECT_WRITES = [
    ("POST", "/backend/sources/{sid}/files", {"files": [{"name": "a.pdf"}]}),
    ("PATCH", "/backend/sources/{sid}", {"name": "renamed"}),
    ("POST", "/backend/sources/{sid}/sync", {}),
    ("POST", "/backend/runs/{rid}/files", {"files": [{"name": "a.xlsx"}]}),
    ("POST", "/backend/runs/{rid}/start", None),
    ("POST", "/backend/runs/{rid}/resume", None),
    ("POST", "/backend/runs/{rid}/continue", None),
    ("POST", "/backend/runs/{rid}/pause", None),
    ("POST", "/backend/runs/{rid}/cancel", None),
    ("POST", "/backend/runs/{rid}/exports", None),
]
M1_ADMIN_LISTS = [
    ("GET", "/backend/gold-sets", None),
    ("GET", "/backend/evaluations", None),
]
M1_ADMIN_ONLY = [
    ("GET", "/backend/gold-sets/{gid}", None),
    ("GET", "/backend/evaluations/{evid}", None),
    ("POST", "/backend/evaluations", {"gold_set_id": "{gid}", "run_id": "{rid}"}),
    ("GET", "/backend/evaluations/compare?a={evid}&b={evid}", None),
    ("DELETE", "/backend/sources/{sid}", None),
]
# routes that take no object of project 1: a foreign admin gets no 404, only the role checks apply
M1_ADMIN_UPLOADS = [
    ("POST", "/backend/gold-sets/uploads", None),
    ("POST", "/backend/gold-sets/preview", {"file": "gold.xlsx"}),
    ("POST", "/backend/gold-sets", {"name": "x", "file": "gold.xlsx"}),
]
M1_CREATES = [
    ("POST", "/backend/sources", {"name": "x"}),
    ("POST", "/backend/runs", {"name": "x", "source_ids": []}),
]


def _call(client, method, path, body, ids, headers):
    path = path.format(**ids)
    if isinstance(body, dict):
        body = {k: (int(v.format(**ids)) if isinstance(v, str) and v.startswith("{") else v) for k, v in body.items()}
    return client.open(path, method=method, json=body, headers=headers)


@pytest.mark.parametrize("method,path,body", M1_OBJECT_READS + M1_OBJECT_WRITES + M1_ADMIN_ONLY + M1_ADMIN_LISTS
                         + M1_ADMIN_UPLOADS + M1_CREATES)
def test_m1_unauthenticated_and_non_members_are_refused(m1, method, path, body):
    client, ids = m1
    assert _call(client, method, path, body, ids, {}).status_code == 403                       # no proxy secret
    assert _call(client, method, path, body, ids, hdr(ADMIN, secret=None)).status_code == 403  # identity without secret
    assert _call(client, method, path, body, ids, hdr(STRANGER_ID)).status_code == 403         # not a project member


@pytest.mark.parametrize("method,path,body", M1_OBJECT_READS + M1_OBJECT_WRITES + M1_ADMIN_ONLY)
def test_m1_foreign_project_actor_gets_404_not_data(m1, method, path, body):
    """An admin of project 2 addressing project 1's objects through project 2 sees nothing."""
    client, ids = m1
    response = _call(client, method, path, body, ids, hdr(ADMIN, project=P2))
    assert response.status_code == 404, (method, path, response.status_code, response.data[:200])


@pytest.mark.parametrize("method,path,body", M1_OBJECT_WRITES + M1_CREATES)
def test_m1_viewer_cannot_write(m1, method, path, body):
    client, ids = m1
    assert _call(client, method, path, body, ids, hdr(VIEWER)).status_code == 403


@pytest.mark.parametrize("method,path,body", M1_OBJECT_READS)
def test_m1_viewer_can_read(m1, method, path, body):
    client, ids = m1
    assert _call(client, method, path, body, ids, hdr(VIEWER)).status_code == 200


@pytest.mark.parametrize("method,path,body", M1_ADMIN_ONLY + M1_ADMIN_LISTS + M1_ADMIN_UPLOADS)
def test_m1_admin_only_routes_refuse_editors_and_viewers(m1, method, path, body):
    client, ids = m1
    assert _call(client, method, path, body, ids, hdr(EDITOR)).status_code == 403
    assert _call(client, method, path, body, ids, hdr(VIEWER)).status_code == 403


def test_m1_lists_are_scoped_for_the_foreign_admin(m1):
    client, ids = m1
    assert client.get("/backend/sources", headers=hdr(ADMIN, project=P2)).get_json()["total"] == 0
    assert client.get("/backend/gold-sets", headers=hdr(ADMIN, project=P2)).get_json()["items"] == []
    assert client.get("/backend/evaluations", headers=hdr(ADMIN, project=P2)).get_json()["items"] == []


def test_clone_route_follows_the_role_rules(app, session_factory):
    from plugins.questionnaire_plugin.core.db.base import utcnow
    from plugins.questionnaire_plugin.core.db.models import Source
    with session_factory() as s:
        s.add(Source(project_id=P1, name="Lib", type="uploaded_files", scope={}, status="ok"))
        s.flush()
        run = Run(project_id=P1, name="done", status="finished", source_ids=[1], queued_at=utcnow(),
                  files=[{"name": "a.xlsx", "size": 1, "key": "runs/1/input/a.xlsx"}])
        s.add(run)
        s.commit()
        run_id = run.id
    c = app.test_client()
    path = f"/backend/runs/{run_id}/clone"
    assert c.post(path).status_code == 403
    assert c.post(path, headers=hdr(STRANGER)).status_code == 403
    assert c.post(path, headers=hdr(VIEWER)).status_code == 403
    assert c.post(path, headers=hdr(ADMIN, project=P2)).status_code == 404
    editor = c.post(path, headers=hdr(EDITOR))
    assert editor.status_code == 201 and editor.get_json()["relation"] == "clone"
    assert c.post(path, headers=hdr(ADMIN)).status_code == 201


def test_context_routes_follow_the_role_rules(app):
    c = app.test_client()
    body = {"name": "Glossary", "text": "Acme means Acme Corp."}
    assert c.get("/backend/contexts", headers=hdr(STRANGER)).status_code == 403
    assert c.get("/backend/contexts", headers=hdr(VIEWER)).status_code == 200
    assert c.post("/backend/contexts", json=body, headers=hdr(VIEWER)).status_code == 403
    cid = c.post("/backend/contexts", json=body, headers=hdr(EDITOR)).get_json()["id"]
    assert c.put(f"/backend/contexts/{cid}", json={"name": "Terms"}, headers=hdr(VIEWER)).status_code == 403
    assert c.post(f"/backend/contexts/{cid}/copy", headers=hdr(VIEWER)).status_code == 403
    assert c.post("/backend/configs", json={"name": "Bank"}, headers=hdr(VIEWER)).status_code == 403
    assert c.post("/backend/configs", json={"name": "Bank"}, headers=hdr(STRANGER)).status_code == 403
    made = c.post("/backend/configs", json={"name": "Bank"}, headers=hdr(EDITOR))
    assert made.status_code == 201
    assert c.get(f"/backend/configs/{made.get_json()['id']}/contexts", headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.put("/backend/configs/1/contexts", json={}, headers=hdr(VIEWER)).status_code == 403
    assert c.get("/backend/configs/1/contexts", headers=hdr(STRANGER)).status_code == 403
    assert c.delete(f"/backend/contexts/{cid}", headers=hdr(EDITOR)).status_code == 403
    assert c.delete(f"/backend/contexts/{cid}", headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.delete(f"/backend/contexts/{cid}", headers=hdr(ADMIN)).status_code == 200


def test_config_routes_follow_the_access_policy(app):
    c = app.test_client()
    made = c.post("/backend/configs", json={"name": "Bank", "guidance": "g"}, headers=hdr(EDITOR))
    assert made.status_code == 201
    base = f"/backend/configs/{made.get_json()['id']}"
    own_reads = [base, f"{base}/versions", f"{base}/versions/1", f"{base}/compare?from=1&to=1"]
    list_reads = ["/backend/configs", "/backend/configs/defaults"]
    writes = [("POST", "/backend/configs", {"name": "X"}, 201), ("PUT", base, {"base_version": 1}, 200),
              ("POST", f"{base}/copy", None, 201)]
    for path in own_reads + list_reads:
        assert c.get(path, headers=hdr(VIEWER)).status_code == 200, path
        assert c.get(path, headers=hdr(EDITOR)).status_code == 200, path
        assert c.get(path, headers=hdr(STRANGER)).status_code == 403, path
        assert c.get(path).status_code == 403, path
    for path in own_reads:
        assert c.get(path, headers=hdr(ADMIN, project=P2)).status_code == 404, path
    assert c.get("/backend/configs", headers=hdr(ADMIN, project=P2)).get_json()["total"] == 0
    assert c.get("/backend/configs/defaults", headers=hdr(ADMIN, project=P2)).status_code == 200
    for method, path, body, ok in writes:
        assert c.open(path, method=method, json=body, headers=hdr(VIEWER)).status_code == 403, path
        assert c.open(path, method=method, json=body, headers=hdr(STRANGER)).status_code == 403, path
        assert c.open(path, method=method, json=body, headers=hdr(EDITOR)).status_code == ok, path
    assert c.put(base, json={"base_version": 2, "sources": [1]}, headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.post(f"{base}/copy", headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.delete(base, headers=hdr(ADMIN)).status_code == 405


def test_the_answer_route_is_for_editors_only(app):
    c = app.test_client()
    made = c.post("/backend/configs", json={"name": "Bank", "exclusions": [{"kind": "text", "text": "Quarterly Revenue Forecast"}]},
                  headers=hdr(EDITOR))
    path = f"/backend/configs/{made.get_json()['id']}/exclusions/answers"
    body = {"base_version": 1, "answers": [{"position": 0, "text": "Quarterly Revenue Forecast", "remove": True}]}
    assert c.post(path, json=body, headers=hdr(VIEWER)).status_code == 403
    assert c.post(path, json=body, headers=hdr(STRANGER)).status_code == 403
    assert c.post(path, json=body).status_code == 403
    assert c.post(path, json=body, headers=hdr(ADMIN, project=P2)).status_code == 404
    assert c.get(path, headers=hdr(EDITOR)).status_code == 405
    assert c.post(path, json=body, headers=hdr(EDITOR)).status_code == 200


def test_viewer_is_refused_to_set_a_category_column_or_file_types(app):
    c = app.test_client()
    settings = {"site_url": "https://example.sharepoint.com/sites/team", "credential": "sp-cred", "library": "Docs",
                "category_field": "_Category", "file_types": [".pdf"]}
    body = {"name": "Team", "type": "sharepoint", "settings": settings}
    assert c.post("/backend/sources", json=body, headers=hdr(VIEWER)).status_code == 403
    assert c.post("/backend/sources", json=body, headers=hdr(STRANGER)).status_code == 403
    assert c.patch("/backend/sources/1", json={"settings": {"category_field": "_Category"}}, headers=hdr(VIEWER)).status_code == 403
    assert c.patch("/backend/sources/1", json={"settings": {"file_types": [".pdf"]}}, headers=hdr(VIEWER)).status_code == 403
