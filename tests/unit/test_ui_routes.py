"""The UI page answers on every path that the descriptor and the platform use."""

import base64
import hashlib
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


@pytest.mark.parametrize("path", ["/ui/1/5/", "/ui/1/5"])
def test_project_page_answers_with_and_without_a_trailing_slash(client, path):
    response = client.get(path, headers=headers())
    assert response.status_code == 200 and config_of(response)["toolkit_id"] == 5


@pytest.fixture
def assets(tmp_path):
    folder = tmp_path / "assets"
    folder.mkdir()
    (folder / "index-Bx3k9aQz.js").write_text("console.log(1)", encoding="utf-8")
    (folder / "logo.svg").write_text("<svg/>", encoding="utf-8")
    return folder


@pytest.mark.parametrize("prefix", ["/ui/assets", "/ui/5/assets", "/ui/1/5/assets"])
def test_assets_are_served_on_every_path_form(client, assets, prefix):
    response = client.get(f"{prefix}/index-Bx3k9aQz.js", headers=headers())
    assert response.status_code == 200 and response.get_data(as_text=True) == "console.log(1)"
    assert client.get(f"{prefix}/../index.html", headers=headers()).status_code == 404


def test_hashed_assets_are_cached_for_a_year_and_other_files_are_rechecked(client, assets):
    hashed = client.get("/ui/1/5/assets/index-Bx3k9aQz.js", headers=headers())
    assert hashed.headers["Cache-Control"] == "public, max-age=31536000, immutable"
    assert hashed.headers["X-Content-Type-Options"] == "nosniff"
    assert client.get("/ui/assets/logo.svg", headers=headers()).headers["Cache-Control"] == "no-cache"
    assert client.get("/ui/1/5", headers=headers()).headers["Cache-Control"] == "no-store"


def test_assets_keep_the_guard(client, assets):
    assert client.get("/ui/1/5/assets/index-Bx3k9aQz.js").status_code == 403
    assert client.get("/ui/1/5/assets/index-Bx3k9aQz.js", headers=headers(user=STRANGER)).status_code == 403


def test_config_script_cannot_be_ended_by_user_text(client, monkeypatch):
    from plugins.questionnaire_plugin.web import auth

    real = auth.Actor.to_dict
    monkeypatch.setattr(auth.Actor, "to_dict", lambda self: {**real(self), "name": "</script><script>x()</script> & \u2028\u2029"})
    body = client.get("/ui/1/5", headers=headers()).get_data(as_text=True)
    assert body.count("</script>") == 1 and "<script>x()" not in body
    assert "\\u003c/script\\u003e" in body and "\\u2028" in body and "\u2028" not in body and "\u2029" not in body
    assert config_of(client.get("/ui/1/5", headers=headers()))["user"]["name"].startswith("</script>")


def test_page_has_a_content_security_policy_that_allows_its_own_config_script(client):
    response = client.get("/ui/1/5", headers=headers())
    policy = dict(part.strip().split(" ", 1) for part in response.headers["Content-Security-Policy"].split(";"))
    body = response.get_data(as_text=True)
    script = body[body.index("<script>") + len("<script>"):body.index("</script>")]
    digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii")
    assert f"'sha256-{digest}'" in policy["script-src"] and "unsafe-inline" not in policy["script-src"]
    assert policy["frame-ancestors"] == "'self'" and policy["connect-src"] == "'self'"
    assert {"script-src", "connect-src", "img-src", "style-src", "frame-ancestors"} <= set(policy)


@pytest.mark.parametrize("path", ["/ui/abc/5", "/ui/1/abc", "/ui/abc/"])
def test_non_numeric_id_does_not_match(client, path):
    assert client.get(path, headers=headers()).status_code == 404
