"""Platform access for the Questionnaire provider (framework-free)."""

from .client import (
    IndexMeta,
    PlatformAuth,
    PlatformClient,
    ProjectBudget,
    SearchHit,
    ToolInvocation,
    ToolkitsPage,
)
from .errors import (
    BudgetExceeded,
    CredentialExpired,
    GovernanceRefused,
    NotFound,
    PlatformError,
    PlatformTimeout,
    PlatformUnavailable,
    RateLimited,
)
from .fake import FakePlatformClient

__all__ = [
    "BudgetExceeded",
    "CredentialExpired",
    "FakePlatformClient",
    "GovernanceRefused",
    "IndexMeta",
    "NotFound",
    "PlatformAuth",
    "PlatformClient",
    "PlatformError",
    "PlatformTimeout",
    "PlatformUnavailable",
    "ProjectBudget",
    "RateLimited",
    "SearchHit",
    "ToolInvocation",
    "ToolkitsPage",
]
