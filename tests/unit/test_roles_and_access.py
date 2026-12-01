import logging
import queue
import types

import pytest

from plugins.questionnaire_plugin.core.access import decide
from plugins.questionnaire_plugin.core.platform import roles as platform_roles
from plugins.questionnaire_plugin.core.platform.roles import (
    CachingRoleResolver, RoleSet, RpcRoleResolver, StaticRoleResolver,
)
from plugins.questionnaire_plugin.methods import init as methods_init


def test_roleset_rules():
    assert not RoleSet.of(["viewer"]).can_edit
    assert RoleSet.of(["editor"]).can_edit
    assert not RoleSet.of([]).is_member


@pytest.mark.parametrize("names,can_edit", [
    (["admin"], True),
    (["super_admin"], True),
    (["editor"], True),
    (["EDITOR"], True),
    (["viewer", "editor"], True),
    (["viewer"], False),
    (["Viewer"], False),
    (["reviewer"], False),
    (["not-editor"], False),
    (["Project Editor"], False),
    (["viewer", "my-custom-tag"], False),
    (["system"], False),
    ([], False),
])
def test_edit_needs_an_allowlisted_role_name(names, can_edit):
    assert RoleSet.of(names).can_edit is can_edit


@pytest.mark.parametrize("names,is_admin", [
    (["admin"], True),
    (["ADMIN"], True),
    (["super_admin"], True),
    (["Super_Admin"], True),
    (["not-admin"], False),
    (["Project Admin"], False),
    (["editor"], False),
])
def test_admin_needs_the_exact_role_name(names, is_admin):
    assert RoleSet.of(names).is_admin is is_admin


def test_rpc_resolver_reads_role_names():
    class Rpc:
        def admin_get_user_roles(self, project_id, user_id):
            assert (project_id, user_id) == (5, 7)
            return [{"id": 1, "name": "editor"}, {"id": 2, "name": "viewer"}, "junk"]
    assert RpcRoleResolver(Rpc()).resolve(5, 7).names == frozenset({"editor", "viewer"})


def test_cache_ttl_and_failure_not_cached():
    inner = StaticRoleResolver({(1, 1): ["editor"]})
    now = [100.0]
    cache = CachingRoleResolver(inner, ttl_seconds=300, clock=lambda: now[0])
    assert cache.resolve(1, 1).can_edit and inner.calls == 1
    cache.resolve(1, 1); assert inner.calls == 1
    now[0] += 301
    cache.resolve(1, 1); assert inner.calls == 2

    class Failing:
        def resolve(self, p, u):
            raise RuntimeError("bus down")
    failing = CachingRoleResolver(Failing(), ttl_seconds=300)
    with pytest.raises(RuntimeError):
        failing.resolve(1, 1)


class UserRpc:
    """Answers ``auth_get_user`` only; an exception given as the answer is raised."""

    def __init__(self, answer):
        self.answer = answer
        self.asked = []

    def auth_get_user(self, user_id=None, email=None, name=None):
        self.asked.append((user_id, email, name))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_display_name_asks_by_user_id_and_returns_the_name():
    rpc = UserRpc({"id": 7, "email": "ada@example.com", "name": "Ada Lovelace"})
    assert platform_roles.display_name(rpc, 7) == "Ada Lovelace"
    assert rpc.asked == [(7, None, None)]


def test_display_name_keeps_non_ascii_letters_and_trims_the_ends():
    rpc = UserRpc({"name": "  Zoë Åström 李雷 \n"})
    assert platform_roles.display_name(rpc, 7) == "Zoë Åström 李雷"


@pytest.mark.parametrize("error", [
    RuntimeError("No such user found: id=7"),
    queue.Empty(),
    AttributeError("auth_get_user"),
], ids=["unknown-user", "rpc-timeout", "no-such-rpc"])
def test_display_name_is_none_and_logged_when_the_lookup_fails(error, caplog):
    with caplog.at_level(logging.WARNING):
        assert platform_roles.display_name(UserRpc(error), 7) is None
    assert "name lookup failed for user 7" in caplog.text


@pytest.mark.parametrize("answer", [
    None, [], "Ada", {}, {"name": None}, {"name": ""}, {"name": " \t "}, {"name": 42}, {"name": ["Ada"]},
], ids=["no-answer", "list", "bare-text", "no-key", "null", "empty", "blank", "number", "list-name"])
def test_display_name_is_none_when_the_answer_holds_no_name(answer):
    assert platform_roles.display_name(UserRpc(answer), 7) is None


