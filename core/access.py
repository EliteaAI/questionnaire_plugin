"""Access policy (PLAN.md §8): pure decisions over method, path and roles.

The Flask guard in ``web/auth.py`` resolves identity and roles and then asks this
module. Keeping the policy pure makes every rule unit-testable without a server.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .platform.roles import RoleSet

READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Server-side admin-only areas (hidden in the UI as well, but enforced here).
ADMIN_PREFIXES = ("/backend/settings", "/backend/gold-sets", "/backend/evaluations")
API_PREFIX = "/backend/"
_EXPORT_CREATE = re.compile(r"/backend/runs/[0-9]+/exports")


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""


def decide(method: str, path: str, roles: RoleSet) -> Decision:
    method = method.upper()
    if not roles.is_member:
        return Decision(False, "not_member")
    if any(path == prefix or path.startswith(prefix + "/") for prefix in ADMIN_PREFIXES):
        return Decision(roles.is_admin, "admin_only")
    if method == "DELETE":
        return Decision(roles.is_admin, "admin_only")
    if method in READ_METHODS:
        return Decision(True)
    # A viewer downloads Excel from a run that has no export yet, so the one export-create
    # path is open to every member; the longer path of a single export stays closed.
    if method == "POST" and _EXPORT_CREATE.fullmatch(path):
        return Decision(True)
    # POST / PUT / PATCH: editors and admins; viewers are read-only (decision 2026-11-05).
    return Decision(roles.can_edit, "read_only")
