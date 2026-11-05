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
    assert created.status_code == 201 and created.get_json()["status"] == "created"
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