@pytest.mark.parametrize("length,kept", [(254, 254), (255, 255), (256, 255), (2550, 255)])
def test_display_name_is_cut_to_the_width_of_the_stored_name(length, kept):
    # The platform column has no limit; the cut counts characters, not bytes.
    assert platform_roles.display_name(UserRpc({"name": "é" * length}), 7) == "é" * kept


def test_plugin_start_wires_the_name_lookup_through_the_timed_rpc_proxy(monkeypatch):
    rpc = UserRpc({"name": "Ada Lovelace"})
    timeouts = []

    def timeout(seconds):
        timeouts.append(seconds)
        return rpc

    monkeypatch.setattr(methods_init, "make_engine", lambda url: types.SimpleNamespace(dispose=lambda: None))
    monkeypatch.setattr(methods_init, "upgrade_head", lambda url: None)
    monkeypatch.setattr(methods_init, "make_session_factory", lambda engine: None)
    monkeypatch.setattr(methods_init, "install_guard", lambda app, settings, resolver: None)
    module = types.SimpleNamespace(
        descriptor=types.SimpleNamespace(
            app=None, config={"database_url": "sqlite://", "ui_host_shared_secret": "a" * 16}),
        context=types.SimpleNamespace(rpc_manager=types.SimpleNamespace(timeout=timeout)),
    )
    methods_init.Method.init_core(module)
    assert module.user_name_of(7) == "Ada Lovelace"
    assert rpc.asked == [(7, None, None)]
    assert timeouts == [methods_init.RPC_TIMEOUT_SECONDS]


@pytest.mark.parametrize("method,path,roles,allowed", [
    ("GET", "/backend/runs", ["viewer"], True),
    ("POST", "/backend/runs", ["viewer"], False),
    ("POST", "/backend/runs", ["editor"], True),
    ("DELETE", "/backend/runs/1", ["editor"], False),
    ("DELETE", "/backend/runs/1", ["admin"], True),
    ("GET", "/backend/settings", ["editor"], False),
    ("GET", "/backend/settings", ["admin"], True),
    ("PUT", "/backend/settings/x", ["editor"], False),
    ("GET", "/ui/", ["viewer"], True),
    ("GET", "/backend/runs", [], False),
    ("POST", "/backend/runs/1/exports", ["viewer"], False),
    ("POST", "/backend/runs/1/exports", ["editor"], True),
    ("POST", "/backend/runs/1/exports", ["admin"], True),
    ("GET", "/backend/runs/1/exports/2/download", ["viewer"], True),
    ("POST", "/backend/runs/1/exports/2", ["viewer"], False),
    ("POST", "/backend/runs/1/start", ["viewer"], False),
    ("POST", "/backend/runs/1/exports", [], False),
    ("GET", "/backend/settings", ["not-admin"], False),
    ("POST", "/backend/runs", ["custom-role"], False),
    ("POST", "/backend/runs", ["viewer", "custom-tag"], False),
    ("GET", "/backend/runs", ["custom-role"], True),
    ("GET", "/backend/chat", ["viewer"], False),
    ("GET", "/backend/chat/sessions", ["viewer"], False),
    ("POST", "/backend/chat/sessions", ["viewer"], False),
    ("GET", "/backend/chat", ["custom-role"], False),
    ("GET", "/backend/chat/sessions", ["editor"], True),
    ("GET", "/backend/chat", ["admin"], True),
    ("GET", "/backend/chatter", ["viewer"], True),
    ("GET", "/backend/sources/credentials", ["viewer"], False),
    ("GET", "/backend/sources/toolkits", ["viewer"], False),
    ("GET", "/backend/sources/toolkits/4/indexes", ["viewer"], False),
    ("GET", "/backend/sources/toolkits/4/indexes", ["editor"], True),
    ("GET", "/backend/sources/credentials", ["admin"], True),
    ("GET", "/backend/sources/4", ["viewer"], True),
    ("GET", "/backend/sources/credentials_x", ["viewer"], True),
])
def test_policy_matrix(method, path, roles, allowed):
    assert decide(method, path, RoleSet.of(roles)).allowed is allowed


def test_admin_prefix_has_a_path_boundary():
    assert decide("GET", "/backend/settings", RoleSet.of(["editor"])).allowed is False
    assert decide("GET", "/backend/settings/run.retries", RoleSet.of(["editor"])).allowed is False
    assert decide("GET", "/backend/settings_summary", RoleSet.of(["editor"])).allowed is True
