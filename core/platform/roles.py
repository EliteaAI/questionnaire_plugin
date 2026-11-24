"""Project roles of a user, resolved through the platform.

The provider never trusts a role sent by the client. Roles come from pylon_main's
``admin`` plugin over the Pylon RPC bus (``admin_get_user_roles``), which is the only
place that knows project membership. The resolver is injected so the API uses the
real bus and the tests use a static mapping.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable, Protocol


ADMIN_ROLES = frozenset({"admin", "super_admin"})
EDITOR_ROLES = frozenset({*ADMIN_ROLES, "editor"})


@dataclass(frozen=True)
class RoleSet:
    """Roles of one user in one project."""

    names: frozenset[str]

    @property
    def is_member(self) -> bool:
        return bool(self.names)

    @property
    def is_admin(self) -> bool:
        # Stricter than pylon_main ``admin_check_user_is_admin`` (any name that contains
        # "admin"): a role such as "not-admin" must not open Settings, so the name must be
        # exactly "admin". "super_admin" is a platform role that the auth_core migration
        # 202604161400 adds as a project role, and its members administer the app too.
        return any(name.lower() in ADMIN_ROLES for name in self.names)

    @property
    def can_edit(self) -> bool:
        # An allowlist, not "anything but viewer": the platform lets a project define its own
        # role names, and an unknown role must fail closed to read-only.
        return any(name.lower() in EDITOR_ROLES for name in self.names)

    @classmethod
    def of(cls, names: Iterable[str]) -> "RoleSet":
        return cls(frozenset(str(n) for n in names))


EMPTY_ROLES = RoleSet(frozenset())


class RoleResolver(Protocol):
    """Resolves the roles of ``user_id`` in ``project_id``; empty when not a member."""

    def resolve(self, project_id: int, user_id: int) -> RoleSet: ...


class RpcRoleResolver:
    """Reads roles over the Pylon RPC bus.

    ``rpc_call`` is ``context.rpc_manager.timeout(seconds)`` (or ``.call``); it must
    expose ``admin_get_user_roles(project_id, user_id)`` returning role dicts with a
    ``name`` key, as ``pylon_main/plugins/admin/rpc/roles.py`` does.
    """

    def __init__(self, rpc_call) -> None:
        self._rpc_call = rpc_call

    def resolve(self, project_id: int, user_id: int) -> RoleSet:
        roles = self._rpc_call.admin_get_user_roles(project_id=project_id, user_id=user_id)
        if not roles:
            return EMPTY_ROLES
        return RoleSet.of(role["name"] for role in roles if isinstance(role, dict) and role.get("name"))


class StaticRoleResolver:
    """Test double: ``{(project_id, user_id): ["admin", ...]}``."""

    def __init__(self, mapping: dict[tuple[int, int], Iterable[str]] | None = None) -> None:
        self.mapping = {k: RoleSet.of(v) for k, v in (mapping or {}).items()}
        self.calls = 0

    def resolve(self, project_id: int, user_id: int) -> RoleSet:
        self.calls += 1
        return self.mapping.get((project_id, user_id), EMPTY_ROLES)


class CachingRoleResolver:
    """TTL cache in front of another resolver (PLAN.md §8: five minutes).

    A failure of the inner resolver is not cached and propagates to the caller, which
    answers 503: a user is never granted roles the platform did not confirm.
    """

    def __init__(self, inner: RoleResolver, ttl_seconds: float = 300.0,
                 clock: Callable[[], float] = time.monotonic, max_entries: int = 10_000) -> None:
        self._inner = inner
        self._ttl = float(ttl_seconds)
        self._clock = clock
        self._max_entries = max_entries
        self._entries: dict[tuple[int, int], tuple[float, RoleSet]] = {}
        self._lock = threading.Lock()

    def resolve(self, project_id: int, user_id: int) -> RoleSet:
        key = (int(project_id), int(user_id))
        now = self._clock()
        with self._lock:
            hit = self._entries.get(key)
            if hit is not None and hit[0] > now:
                return hit[1]
        roles = self._inner.resolve(project_id, user_id)
        with self._lock:
            if len(self._entries) >= self._max_entries:
                self._evict_expired(now)
                if len(self._entries) >= self._max_entries:
                    self._entries.pop(next(iter(self._entries)))
            self._entries[key] = (now + self._ttl, roles)
        return roles

    def invalidate(self, project_id: int | None = None, user_id: int | None = None) -> None:
        with self._lock:
            if project_id is None and user_id is None:
                self._entries.clear()
                return
            for key in [k for k in self._entries
                        if (project_id is None or k[0] == project_id)
                        and (user_id is None or k[1] == user_id)]:
                self._entries.pop(key, None)

    def _evict_expired(self, now: float) -> None:
        for key in [k for k, (exp, _) in self._entries.items() if exp <= now]:
            self._entries.pop(key, None)
