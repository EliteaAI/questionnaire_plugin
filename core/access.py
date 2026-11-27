"""Access policy (PLAN.md §8): pure decisions over method, path and roles.

The Flask guard in ``web/auth.py`` resolves identity and roles and then asks this
module. Keeping the policy pure makes every rule unit-testable without a server.
"""

from __future__ import annotations

from dataclasses import dataclass

from .platform.roles import RoleSet

READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Server-side admin-only areas (hidden in the UI as well, but enforced here).
ADMIN_PREFIXES = ("/backend/settings", "/backend/gold-sets", "/backend/evaluations")
# Editor-only areas: a viewer is refused even to read them (the UI hides Chat from viewers too).
# The source pickers list credentials and toolkits; only a user who adds or edits a source needs them.
EDITOR_PREFIXES = ("/backend/chat", "/backend/sources/credentials", "/backend/sources/toolkits")
API_PREFIX = "/backend/"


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
    if any(path == prefix or path.startswith(prefix + "/") for prefix in EDITOR_PREFIXES):
        return Decision(roles.can_edit, "editor_only")
    if method == "DELETE":
        return Decision(roles.is_admin, "admin_only")
    if method in READ_METHODS:
        return Decision(True)
    # POST / PUT / PATCH: editors and admins. A viewer reads and downloads; the export build
    # stays with editors because it writes a file to the project storage, which the platform
    # refuses for the viewer role.
    return Decision(roles.can_edit, "read_only")
