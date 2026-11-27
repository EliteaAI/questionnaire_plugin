import pytest

from plugins.questionnaire_plugin.core.access import decide
from plugins.questionnaire_plugin.core.platform.roles import (
    CachingRoleResolver, RoleSet, RpcRoleResolver, StaticRoleResolver,
)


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
