"""The UI page answers on every path that the descriptor and the platform use."""

import json

import pytest

from plugins.questionnaire_plugin.core.platform.roles import StaticRoleResolver
from plugins.questionnaire_plugin.core.settings import Settings
from plugins.questionnaire_plugin.routes import ui as ui_routes
from plugins.questionnaire_plugin.tests.conftest import make_plugin_app

SECRET = "proxy-secret-proxy-secret"
USER, STRANGER, PROJECT = 10, 13, 1
MARKER = "<!-- questionnaire_ui_config -->"


@pytest.fixture
def client(session_factory, sqlite_url, tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text(f"<html><head>{MARKER}</head></html>", encoding="utf-8")
    monkeypatch.setattr(ui_routes, "_dist_dir", lambda: str(tmp_path))
    settings = Settings(database_url=sqlite_url, ui_host_shared_secret=SECRET)
    roles = StaticRoleResolver({(PROJECT, USER): ["viewer"]})
    app, _module = make_plugin_app(session_factory, settings, roles)
    return app.test_client()


def headers(user=USER, project=PROJECT):
    return {"X-User-Id": str(user), "X-Project-Id": str(project), "X-Questionnaire-Proxy-Secret": SECRET}


def config_of(response):
    body = response.get_data(as_text=True)
    prefix = "window.questionnaire_ui_config = "
    start = body.index(prefix) + len(prefix)
    return json.loads(body[start:body.index(";</script>", start)])


@pytest.mark.parametrize("path,toolkit_id", [
    ("/ui/", None),
    ("/ui/5", 5),
    ("/ui/1/5", 5),
    ("/ui/1/", None),
])
def test_ui_page_is_served_on_every_path_form(client, path, toolkit_id):
    response = client.get(path, headers=headers())
    assert response.status_code == 200, response.get_data(as_text=True)
    assert config_of(response)["toolkit_id"] == toolkit_id


def test_project_in_the_path_never_replaces_the_project_of_the_guard(client):
    response = client.get("/ui/7/5", headers=headers())
    assert response.status_code == 200, response.get_data(as_text=True)
    assert config_of(response)["project_id"] == PROJECT


@pytest.mark.parametrize("path", ["/ui/1/5", "/ui/1/"])
def test_ui_page_on_the_project_paths_keeps_the_guard(client, path):
    assert client.get(path).status_code == 403
    assert client.get(path, headers=headers(user=STRANGER)).status_code == 403


@pytest.mark.parametrize("path", ["/ui/abc/5", "/ui/1/abc", "/ui/abc/"])
def test_non_numeric_id_does_not_match(client, path):
    assert client.get(path, headers=headers()).status_code == 404
