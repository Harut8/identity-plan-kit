"""Plans module - Subscription plans and usage tracking."""

from identity_plan_kit.plans.dependencies import (
    FeatureUsage,
    feature_usage,
    requires_feature,
    requires_plan,
)
from identity_plan_kit.plans.domain.entities import (
    CREDITS_FEATURE_CODE,
    Feature,
    Plan,
    PlanLimit,
    UserPlan,
)
from identity_plan_kit.plans.domain.exceptions import (
    FeatureNotAvailableError,
    FeatureNotFoundError,
    IdempotencyKeyInProgressError,
    IdempotencyKeyReusedError,
    InvalidCustomLimitsError,
    InvalidPlanDatesError,
    PlanAssignmentError,
    PlanAuthorizationError,
    PlanExpiredError,
    PlanNotFoundError,
    QuotaExceededError,
    UserPlanNotFoundError,
)
from identity_plan_kit.plans.dto.responses import QuotaResponse
from identity_plan_kit.plans.dto.usage import UsageInfo
from identity_plan_kit.plans.repositories.plan_repo import PlanRepository
from identity_plan_kit.plans.repositories.usage_repo import UsageRepository
from identity_plan_kit.plans.uow import PlansUnitOfWork

__all__ = [
    # Constants
    "CREDITS_FEATURE_CODE",
    # Entities
    "Feature",
    # Exceptions
    "FeatureNotAvailableError",
    "FeatureNotFoundError",
    # Dependencies
    "FeatureUsage",
    "IdempotencyKeyInProgressError",
    "IdempotencyKeyReusedError",
    "InvalidCustomLimitsError",
    "InvalidPlanDatesError",
    "Plan",
    "PlanAssignmentError",
    "PlanAuthorizationError",
    "PlanExpiredError",
    "PlanLimit",
    "PlanNotFoundError",
    # Repositories (for direct use with external sessions)
    "PlanRepository",
    # Unit of Work
    "PlansUnitOfWork",
    "QuotaExceededError",
    # DTOs
    "QuotaResponse",
    "UsageInfo",
    "UsageRepository",
    "UserPlan",
    "UserPlanNotFoundError",
    "feature_usage",
    "requires_feature",
    "requires_plan",
]
