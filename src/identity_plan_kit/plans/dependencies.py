"""Plans FastAPI dependencies."""

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING, Annotated, Any

import anyio
from fastapi import Depends, HTTPException, Request, Response, status

from identity_plan_kit.auth.dependencies import CurrentUser
from identity_plan_kit.plans.domain.exceptions import (
    IdempotencyKeyReusedError,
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

        # Served from the user-plan cache (with built-in expiry check) like
        # requires_feature — avoids opening a UoW + 2 DB queries per request.
        result = await plan_service.get_user_plan_with_details(user.id)
        if result is None:
            raise UserPlanNotFoundError()
        user_plan, _plan = result

        if plan_code and user_plan.plan_code != plan_code:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Required plan: {plan_code}",
            )

    return Depends(dependency)


def requires_feature(
    feature_code: str,
    consume: int = 0,
    include_headers: bool = True,
    refund_on_error: bool = False,
    refund_on_cancel: bool = False,
) -> Callable[..., Any]:
    """
    Dependency that requires access to a feature and optionally consumes quota.

    Returns UsageInfo containing current usage state (used, limit, remaining).
    This allows endpoints to include usage information in their responses
    without additional database queries.

    **Idempotency Support:**

    When ``consume > 0`` and the request includes an ``X-Idempotency-Key`` header,
    a key is charged once. A repeat of a key that was already charged (a
    double-click, a proxy retry) gets 409 ``IDEMPOTENCY_KEY_REUSED`` and the
    endpoint does not run, so one charge never pays for two runs. A repeat that
    arrives while the first request is still charging waits for it, then gets
    the same 409.

    **Refunds:**

    With ``refund_on_error=True`` the quota goes back when the endpoint raises
    any exception (provider timeout, ``HTTPException``, a bug), since the user
    got no result. A cancelled request (server shutdown, client disconnect on a
    streaming response) keeps the charge by default, because the work already
    ran and may have cost money; ``refund_on_cancel=True`` gives it back too.
    A refund also frees the request's ``X-Idempotency-Key``, so the client can
    retry with the same key. A process that is killed mid-request cannot run
    its refund: that charge stays.

    **Credits:**

    For a feature with a ``credit_cost``, ``consume`` also takes
    ``consume * credit_cost`` from the plan's ``credits`` limit (a refund returns
    both), ``usage.credits`` is the pool, and ``include_headers`` adds
    ``X-Credits-Cost`` (what this request took; the cost per unit when
    ``consume=0``), ``X-Credits-Remaining`` and ``X-Credits-Limit``. The
    ``X-Quota-*`` headers stay about the feature.

    Usage:
        @app.post("/api/generate")
        async def generate(
            user: CurrentUser,
            usage: Annotated[
                UsageInfo, requires_feature("ai_generation", consume=1, refund_on_error=True)
            ],
        ):
            # usage contains: used, limit, remaining, period
            # Client can include X-Idempotency-Key header against double-charges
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
        include_headers: If True, adds X-Quota-* (and X-Credits-*) headers to the response
        refund_on_error: If True, gives the quota back when the endpoint raises
        refund_on_cancel: If True, gives the quota back when the request is cancelled

    Returns:
        FastAPI dependency that yields UsageInfo

    Raises:
        ValueError: If a refund option is set without ``consume > 0``

    The dependency raises ``IdempotencyKeyReusedError`` (409) for a repeated key.
    """
    refunds = refund_on_error or refund_on_cancel
    if refunds and consume <= 0:
        msg = "refund_on_error/refund_on_cancel need consume > 0"
        raise ValueError(msg)

    async def check(
        request: Request, response: Response, user: CurrentUser
    ) -> tuple[UsageInfo, str | None]:
        """Return (usage, idempotency key). Every request that returns was charged."""
        kit: IdentityPlanKit = request.app.state.identity_plan_kit
        plan_service = kit.plan_service
        idempotency_key: str | None = None

        if consume > 0:
            # Extract idempotency key from header for safe retries. Any length
            # and characters: the service hashes it into the state-store key.
            idempotency_key = request.headers.get("X-Idempotency-Key") or None

            usage_info, charged = await plan_service.charge_quota(
                user_id=user.id,
                feature_code=feature_code,
                amount=consume,
                idempotency_key=idempotency_key,
            )
            # A replay charged nothing: running the endpoint would be free.
            if not charged:
                raise IdempotencyKeyReusedError()
        else:
            # Just check access and get current usage info
            usage_info = await plan_service.get_usage_info(
                user_id=user.id,
                feature_code=feature_code,
            )

        # Add quota headers to response.
        # QuotaExceededError / UserPlanNotFoundError / PlanExpiredError /
        # FeatureNotAvailableError propagate to the exception handlers, which
        # add their own error codes and quota headers.
        if include_headers:
            response.headers["X-Quota-Limit"] = str(usage_info.limit)
            response.headers["X-Quota-Used"] = str(usage_info.used)
            response.headers["X-Quota-Remaining"] = str(usage_info.remaining)
            if usage_info.period:
                response.headers["X-Quota-Period"] = usage_info.period

            pool, cost = usage_info.credits, usage_info.credit_cost
            if pool is not None and cost is not None:
                response.headers["X-Credits-Cost"] = str(consume * cost if consume > 0 else cost)
                response.headers["X-Credits-Remaining"] = str(pool.remaining)
                response.headers["X-Credits-Limit"] = str(pool.limit)

        return usage_info, idempotency_key

    async def dependency(request: Request, response: Response, user: CurrentUser) -> UsageInfo:
        usage_info, _key = await check(request, response, user)
        return usage_info

    async def refunding_dependency(
        request: Request, response: Response, user: CurrentUser
    ) -> AsyncIterator[UsageInfo]:
        usage_info, idempotency_key = await check(request, response, user)

        async def refund(reason: str) -> None:
            kit: IdentityPlanKit = request.app.state.identity_plan_kit
            try:
                await kit.plan_service.release_quota(
                    user_id=user.id,
                    feature_code=feature_code,
                    amount=consume,
                    idempotency_key=idempotency_key,
                    charge=usage_info,
                )
            except Exception:
                # Never hide the endpoint's own exception behind a refund failure.
                logger.exception(
                    "quota_refund_failed",
                    user_id=str(user.id),
                    feature=feature_code,
                    reason=reason,
                )

        try:
            yield usage_info
        except asyncio.CancelledError:
            if refund_on_cancel:
                # Under anyio a cancelled scope cancels every later await too.
                # FastAPI only shields dependency teardown itself in recent
                # releases; on older supported ones (0.115) the unshielded
                # refund is cancelled mid-query.
                with anyio.CancelScope(shield=True):
                    await refund("cancelled")
            else:
                logger.info("quota_kept_on_cancel", user_id=str(user.id), feature=feature_code)
            raise
        except Exception:
            if refund_on_error:
                await refund("error")
            raise

    return Depends(refunding_dependency if refunds else dependency)


