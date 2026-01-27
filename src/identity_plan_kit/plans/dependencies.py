"""Plans FastAPI dependencies."""

from collections.abc import Callable
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends, HTTPException, Request, Response, status

from identity_plan_kit.auth.dependencies import CurrentUser
from identity_plan_kit.plans.domain.exceptions import (
    FeatureNotAvailableError,
    PlanExpiredError,
    QuotaExceededError,
    UserPlanNotFoundError,
)
from identity_plan_kit.plans.dto.usage import UsageInfo
from identity_plan_kit.shared.logging import get_logger

if TYPE_CHECKING:
    from identity_plan_kit import IdentityPlanKit
logger = get_logger(__name__)


def requires_plan(plan_code: str | None = None) -> Callable[..., Any]:
    """
    Dependency that requires user to have an active plan.

    Optionally requires a specific plan.

    Usage:
        @app.get("/pro/feature")
        @requires_plan("pro")
        async def pro_feature(user: CurrentUser):
            ...

        @app.get("/any-plan")
        @requires_plan()
        async def any_plan_feature(user: CurrentUser):
            ...

    Args:
        plan_code: Required plan code (None = any plan)

    Returns:
        FastAPI dependency
    """

    async def dependency(
        request: Request,
        user: CurrentUser,
    ) -> None:
        kit = request.app.state.identity_plan_kit
        plan_service = kit.plan_service

        try:
            user_plan = await plan_service.get_user_plan(user.id)

            if plan_code and user_plan.plan_code != plan_code:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Required plan: {plan_code}",
                )

        except UserPlanNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail="No active subscription plan",
            ) from None
        except PlanExpiredError:
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail="Subscription plan has expired",
            ) from None

    return Depends(dependency)


def requires_feature(
    feature_code: str,
    consume: int = 0,
    include_headers: bool = True,
) -> Callable[..., Any]:
    """
    Dependency that requires access to a feature and optionally consumes quota.

    Returns UsageInfo containing current usage state (used, limit, remaining).
    This allows endpoints to include usage information in their responses
    without additional database queries.

    Usage:
        @app.post("/api/generate")
        async def generate(
            user: CurrentUser,
            usage: Annotated[UsageInfo, requires_feature("ai_generation", consume=1)],
        ):
            # usage contains: used, limit, remaining, period
            return {"success": True, "usage": usage_to_dict(usage)}

        @app.get("/api/exports")
        async def list_exports(
            user: CurrentUser,
            _: Annotated[UsageInfo, requires_feature("exports")],  # Just check access
        ):
            ...

    Args:
        feature_code: Required feature code
        consume: Amount of quota to consume (0 = just check access)
        include_headers: If True, adds X-Quota-* headers to the response

    Returns:
        FastAPI dependency that yields UsageInfo
    """

    async def dependency(
        request: Request,
        response: Response,
        user: CurrentUser,
    ) -> UsageInfo:
        kit: IdentityPlanKit = request.app.state.identity_plan_kit
        plan_service = kit.plan_service

        try:
            if consume > 0:
                # Check and consume quota - returns UsageInfo
                usage_info = await plan_service.check_and_consume_quota(
                    user_id=user.id,
                    feature_code=feature_code,
                    amount=consume,
                )
            else:
                # Just check access and get current usage info
                usage_info = await plan_service.get_usage_info(
                    user_id=user.id,
                    feature_code=feature_code,
                )

            # Add quota headers to response
            if include_headers:
                response.headers["X-Quota-Limit"] = str(usage_info.limit)
                response.headers["X-Quota-Used"] = str(usage_info.used)
                response.headers["X-Quota-Remaining"] = str(usage_info.remaining)
                if usage_info.period:
                    response.headers["X-Quota-Period"] = usage_info.period

            return usage_info

        except UserPlanNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail="No active subscription plan",
            ) from None
        except PlanExpiredError:
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail="Subscription plan has expired",
            ) from None
        except FeatureNotAvailableError as e:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=str(e),
            ) from None
        except QuotaExceededError as e:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=str(e),
                headers={
                    "X-Quota-Limit": str(e.limit),
                    "X-Quota-Used": str(e.used),
                    "X-Quota-Remaining": str(e.remaining),
                },
            ) from None

    return Depends(dependency)


def FeatureUsage(  # noqa: N802 - intentionally PascalCase for type alias convention
    feature_code: str,
    consume: int = 0,
    include_headers: bool = True,
) -> Any:
    """
    Type alias factory for requires_feature dependency.

    Provides cleaner type annotations in endpoint definitions:

        @app.post("/api/generate")
        async def generate(
            user: CurrentUser,
            usage: FeatureUsage("ai_generation", consume=1),
        ):
            return {"success": True, "remaining": usage.remaining}

    This is equivalent to:
        usage: Annotated[UsageInfo, requires_feature("ai_generation", consume=1)]

    Args:
        feature_code: Required feature code
        consume: Amount of quota to consume (0 = just check access)
        include_headers: If True, adds X-Quota-* headers to the response

    Returns:
        Annotated type hint with the dependency
    """
    return Annotated[UsageInfo, requires_feature(feature_code, consume, include_headers)]