def feature_usage(
    feature_code: str,
    consume: int = 0,
    include_headers: bool = True,
    refund_on_error: bool = False,
    refund_on_cancel: bool = False,
) -> Any:
    """
    Type alias factory for requires_feature dependency.

    Provides cleaner type annotations in endpoint definitions:

        @app.post("/api/generate")
        async def generate(
            user: CurrentUser,
            usage: feature_usage("ai_generation", consume=1),
        ):
            # Client can include X-Idempotency-Key header for safe retries
            return {"success": True, "remaining": usage.remaining}

    This is equivalent to:
        usage: Annotated[UsageInfo, requires_feature("ai_generation", consume=1)]

    **Idempotency:** When ``consume > 0``, the ``X-Idempotency-Key`` request header
    enables safe retries without double-deducting quota.

    Args:
        feature_code: Required feature code
        consume: Amount of quota to consume (0 = just check access)
        include_headers: If True, adds X-Quota-* headers to the response
        refund_on_error: If True, gives the quota back when the endpoint raises
        refund_on_cancel: If True, gives the quota back when the request is cancelled

    Returns:
        Annotated type hint with the dependency
    """
    return Annotated[
        UsageInfo,
        requires_feature(feature_code, consume, include_headers, refund_on_error, refund_on_cancel),
    ]


# Backwards-compatible alias. The previous PascalCase name collided with the
# ``FeatureUsage`` domain entity in ``plans.domain.entities``; kept as an
# alias so existing user code keeps working while new code uses ``feature_usage``.
FeatureUsage = feature_usage
