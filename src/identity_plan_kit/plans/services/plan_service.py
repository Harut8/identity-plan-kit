"""Plan service for subscription and usage management."""

import asyncio
import hashlib
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, TypeVar
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from identity_plan_kit.auth.domain.exceptions import UserNotFoundError
from identity_plan_kit.config import IdentityPlanKitConfig
from identity_plan_kit.plans.cache.plan_cache import PlanCache
from identity_plan_kit.plans.cache.user_plan_cache import UserPlanCache
from identity_plan_kit.plans.domain.entities import (
    CREDITS_FEATURE_CODE,
    Feature,
    PeriodType,
    Plan,
    PlanLimit,
    UserPlan,
    find_invalid_custom_limits,
)
from identity_plan_kit.plans.domain.exceptions import (
    FeatureNotAvailableError,
    FeatureNotFoundError,
    ForeignKeyViolationError,
    IdempotencyKeyInProgressError,
    InvalidCustomLimitsError,
    InvalidPlanDatesError,
    PlanAuthorizationError,
    PlanExpiredError,
    PlanNotFoundError,
    QuotaExceededError,
    UserPlanNotFoundError,
)
from identity_plan_kit.plans.dto.usage import UsageInfo
from identity_plan_kit.plans.repositories.usage_repo import (
    QuotaExceededInRepoError,
    period_range,
    utc_today,
)
from identity_plan_kit.plans.uow import PlansUnitOfWork
from identity_plan_kit.shared.exceptions import ValidationError
from identity_plan_kit.shared.logging import get_logger
from identity_plan_kit.shared.state_store import StateStore, StateStoreManager

logger = get_logger(__name__)

# Type for authorization callback: (operation, target_user_id, caller_context) -> bool
AuthorizationCallback = Callable[[str, UUID, dict[str, Any] | None], Awaitable[bool]]

# Prefix for quota idempotency keys in state store
QUOTA_IDEMPOTENCY_PREFIX = "quota_idem:"
# Claim held by the one request charging for an idempotency key.
QUOTA_IDEMPOTENCY_IN_FLIGHT_SUFFIX = ":in_flight"
# Outlives any charge (UoW timeouts) and frees the key of an owner that crashed.
QUOTA_IDEMPOTENCY_IN_FLIGHT_TTL_SECONDS = 30
# How long a duplicate waits for the owner's result before answering 409.
QUOTA_IDEMPOTENCY_WAIT_SECONDS = 10.0
QUOTA_IDEMPOTENCY_POLL_SECONDS = 0.05

# Bound on per-key fetch lock dicts to prevent unbounded growth under
# high-cardinality user_id / plan_code traffic.
MAX_FETCH_LOCKS = 10_000

# How many oldest entries to probe when evicting from a fetch-lock dict.
_FETCH_LOCK_EVICT_PROBES = 16

# Key type for the per-key fetch-lock dicts (str plan codes, UUID user ids).
_LockKeyT = TypeVar("_LockKeyT")


def _evict_unlocked_lock(locks: OrderedDict[_LockKeyT, asyncio.Lock]) -> None:
    """
    Probe oldest entries in ``locks`` and drop the first one that is not held.

    Mirrors ``RBACService._evict_unlocked_fetch_locks``. Unconditional
    ``popitem(last=False)`` can evict a lock that a coroutine still holds,
    which defeats the stampede protection. If every probed lock is held the
    dict briefly exceeds ``MAX_FETCH_LOCKS`` — reclaimed on the next call.
    """
    candidates: list[_LockKeyT] = []
    for key in locks:
        candidates.append(key)
        if len(candidates) >= _FETCH_LOCK_EVICT_PROBES:
            break
    for key in candidates:
        existing = locks.get(key)
        if existing is not None and not existing.locked():
            del locks[key]
            return


def _quota_idempotency_cache_key(
    user_id: UUID, feature_code: str, amount: int, idempotency_key: str
) -> str:
    """
    Scope the key server-side (user/feature/amount).

    The raw key is client-controlled: an unscoped key would let any
    authenticated user replay another user's key (or another feature/amount)
    and receive a cached success without any plan/quota check.

    Hashed, because the state store rejects long keys and most punctuation
    (base64, spaces), and a rejected key would mean no idempotency at all.
    """
    digest = hashlib.sha256(f"{feature_code}\0{amount}\0{idempotency_key}".encode()).hexdigest()
    return f"{QUOTA_IDEMPOTENCY_PREFIX}{user_id}:{digest}"


def _remaining(limit: int, used: int) -> int:
    """Quota left; -1 only for unlimited. Usage can exceed a limit that was lowered."""
    return -1 if limit == -1 else max(0, limit - used)


def _usage_info(user_plan: UserPlan, limit: PlanLimit, used: int, today: date) -> UsageInfo:
    """Usage of one limit in the period that contains ``today``."""
    # Explicit None check: a custom limit of 0 is a limit.
    custom_limit = user_plan.get_custom_limit(limit.feature_code)
    effective_limit = custom_limit if custom_limit is not None else limit.limit
    # The first monthly period exists for every plan; unpaid, it holds no allowance.
    if limit.period == PeriodType.MONTHLY and user_plan.is_unpaid and effective_limit > 0:
        effective_limit = 0
    paid_through = user_plan.paid_through
    period_start, period_end = period_range(
        limit.period, on=today, anchor=user_plan.started_at, paid_through=paid_through
    )
    return UsageInfo(
        feature_code=limit.feature_code,
        used=used,
        limit=effective_limit,
        period=limit.period.value if limit.period else None,
        remaining=_remaining(effective_limit, used),
        period_start=period_start,
        period_end=period_end,
        no_reset=limit.period == PeriodType.MONTHLY
        and period_end + timedelta(days=1) >= paid_through,
    )


def _paid_until_for(user_plan: UserPlan, ends_at: date, paid_until: date | None) -> date | None:
    """The ``paid_until`` to store when a plan's end date is set.

    Once a plan has one, a new end date must say what is paid: the old date kept
    silently could hold back a renewal, and dropped silently it would refill the
    limits of a grace period.
    """
    if paid_until is None:
        if user_plan.paid_until is not None and ends_at != user_plan.ends_at:
            raise InvalidPlanDatesError(
                message=(
                    "this plan has a paid_until date: pass paid_until with the new ends_at "
                    f"({user_plan.paid_until} to only extend access, a later date for a renewal)"
                ),
                started_at=user_plan.started_at,
                ends_at=ends_at,
            )
        return user_plan.paid_until
    if paid_until > ends_at:
        raise InvalidPlanDatesError(
            message=f"paid_until ({paid_until}) can't be after ends_at ({ends_at})",
            started_at=user_plan.started_at,
            ends_at=ends_at,
        )
    return paid_until


def _credit_pool(user_plan: UserPlan, plan: Plan, limit: PlanLimit) -> PlanLimit | None:
    """The credits limit this feature also charges, or None when it costs no credits.

    Fails closed: a plan that has the feature but no credits limit doesn't grant it.
    """
    if limit.credit_cost is None:
        return None
    pool = plan.get_feature_limit(CREDITS_FEATURE_CODE)
    if pool is None:
        logger.warning(
            "credits_limit_missing",
            feature=limit.feature_code,
            plan_code=user_plan.plan_code,
        )
        raise FeatureNotAvailableError(limit.feature_code, user_plan.plan_code)
    return pool


def _usage_info_to_cached(info: UsageInfo) -> dict[str, object]:
    """JSON payload of a charge's result, for idempotency replays."""
    return {
        "feature_code": info.feature_code,
        "used": info.used,
        "limit": info.limit,
        "period": info.period,
        "remaining": info.remaining,
        "period_end": info.period_end.isoformat() if info.period_end else None,
        "credit_cost": info.credit_cost,
        "no_reset": info.no_reset,
        "credits": _usage_info_to_cached(info.credits) if info.credits else None,
    }


def _usage_info_from_cached(cached: dict[str, object], feature_code: str) -> UsageInfo | None:
    """
    Rebuild a ``UsageInfo`` from a cached idempotency payload.

    The payload comes back from the state store as untyped JSON; an
    unexpected shape degrades to a cache miss (``None``) instead of crashing
    or constructing a ``UsageInfo`` with wrongly-typed fields. Payloads written
    by the previous version lack the period end and the credits fields.
    """
    used = cached.get("used", 0)
    limit = cached.get("limit", 0)
    remaining = cached.get("remaining", 0)
    period = cached.get("period")
    period_end = cached.get("period_end")
    credit_cost = cached.get("credit_cost")
    credits_payload = cached.get("credits")
    if not (
        isinstance(used, int)
        and isinstance(limit, int)
        and isinstance(remaining, int)
        and (period is None or isinstance(period, str))
        and (period_end is None or isinstance(period_end, str))
        and (credit_cost is None or isinstance(credit_cost, int))
    ):
        return None

    try:
        end = date.fromisoformat(period_end) if period_end else None
    except ValueError:
        return None

    pool: UsageInfo | None = None
    if credits_payload is not None:
        if not isinstance(credits_payload, dict):
            return None
        pool = _usage_info_from_cached(
            {str(key): value for key, value in credits_payload.items()}, CREDITS_FEATURE_CODE
        )
        if pool is None:
            return None

    return UsageInfo(
        feature_code=feature_code,
        used=used,
        limit=limit,
        period=period,
        remaining=remaining,
        period_end=end,
        no_reset=cached.get("no_reset") is True,
        credit_cost=credit_cost,
        credits=pool,
    )


class PlanService:
    """Service for plan and usage operations.

    Plan management methods (assign_plan, change_plan, cancel_plan, resume_plan,
    extend_plan, update_plan_limits, reset_usage) are **privileged operations** that
    modify user subscriptions.

    **SECURITY: Authorization Responsibility**

    This library does NOT enforce authorization by default. The calling application
    MUST verify that the caller is authorized before invoking plan management methods:

    - **Webhook handlers**: Verify webhook signatures (e.g., Stripe signature verification)
    - **Admin endpoints**: Verify the caller has admin role/permissions
    - **User endpoints**: Verify the target user_id matches the authenticated user

    You can optionally configure an ``authorization_callback`` to enforce authorization
    at the library level::

        async def check_authorization(
            operation: str,
            target_user_id: UUID,
            context: dict | None
        ) -> bool:
            # operation: "assign_plan", "cancel_plan", etc.
            # target_user_id: the user being modified
            # context: optional dict with caller info
            caller = context.get("caller_user_id") if context else None
            if caller == target_user_id:
                return True  # Users can modify their own plans
            if context.get("is_admin"):
                return True  # Admins can modify any plan
            if context.get("is_webhook"):
                return True  # Verified webhooks are authorized
            return False

        kit = IdentityPlanKit(
            config,
            authorization_callback=check_authorization
        )

    When a callback is configured, plan management methods will raise
    ``PlanAuthorizationError`` if the callback returns False.
    """

    def __init__(
        self,
        config: IdentityPlanKitConfig,
        session_factory: async_sessionmaker[AsyncSession],
        plan_cache_ttl_seconds: int | None = None,
        user_plan_cache_ttl_seconds: int | None = None,
        redis_url: str | None = None,
        require_redis: bool = False,
        state_store_manager: StateStoreManager | None = None,
        authorization_callback: AuthorizationCallback | None = None,
        plan_cache: PlanCache | None = None,
        user_plan_cache: UserPlanCache | None = None,
    ) -> None:
        self._config = config
        self._session_factory = session_factory
        # TTLs default to IdentityPlanKitConfig (layer-standards: never hardcode).
        # Explicit overrides remain available for tests that exercise the
        # caches directly.
        plan_ttl = (
            plan_cache_ttl_seconds
            if plan_cache_ttl_seconds is not None
            else config.plan_cache_ttl_seconds
        )
        user_plan_ttl = (
            user_plan_cache_ttl_seconds
            if user_plan_cache_ttl_seconds is not None
            else config.plan_cache_ttl_seconds
        )
        # Caches may be injected (the kit constructs them eagerly and exposes
        # them via `kit.plan_cache` / `kit.user_plan_cache` for admin
        # invalidation wiring); otherwise build them from config.
        # Construction does no I/O — connect() does.
        self._plan_cache = plan_cache or PlanCache(
            ttl_seconds=plan_ttl,
            redis_url=redis_url,
            require_redis=require_redis,
        )
        self._user_plan_cache = user_plan_cache or UserPlanCache(
            ttl_seconds=user_plan_ttl,
            redis_url=redis_url,
            require_redis=require_redis,
        )
        # Features are static reference data read on every gated request. An
        # in-process TTL cache avoids a DB round-trip per request without the
        # Redis/stampede machinery the mutable plan/user-plan caches need.
        self._features_cache_ttl = plan_ttl
        self._features_cache: list[Feature] | None = None
        self._features_cached_at = 0.0
        self._state_store_manager = state_store_manager
        self._authorization_callback = authorization_callback
        if self._authorization_callback is None:
            # Loud, one-time startup warning. The default no-op authz check is
            # documented as the caller's responsibility, but integrators that
            # forget to gate routes that take a `user_id` parameter create
            # IDOR. Surface the risk so it shows up in production logs.
            logger.warning(
                "plan_service_no_authorization_callback",
                operations=(
                    "assign_plan, change_plan, cancel_plan, resume_plan, extend_plan, "
                    "update_plan_limits, reset_usage"
                ),
                message=(
                    "PlanService has no authorization_callback configured. "
                    "Privileged operations will NOT check authorization — "
                    "the caller is fully responsible for verifying that the "
                    "actor may modify the target user's plan."
                ),
            )
        # Cache stampede protection: per-key locks for plan lookups (LRU bounded)
        self._fetch_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        self._fetch_locks_lock = asyncio.Lock()
        # Cache stampede protection: per-key locks for user plan lookups (LRU bounded)
        self._user_plan_fetch_locks: OrderedDict[UUID, asyncio.Lock] = OrderedDict()
        self._user_plan_fetch_locks_lock = asyncio.Lock()

    async def startup(self) -> None:
        """
        Start the plan service.

        Connects to Redis if configured for distributed caching.
        Call this during application startup.
        """
        await self._plan_cache.connect()
        await self._user_plan_cache.connect()
        logger.info("plan_service_started")

    async def shutdown(self) -> None:
        """
        Shutdown the plan service.

        Disconnects from Redis if configured.
        Call this during application shutdown.
        """
        await self._plan_cache.disconnect()
        await self._user_plan_cache.disconnect()
        logger.info("plan_service_stopped")

    def _create_uow(
        self,
        session: AsyncSession | None = None,
        auto_commit: bool = True,
    ) -> PlansUnitOfWork:
        """
        Create a new Unit of Work instance.

        Args:
            session: Optional external session for transaction participation.
            auto_commit: Pass False for read-only blocks so the transaction
                is rolled back instead of committed (layer-standards.md).
                Has no effect when an external session is supplied.
        """
        return PlansUnitOfWork(self._session_factory, session=session, auto_commit=auto_commit)

    async def _check_authorization(
        self,
        operation: str,
        target_user_id: UUID,
        context: dict[str, Any] | None = None,
    ) -> None:
        """
        Check if the operation is authorized.

        Args:
            operation: Name of the operation (e.g., "assign_plan")
            target_user_id: User ID being modified
            context: Optional context dict with caller info

        Raises:
            PlanAuthorizationError: If authorization callback returns False
        """
        if self._authorization_callback is None:
            # No callback configured - authorization is caller's responsibility
            return

        is_authorized = await self._authorization_callback(operation, target_user_id, context)

        if not is_authorized:
            caller_id = context.get("caller_user_id") if context else None
            caller_id_str = str(caller_id) if caller_id else None
            logger.warning(
                "plan_operation_unauthorized",
                operation=operation,
                target_user_id=str(target_user_id),
                caller_user_id=caller_id_str,
            )
            raise PlanAuthorizationError(
                message=f"Not authorized to perform '{operation}'",
                operation=operation,
                target_user_id=str(target_user_id),
                caller_user_id=caller_id_str,
            )

    async def get_user_plan(
        self,
        user_id: UUID,
        session: AsyncSession | None = None,
    ) -> UserPlan:
        """
        Get user's active plan.

        A plan with a scheduled cancellation (cancelled but ``ends_at`` still
        in the future) is ACTIVE until ``ends_at`` — see
        :meth:`cancel_plan` for the cancellation contract.

        Args:
            user_id: User UUID
            session: Optional external session for transaction participation

        Returns:
            UserPlan entity

        Raises:
            UserPlanNotFoundError: If user has no active plan
        """
        async with self._create_uow(session=session, auto_commit=False) as uow:
            user_plan = await uow.plans.get_user_active_plan(user_id)

            if user_plan is None:
                raise UserPlanNotFoundError()

            return user_plan

    async def get_plan(self, plan_code: str) -> Plan:
        """
        Get plan by code.

        Results are cached to reduce database queries.

        Args:
            plan_code: Plan code

        Returns:
            Plan entity
        """
        # Check cache first
        cached = await self._plan_cache.get(plan_code)
        if cached is not None:
            return cached

        # Cache stampede protection: per-key locking with double-check.
        # OrderedDict + LRU eviction prevents unbounded growth under
        # high-cardinality plan_code traffic.
        async with self._fetch_locks_lock:
            if plan_code in self._fetch_locks:
                self._fetch_locks.move_to_end(plan_code)
            else:
                if len(self._fetch_locks) >= MAX_FETCH_LOCKS:
                    _evict_unlocked_lock(self._fetch_locks)
                self._fetch_locks[plan_code] = asyncio.Lock()
            lock = self._fetch_locks[plan_code]

        async with lock:
            # Double-check cache (another request might have populated it)
            cached = await self._plan_cache.get(plan_code)
            if cached is not None:
                return cached

            # Get fetch timestamp BEFORE DB query for stale write prevention
            fetch_ts = self._plan_cache.get_fetch_timestamp()

            async with self._create_uow(auto_commit=False) as uow:
                plan = await uow.plans.get_plan_by_code(plan_code)

                if plan is None:
                    raise PlanNotFoundError(plan_code)

            # Cache after the UoW, with the fetch timestamp to prevent stale
            # writes. Best-effort: a cache failure must not turn a successful
            # DB read into an error (cache-standards.md).
            try:
                await self._plan_cache.set(plan_code, plan, fetched_at=fetch_ts)
            except Exception:
                logger.warning(
                    "plan_cache_set_failed",
                    plan_code=plan_code,
                    exc_info=True,
                )

            logger.debug(
                "plan_loaded",
                plan_code=plan_code,
            )

            return plan

    async def _cache_user_plan(
        self, user_id: UUID, user_plan: UserPlan, plan: Plan, fetched_at: float
    ) -> None:
        """Best-effort: a cache failure must not fail a request the database served.

        Call it after the UoW, so a slow cache doesn't hold a database connection.
        """
        try:
            await self._user_plan_cache.set(user_id, user_plan, plan, fetched_at=fetched_at)
        except Exception:
            logger.warning("user_plan_cache_set_failed", user_id=str(user_id), exc_info=True)

    async def check_feature_access(
        self,
        user_id: UUID,
        feature_code: str,
        session: AsyncSession | None = None,
    ) -> bool:
        """
        Check if user has access to a feature.

        Args:
            user_id: User UUID
            feature_code: Feature code to check
            session: Optional external session for transaction participation

        Returns:
            True if user has access, False otherwise

        Note:
            This method does NOT swallow unexpected exceptions.
            Database errors and other infrastructure failures will propagate.
        """
        try:
            # Check user plan cache first
            cached_user_plan = await self._user_plan_cache.get(user_id)
            if cached_user_plan is not None:
                user_plan, plan = cached_user_plan
                # A plan can expire while cached (TTL not yet elapsed) — it
                # must not grant access. Mirrors get_user_plan_with_details.
                if user_plan.is_expired:
                    await self._user_plan_cache.invalidate(user_id)
                    return False
                return self._grants(user_plan, plan, feature_code)

            async with self._create_uow(session=session, auto_commit=False) as uow:
                # Fetch from database and cache
                fetch_ts = self._user_plan_cache.get_fetch_timestamp()
                result = await uow.plans.get_user_active_plan_with_details(user_id)
                if result is None:
                    return False

            user_plan, plan = result

            # After the UoW. Skip with an external session: the caller owns the
            # transaction, so we could be caching data that is never committed.
            if session is None:
                await self._cache_user_plan(user_id, user_plan, plan, fetch_ts)

            return self._grants(user_plan, plan, feature_code)

        except (UserPlanNotFoundError, FeatureNotAvailableError):
            # Expected business exceptions - user doesn't have access
            return False
        # Other exceptions (DB errors, etc.) propagate to caller

    def _grants(self, user_plan: UserPlan, plan: Plan, feature_code: str) -> bool:
        """Whether the plan grants the feature, from already-loaded data.

        Raises:
            FeatureNotAvailableError: The feature costs credits and the plan has none
        """
        limit = plan.get_feature_limit(feature_code)
        if limit is None:
            return False
        _credit_pool(user_plan, plan, limit)
        return True

    async def check_and_consume_quota(
        self,
        user_id: UUID,
        feature_code: str,
        amount: int = 1,
        session: AsyncSession | None = None,
        idempotency_key: str | None = None,
    ) -> UsageInfo:
        """
        Check if user has quota and consume it atomically.

        Same as :meth:`charge_quota`, without saying whether this call charged.
        """
        usage_info, _charged = await self.charge_quota(
            user_id,
            feature_code,
            amount=amount,
            session=session,
            idempotency_key=idempotency_key,
        )
        return usage_info

    async def charge_quota(  # noqa: PLR0912
        self,
        user_id: UUID,
        feature_code: str,
        amount: int = 1,
        session: AsyncSession | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[UsageInfo, bool]:
        """
        Check if user has quota and consume it atomically.

        Returns ``(usage_info, charged)``. ``charged`` is False when an
        ``idempotency_key`` replayed an earlier request's result, so this call
        took nothing. Refund with :meth:`release_quota` only when it is True:
        refunding a replay would give back a charge the earlier request owns.

        P0 FIX: Uses atomic check-and-consume to prevent TOCTOU race conditions.
        Two concurrent requests cannot both pass the quota check anymore.

        **Credits:**

        A feature with a ``credit_cost`` charges two counters, both or neither:
        its own by ``amount``, and the plan's ``credits`` limit by
        ``amount * credit_cost``. ``usage_info.credits`` is the pool afterwards.
        When the pool runs out, ``QuotaExceededError`` names the feature
        ``"credits"``. For a variable cost, charge ``"credits"`` itself.

        Several charges in one transaction of your own (``session``): charge a
        feature with a cost, or ``"credits"``, first. After a charge without a
        cost, any further one (the same feature too) can deadlock with a
        concurrent ``reset_usage`` of the same user. Without a costed one, charge
        each feature once with its total ``amount``, one feature per transaction.

        **Idempotency Support:**

        When ``idempotency_key`` is provided and a state store is configured,
        this method caches successful results for the configured TTL
        (``quota_idempotency_ttl_seconds``). Duplicate requests with the same
        key within the TTL window return the cached result without consuming
        additional quota.

        This prevents double-deduction when:

        - Network timeouts cause client retries
        - Load balancers retry failed requests
        - Users accidentally double-click submit buttons

        Example::

            # Generate a unique key per logical operation
            idempotency_key = f"{user_id}:{request_id}:generate_image"

            result = await kit.plan_service.check_and_consume_quota(
                user_id=user_id,
                feature_code="ai_generation",
                amount=1,
                idempotency_key=idempotency_key,
            )

        .. note::

            The idempotency key should be unique per logical operation but
            consistent across retries. Common patterns:

            - ``{user_id}:{request_id}:{operation}`` - ties to HTTP request
            - ``{user_id}:{transaction_id}`` - ties to business transaction
            - ``{user_id}:{resource_id}:{action}`` - ties to specific action

        Args:
            user_id: User UUID
            feature_code: Feature code
            amount: Amount to consume
            session: Optional external session for transaction participation
            idempotency_key: Optional key for idempotent consumption. If provided
                and state store is configured, duplicate requests return cached
                result instead of consuming quota again.

        Returns:
            ``(usage_info, charged)``: the updated usage, and whether this call
            consumed quota

        Raises:
            UserPlanNotFoundError: If user has no active plan
            PlanExpiredError: If plan has expired
            FeatureNotAvailableError: If feature not in plan, or it costs credits
                and the plan has no ``credits`` limit
            QuotaExceededError: If quota or credits would be exceeded
            ValidationError: If amount is not a positive integer, or if
                idempotency_key is combined with an external session
        """
        # Reject non-positive amounts at the boundary so callers cannot
        # decrement the counter (which would bypass the quota).
        if amount <= 0:
            raise ValidationError(message=f"amount must be a positive integer, got {amount}")

        # Idempotency requires a kit-managed transaction: with an external
        # session the kit never commits, so the idempotency record would be
        # written for a consumption the caller may still roll back.
        if idempotency_key and session is not None:
            raise ValidationError(
                message=(
                    "idempotency_key requires a kit-managed transaction; "
                    "it cannot be combined with an external session"
                )
            )

        # Check idempotency cache if key provided and state store available
        cache_key: str | None = None
        idem_store = self._idempotency_store() if idempotency_key else None
        if idempotency_key and idem_store is not None:
            cache_key = _quota_idempotency_cache_key(user_id, feature_code, amount, idempotency_key)
            try:
                cached = await idem_store.get(cache_key)
                usage_from_cache = (
                    _usage_info_from_cached(cached, feature_code)
                    if (
                        isinstance(cached, dict)
                        # Belt and braces: never serve a cached payload for a
                        # different feature than the one being requested.
                        and cached.get("feature_code") == feature_code
                    )
                    else None
                )
                if usage_from_cache is not None:
                    logger.debug(
                        "quota_idempotency_cache_hit",
                        idempotency_key=idempotency_key,
                        user_id=str(user_id),
                        feature=feature_code,
                    )
                    return usage_from_cache, False
            except Exception:
                # State store errors should not block quota consumption
                logger.warning(
                    "quota_idempotency_cache_read_error",
                    idempotency_key=idempotency_key,
                    exc_info=True,
                )

        # Exactly one in-flight request charges for a key. Duplicates that arrive
        # while it runs (double-click, proxy retry) wait for its result instead of
        # all missing the cache above and charging again.
        in_flight_key: str | None = None
        if cache_key and idem_store is not None:
            usage_from_owner, in_flight_key = await self._claim_idempotency_key(
                idem_store, cache_key, feature_code
            )
            if usage_from_owner is not None:
                return usage_from_owner, False

        try:
            # Check user plan cache first
            cached_user_plan = await self._user_plan_cache.get(user_id)
            user_plan: UserPlan | None = None
            plan: Plan | None = None

            if cached_user_plan is not None:
                user_plan, plan = cached_user_plan
                logger.debug(
                    "user_plan_cache_hit",
                    user_id=str(user_id),
                    plan_code=user_plan.plan_code,
                )

            # Captured on cache-miss path so we can populate the cache after the UoW
            # commits (cache-standards.md: writes happen outside the transaction).
            plan_to_cache: tuple[UserPlan, Plan, float] | None = None

            try:
                async with self._create_uow(session=session) as uow:
                    # If not in cache, fetch from database
                    if user_plan is None or plan is None:
                        fetch_ts = self._user_plan_cache.get_fetch_timestamp()
                        plan_result = await uow.plans.get_user_active_plan_with_details(user_id)
                        if plan_result is None:
                            raise UserPlanNotFoundError()

                        user_plan, plan = plan_result
                        plan_to_cache = (user_plan, plan, fetch_ts)

                    if user_plan.is_expired:
                        # Cache invalidation is deferred to the except branch
                        # below so it happens after the UoW exits — writes
                        # (including invalidations) must happen outside the
                        # transaction per cache-standards.md.
                        raise PlanExpiredError()  # noqa: TRY301

                    # Extract limit from already-loaded plan (no extra query needed)
                    limit = plan.get_feature_limit(feature_code)
                    if limit is None:
                        raise FeatureNotAvailableError(feature_code, user_plan.plan_code)

                    pool = _credit_pool(user_plan, plan, limit)
                    cost = limit.credit_cost
                    # One day for both counters and the result.
                    today = utc_today()
                    if pool is None or cost is None:
                        if feature_code == CREDITS_FEATURE_CODE:
                            await uow.usage.lock_counters(user_plan.id)
                        usage_info = await self._consume(
                            uow, user_id, user_plan, limit, amount, today
                        )
                    else:
                        # All or nothing, also when an external session's owner
                        # catches the error and commits.
                        async with uow.session.begin_nested():
                            await uow.usage.lock_counters(user_plan.id)
                            feature_charge = await self._consume(
                                uow, user_id, user_plan, limit, amount, today
                            )
                            credits_charge = await self._consume(
                                uow, user_id, user_plan, pool, amount * cost, today
                            )
                        usage_info = replace(
                            feature_charge,
                            credit_cost=cost,
                            credits=credits_charge,
                        )
                    # UoW commits automatically
            except PlanExpiredError:
                # Cache invalidation happens AFTER the UoW exits and rolls back.
                # The cache layer rejects stale writes via fetch-timestamp guards,
                # so this can't be observed by other coroutines mid-rollback.
                await self._user_plan_cache.invalidate(user_id)
                raise

            # Populate the user-plan cache after UoW commit. Writing inside the
            # UoW would expose pre-commit data to other readers if the commit
            # later rolled back. Skip with an external session: the caller owns
            # the transaction, so nothing has committed yet and we could be
            # caching data the caller still rolls back.
            if plan_to_cache is not None and session is None:
                cached_user_plan, cached_plan, cached_fetch_ts = plan_to_cache
                await self._cache_user_plan(user_id, cached_user_plan, cached_plan, cached_fetch_ts)

            # Cache idempotency result AFTER UoW commit. If we wrote inside the
            # UoW and the commit later failed, retries would return a phantom
            # successful UsageInfo without the quota having actually been
            # consumed.
            if cache_key and idem_store is not None:
                try:
                    await idem_store.set(
                        cache_key,
                        _usage_info_to_cached(usage_info),
                        ttl_seconds=self._config.quota_idempotency_ttl_seconds,
                    )
                    logger.debug(
                        "quota_idempotency_cached",
                        idempotency_key=idempotency_key,
                        user_id=str(user_id),
                        feature=feature_code,
                        ttl=self._config.quota_idempotency_ttl_seconds,
                    )
                except Exception:
                    # State store errors should not fail the operation
                    logger.warning(
                        "quota_idempotency_cache_write_error",
                        idempotency_key=idempotency_key,
                        exc_info=True,
                    )
        finally:
            if in_flight_key and idem_store is not None:
                try:
                    await idem_store.delete(in_flight_key)
                except Exception:
                    # The claim expires on its own TTL.
                    logger.warning("quota_idempotency_release_error", exc_info=True)

        return usage_info, True

    async def _consume(
        self,
        uow: PlansUnitOfWork,
        user_id: UUID,
        user_plan: UserPlan,
        limit: PlanLimit,
        amount: int,
        today: date,
    ) -> UsageInfo:
        """Charge one counter. The result names the charged row, for refunds."""
        info = _usage_info(user_plan, limit, used=0, today=today)
        try:
            new_usage = await uow.usage.atomic_check_and_consume(
                user_plan_id=user_plan.id,
                feature_id=limit.feature_id,
                amount=amount,
                limit=info.limit,
                period=limit.period,
                anchor=user_plan.started_at,
                paid_through=user_plan.paid_through,
                on=today,
            )
        except QuotaExceededInRepoError as e:
            logger.warning(
                "quota_exceeded",
                user_id=str(user_id),
                feature=limit.feature_code,
                used=e.current_usage,
                limit=e.limit,
                requested=e.requested,
            )
            raise QuotaExceededError(
                feature_code=limit.feature_code,
                limit=e.limit,
                used=e.current_usage,
                period=info.period,
            ) from e

        if info.limit == -1:
            logger.debug(
                "quota_consumed_unlimited",
                user_id=str(user_id),
                feature=limit.feature_code,
                amount=amount,
            )
        else:
            logger.info(
                "quota_consumed",
                user_id=str(user_id),
                feature=limit.feature_code,
                amount=amount,
                used=new_usage,
                limit=info.limit,
            )

        return replace(
            info,
            used=new_usage,
            remaining=_remaining(info.limit, new_usage),
            user_plan_id=user_plan.id,
            feature_id=limit.feature_id,
        )

    async def release_quota(
        self,
        user_id: UUID,
        feature_code: str,
        amount: int = 1,
        idempotency_key: str | None = None,
        charge: UsageInfo | None = None,
    ) -> UsageInfo:
        """
        Give back quota taken by :meth:`charge_quota`, e.g. when the work it paid for failed.

        Release a charge once: releases are not deduplicated, so a second call
        gives the quota (and credits) back again.

        Usage never goes below zero. Pass the same ``idempotency_key`` and
        ``amount`` the charge used: its cached result is dropped, so a retry
        with that key is charged again instead of replaying a success.

        Pass the charge's own result as ``charge``. Without it the quota goes to
        the user's current plan and period, which is the wrong counter when the
        plan changed or a new day or month began while the work ran.

        Credits come back with it: with ``charge``, what that charge took
        (``amount * charge.credit_cost``); without, ``amount`` times the
        feature's current cost.

        Example::

            usage, charged = await kit.plan_service.charge_quota(user_id, "ai_generation")
            try:
                result = await call_llm(prompt)
            except Exception:
                if charged:
                    await kit.plan_service.release_quota(
                        user_id, "ai_generation", charge=usage
                    )
                raise

        Args:
            user_id: User UUID
            feature_code: Feature code
            amount: Amount to give back
            idempotency_key: Key the charge was made with, if any
            charge: ``UsageInfo`` returned by :meth:`charge_quota`

        Returns:
            UsageInfo after the release

        Raises:
            UserPlanNotFoundError: If user has no active plan (without ``charge``)
            FeatureNotAvailableError: If feature not in plan, or it costs credits
                and the plan has no ``credits`` limit (without ``charge``)
            ValidationError: If amount is not a positive integer, or ``charge``
                is for another feature
        """
        if amount <= 0:
            raise ValidationError(message=f"amount must be a positive integer, got {amount}")

        if charge is not None and charge.feature_code != feature_code:
            raise ValidationError(
                message=f"charge is for feature '{charge.feature_code}', not '{feature_code}'"
            )

        async with self._create_uow() as uow:
            if (
                charge is not None
                and charge.user_plan_id is not None
                and charge.feature_id is not None
                and charge.period_start is not None
                and charge.period_end is not None
            ):
                target = charge
            else:
                plan_result = await uow.plans.get_user_active_plan_with_details(user_id)
                if plan_result is None:
                    raise UserPlanNotFoundError()
                user_plan, plan = plan_result

                limit = plan.get_feature_limit(feature_code)
                if limit is None:
                    raise FeatureNotAvailableError(feature_code, user_plan.plan_code)
                pool = _credit_pool(user_plan, plan, limit)
                today = utc_today()
                target = replace(
                    _usage_info(user_plan, limit, used=0, today=today),
                    user_plan_id=user_plan.id,
                    feature_id=limit.feature_id,
                )
                if pool is not None:
                    target = replace(
                        target,
                        credit_cost=limit.credit_cost,
                        credits=replace(
                            _usage_info(user_plan, pool, used=0, today=today),
                            user_plan_id=user_plan.id,
                            feature_id=pool.feature_id,
                        ),
                    )

            # Same lock as charging, before any counter.
            if target.user_plan_id is not None and (
                target.credits is not None or feature_code == CREDITS_FEATURE_CODE
            ):
                await uow.usage.lock_counters(target.user_plan_id)
            released = await self._release(uow, target, amount)
            if target.credits is not None and target.credit_cost is not None:
                released = replace(
                    released,
                    credit_cost=target.credit_cost,
                    credits=await self._release(uow, target.credits, amount * target.credit_cost),
                )

        # After commit, like the charge path writes it.
        idem_store = self._idempotency_store() if idempotency_key else None
        if idempotency_key and idem_store is not None:
            try:
                await idem_store.delete(
                    _quota_idempotency_cache_key(user_id, feature_code, amount, idempotency_key)
                )
            except Exception:
                logger.warning(
                    "quota_idempotency_release_cache_error",
                    idempotency_key=idempotency_key,
                    exc_info=True,
                )

        logger.info(
            "quota_released",
            user_id=str(user_id),
            feature=feature_code,
            amount=amount,
            used=released.used,
            credits_used=released.credits.used if released.credits else None,
        )
        return released

    async def _release(self, uow: PlansUnitOfWork, row: UsageInfo, amount: int) -> UsageInfo:
        """Give ``amount`` back to the counter that ``row`` names."""
        if (
            row.user_plan_id is None
            or row.feature_id is None
            or row.period_start is None
            or row.period_end is None
        ):
            raise ValidationError(message="charge does not name the counter it was taken from")
        new_usage = await uow.usage.release_usage(
            user_plan_id=row.user_plan_id,
            feature_id=row.feature_id,
            amount=amount,
            period_start=row.period_start,
            period_end=row.period_end,
        )
        return UsageInfo(
            feature_code=row.feature_code,
            used=new_usage,
            limit=row.limit,
            period=row.period,
            remaining=_remaining(row.limit, new_usage),
            period_start=row.period_start,
            period_end=row.period_end,
            no_reset=row.no_reset,
        )

    def _idempotency_store(self) -> StateStore | None:
        """The store for quota idempotency records, or None when idempotency is off."""
        if (
            self._state_store_manager
            and self._state_store_manager.is_initialized
            and self._config.quota_idempotency_ttl_seconds > 0
        ):
            return self._state_store_manager.store
        return None

    async def _claim_idempotency_key(
        self, store: StateStore, cache_key: str, feature_code: str
    ) -> tuple[UsageInfo | None, str | None]:
        """Become the one request that charges for ``cache_key``, or wait for its result.

        Returns ``(result, None)`` when another request already charged, or
        ``(None, in_flight_key)`` when this request must charge and then release
        the claim. Raises ``IdempotencyKeyInProgressError`` when the owner neither
        finishes nor fails within ``QUOTA_IDEMPOTENCY_WAIT_SECONDS``.
        """

        async def owner_result() -> UsageInfo | None:
            cached = await store.get(cache_key)
            if isinstance(cached, dict) and cached.get("feature_code") == feature_code:
                return _usage_info_from_cached(cached, feature_code)
            return None

        in_flight_key = f"{cache_key}{QUOTA_IDEMPOTENCY_IN_FLIGHT_SUFFIX}"
        deadline = time.monotonic() + QUOTA_IDEMPOTENCY_WAIT_SECONDS
        while True:
            try:
                claimed = (
                    await store.increment(
                        in_flight_key, ttl_seconds=QUOTA_IDEMPOTENCY_IN_FLIGHT_TTL_SECONDS
                    )
                    == 1
                )
                # Re-read after claiming too: the owner may have finished and
                # released between this request's first cache read and its claim.
                result = await owner_result()
                if claimed and result is not None:
                    await store.delete(in_flight_key)
            except Exception:
                # Same policy as a failed cache read: never block the charge on
                # a state-store outage.
                logger.warning("quota_idempotency_claim_error", exc_info=True)
                return None, None
            if result is not None:
                return result, None
            if claimed:
                return None, in_flight_key
            if time.monotonic() >= deadline:
                raise IdempotencyKeyInProgressError()
            await asyncio.sleep(QUOTA_IDEMPOTENCY_POLL_SECONDS)

    async def get_usage_info(
        self,
        user_id: UUID,
        feature_code: str,
    ) -> UsageInfo:
        """
        Get current usage info for a feature.

        Args:
            user_id: User UUID
            feature_code: Feature code

        Returns:
            UsageInfo with current usage, and the credit pool's in ``credits``
            for a feature with a ``credit_cost``

        Raises:
            UserPlanNotFoundError: If user has no active plan
            PlanExpiredError: If plan has expired
            FeatureNotAvailableError: If feature not in plan, or it costs credits
                and the plan has no ``credits`` limit
        """
        # Check user plan cache first
        cached_user_plan = await self._user_plan_cache.get(user_id)
        user_plan: UserPlan | None = None
        plan: Plan | None = None

        if cached_user_plan is not None:
            user_plan, plan = cached_user_plan

        plan_to_cache: tuple[UserPlan, Plan, float] | None = None

        try:
            async with self._create_uow(auto_commit=False) as uow:
                # If not in cache, fetch from database
                if user_plan is None or plan is None:
                    fetch_ts = self._user_plan_cache.get_fetch_timestamp()
                    plan_result = await uow.plans.get_user_active_plan_with_details(user_id)
                    if plan_result is None:
                        raise UserPlanNotFoundError()

                    user_plan, plan = plan_result
                    plan_to_cache = (user_plan, plan, fetch_ts)

                # A cached UserPlan whose ends_at has passed is still served from
                # cache until the TTL elapses. Surface PlanExpiredError just like
                # check_and_consume_quota does, instead of returning usage data
                # for a dead plan. Cache invalidation is deferred to the except
                # branch so it happens after the UoW exits.
                if user_plan.is_expired:
                    raise PlanExpiredError()  # noqa: TRY301

                # Extract limit from already-loaded plan (no extra query needed)
                limit = plan.get_feature_limit(feature_code)
                if limit is None:
                    raise FeatureNotAvailableError(feature_code, user_plan.plan_code)

                pool = _credit_pool(user_plan, plan, limit)
                today = utc_today()
                usage_info = await self._current_usage(uow, user_plan, limit, today)
                if pool is not None:
                    usage_info = replace(
                        usage_info,
                        credit_cost=limit.credit_cost,
                        credits=await self._current_usage(uow, user_plan, pool, today),
                    )
        except PlanExpiredError:
            await self._user_plan_cache.invalidate(user_id)
            raise

        # Cache the user plan after UoW commit (cache-standards.md).
        if plan_to_cache is not None:
            cached_user_plan_e, cached_plan_e, cached_fetch_ts = plan_to_cache
            await self._cache_user_plan(user_id, cached_user_plan_e, cached_plan_e, cached_fetch_ts)

        return usage_info

    async def _current_usage(
        self, uow: PlansUnitOfWork, user_plan: UserPlan, limit: PlanLimit, today: date
    ) -> UsageInfo:
        """One counter as it stands now."""
        used = await uow.usage.get_current_usage(
            user_plan.id,
            limit.feature_id,
            limit.period,
            anchor=user_plan.started_at,
            paid_through=user_plan.paid_through,
            on=today,
        )
        return _usage_info(user_plan, limit, used, today)

    # =========================================================================
    # Plan Management Methods (for webhook/payment integration)
    # =========================================================================

    def _validate_plan_dates(
        self,
        started_at: date | None,
        ends_at: date | None,
        paid_until: date | None = None,
    ) -> None:
        """
        Validate plan date range.

        Args:
            started_at: Plan start date
            ends_at: Plan end date
            paid_until: End of the paid time

        Raises:
            InvalidPlanDatesError: If dates are invalid
        """
        if started_at is not None and ends_at is not None and ends_at < started_at:
            raise InvalidPlanDatesError(
                message=f"ends_at ({ends_at}) must be after started_at ({started_at})",
                started_at=started_at,
                ends_at=ends_at,
            )
        if paid_until is not None and ends_at is not None and paid_until > ends_at:
            raise InvalidPlanDatesError(
                message=f"paid_until ({paid_until}) can't be after ends_at ({ends_at})",
                started_at=started_at,
                ends_at=ends_at,
            )

    def _validate_custom_limits(
        self,
        custom_limits: dict[str, Any] | None,
    ) -> None:
        """
        Validate custom limits values.

        Args:
            custom_limits: Custom limits to validate

        Raises:
            InvalidCustomLimitsError: If any limit value is invalid
        """
        if custom_limits is None:
            return

        invalid_keys = find_invalid_custom_limits(custom_limits)
        if invalid_keys:
            raise InvalidCustomLimitsError(
                message=f"Custom limits must be integers >= -1. Invalid keys: {invalid_keys}",
                invalid_keys=invalid_keys,
            )

    async def assign_plan(
        self,
        user_id: UUID,
        plan_code: str,
        started_at: date | None = None,
        ends_at: date | None = None,
        custom_limits: dict[str, Any] | None = None,
        expire_current: bool = True,
        session: AsyncSession | None = None,
        auth_context: dict[str, Any] | None = None,
        *,
        paid_until: date | None = None,
    ) -> UserPlan:
        """
        Assign a user to a plan.

        Use this for a first purchase or a repurchase: it creates a new assignment,
        so usage starts from zero and the reset day is ``started_at``. To switch
        between paid plans, use :meth:`change_plan`, which keeps both.
        Optionally expires the current plan to prevent overlap.

        .. warning:: **SECURITY: Privileged Operation**

            This method modifies a user's subscription. **You MUST verify authorization**
            before calling:

            - **Webhooks**: Verify webhook signature (e.g., ``stripe.Webhook.construct_event()``)
            - **Admin API**: Verify caller has admin role
            - **User API**: Verify ``user_id`` matches the authenticated user

            If you configured an ``authorization_callback``, pass caller info via
            ``auth_context`` to enable automatic authorization checks::

                await kit.plan_service.assign_plan(
                    user_id=user.id,
                    plan_code="pro",
                    auth_context={
                        "caller_user_id": current_user.id,
                        "is_admin": current_user.is_admin,
                        "is_webhook": True,  # for webhook handlers
                    }
                )

        .. warning:: **Idempotency Not Handled**

            This method does NOT handle idempotency internally. If your webhook
            provider retries requests (e.g., Stripe retries on timeout), duplicate
            calls will create duplicate plan assignments.

            **You must implement idempotency yourself** by:

            1. Storing processed webhook event IDs in your database
            2. Checking if an event was already processed before calling this method

            Example::

                # In your webhook handler:
                if await is_event_processed(event.id):
                    return  # Already processed, skip

                await kit.plan_service.assign_plan(...)
                await mark_event_processed(event.id)

        Args:
            user_id: User UUID
            plan_code: Plan code to assign (e.g., "pro", "enterprise")
            started_at: Plan start date (defaults to today)
            ends_at: Plan end date (defaults to 100 years for "lifetime")
            custom_limits: Optional custom limits override (e.g., {"api_calls": 5000})
            expire_current: If True, expires any current plan before assigning new one.
                With a future ``started_at`` it stays active until the day before
            session: Optional external session for transaction participation
            auth_context: Optional dict with caller info for authorization callback.
                Common keys: ``caller_user_id``, ``is_admin``, ``is_webhook``
            paid_until: End of the paid time, when ``ends_at`` includes a grace
                period (None: same as ``ends_at``). Monthly limits don't start
                over on or after it. On or before ``started_at`` with a later
                ``ends_at``, nothing is paid: the plan gives access, and its
                finite monthly limits are 0 until a later ``paid_until`` is set.

        Returns:
            Created UserPlan entity

        Raises:
            PlanNotFoundError: If plan_code doesn't exist
            InvalidPlanDatesError: If date range is invalid
            InvalidCustomLimitsError: If custom_limits values are invalid
            PlanAuthorizationError: If authorization callback returns False

        Example:
            # Stripe webhook: subscription created
            user_plan = await kit.plan_service.assign_plan(
                user_id=user.id,
                plan_code="pro",
                ends_at=datetime.fromisoformat(event.current_period_end).date(),
            )
        """
        # Check authorization if callback is configured
        await self._check_authorization("assign_plan", user_id, auth_context)
        # Validate inputs before hitting database
        self._validate_plan_dates(started_at, ends_at, paid_until)
        self._validate_custom_limits(custom_limits)

        async with self._create_uow(session=session) as uow:
            # Serialise concurrent assign_plan for the same user via a
            # transaction-level advisory lock. Required because the
            # FOR UPDATE + LIMIT pattern below does not block when no active
            # plan exists yet (each concurrent txn sees no row to lock).
            # Without this lock, simultaneous assigns produce duplicate
            # active rows (regression test
            # ``test_concurrent_assign_plan_serialized_by_for_update``).
            await uow.plans.acquire_user_plan_assignment_lock(user_id)

            # Verify plan exists
            plan = await uow.plans.get_plan_by_code(plan_code)
            if plan is None:
                raise PlanNotFoundError(plan_code)

            # End every plan that is active now, including ones already scheduled
            # to cancel: any left over could win over the new plan. With a future
            # start they run until the day before.
            if expire_current:
                await uow.plans.end_active_plans(user_id, before=started_at)

            # Create new plan assignment
            # Repository raises ForeignKeyViolationError for FK violations
            # Service layer translates to appropriate business exceptions
            try:
                user_plan = await uow.plans.create_user_plan(
                    user_id=user_id,
                    plan_id=plan.id,
                    started_at=started_at,
                    ends_at=ends_at,
                    custom_limits=custom_limits,
                    plan_code=plan.code,
                    paid_until=paid_until,
                )
            except ForeignKeyViolationError as e:
                # Translate technical exception to business exception
                if e.constraint_name == "user_id":
                    raise UserNotFoundError(details={"user_id": str(user_id)}) from e
                if e.constraint_name == "plan_id":
                    raise PlanNotFoundError(plan_code=plan_code) from e
                # Unexpected FK constraint - re-raise as-is
                raise

        # Invalidate user plan cache AFTER transaction commit
        # to prevent concurrent requests from re-caching pre-commit data.
        # Skip with an external session: the kit does not commit there — the
        # caller owns the transaction and must invalidate after committing.
        if session is None:
            await self._user_plan_cache.invalidate(user_id)

        logger.info(
            "plan_assigned",
            user_id=str(user_id),
            plan_code=plan_code,
            ends_at=str(ends_at) if ends_at else "lifetime",
        )

        return user_plan

    async def change_plan(
        self,
        user_id: UUID,
        plan_code: str,
        ends_at: date | None = None,
        custom_limits: dict[str, Any] | None = None,
        session: AsyncSession | None = None,
        auth_context: dict[str, Any] | None = None,
        *,
        paid_until: date | None = None,
    ) -> UserPlan:
        """
        Switch the user's active plan to another one, in place.

        Use this for an upgrade or downgrade between paid plans. The assignment
        keeps its id and ``started_at``, so usage counters and the reset day
        carry over: 80 of 100 used becomes 80 of 500. After a downgrade below
        what is already used, nothing remains until the next reset. A scheduled
        cancellation is cleared. For a first purchase or a repurchase, use
        :meth:`assign_plan`.

        .. warning:: **SECURITY: Privileged Operation**

            This method modifies a user's subscription. See :meth:`assign_plan`
            for authorization requirements and ``auth_context`` usage.

        Args:
            user_id: User UUID
            plan_code: Plan code to switch to
            ends_at: New end date (None keeps the current one)
            custom_limits: Custom limits for the new plan (None clears them)
            session: Optional external session for transaction participation
            auth_context: Optional dict with caller info for authorization callback
            paid_until: New end of the paid time (None keeps it; required with a
                new ``ends_at`` once the plan has one)

        Returns:
            Updated UserPlan entity

        Raises:
            UserPlanNotFoundError: If user has no active plan
            PlanNotFoundError: If plan_code doesn't exist
            InvalidPlanDatesError: If ends_at is before the plan's started_at, or
                paid_until is missing or outside the plan's dates
            InvalidCustomLimitsError: If custom_limits values are invalid
            PlanAuthorizationError: If authorization callback returns False
        """
        await self._check_authorization("change_plan", user_id, auth_context)
        self._validate_custom_limits(custom_limits)

        async with self._create_uow(session=session) as uow:
            # Same lock as assign_plan: a concurrent assignment must not replace
            # the row being changed.
            await uow.plans.acquire_user_plan_assignment_lock(user_id)

            plan = await uow.plans.get_plan_by_code(plan_code)
            if plan is None:
                raise PlanNotFoundError(plan_code)

            user_plan = await uow.plans.get_user_active_plan(user_id, for_update=True)
            if user_plan is None:
                raise UserPlanNotFoundError()

            new_ends_at = ends_at if ends_at is not None else user_plan.ends_at
            self._validate_plan_dates(user_plan.started_at, new_ends_at)
            new_paid_until = _paid_until_for(user_plan, new_ends_at, paid_until)

            updated_plan = await uow.plans.change_user_plan(
                user_plan,
                plan_id=plan.id,
                plan_code=plan.code,
                ends_at=new_ends_at,
                custom_limits=custom_limits or {},
                paid_until=new_paid_until,
            )

        # After commit; with an external session the caller owns the
        # transaction and must invalidate after committing.
        if session is None:
            await self._user_plan_cache.invalidate(user_id)

        logger.info(
            "plan_changed",
            user_id=str(user_id),
            user_plan_id=str(updated_plan.id),
            from_plan_code=user_plan.plan_code,
            plan_code=plan_code,
            ends_at=str(updated_plan.ends_at),
        )

        return updated_plan

    async def cancel_plan(
        self,
        user_id: UUID,
        immediate: bool = False,
        session: AsyncSession | None = None,
        auth_context: dict[str, Any] | None = None,
    ) -> bool:
        """
        Cancel user's current plan.

        Use this when a payment webhook indicates a subscription cancellation.

        .. warning:: **SECURITY: Privileged Operation**

            This method modifies a user's subscription. See :meth:`assign_plan`
            for authorization requirements and ``auth_context`` usage.

        .. warning:: **Idempotency Not Handled**

            This method does NOT handle idempotency internally. Duplicate webhook
            calls are safe (cancelling an already-cancelled plan returns False),
            but you should still deduplicate webhook events for consistency.

            See :meth:`assign_plan` for idempotency implementation guidance.

        Contract:

        - ``immediate=True``: access is revoked NOW (the plan's ``ends_at``
          is moved into the past).
        - ``immediate=False`` (scheduled cancellation): the plan is marked
          cancelled but **remains ACTIVE** — feature access and quota
          consumption keep working — until its current ``ends_at``. Paid
          users keep access for the window they paid for; the plan simply
          will not renew.

        Args:
            user_id: User UUID
            immediate: If True, plan becomes inactive immediately.
                      If False, plan remains active until its current ends_at.
            session: Optional external session for transaction participation
            auth_context: Optional dict with caller info for authorization callback

        Returns:
            True if a plan was cancelled, False if no active plan found

        Raises:
            PlanAuthorizationError: If authorization callback returns False

        Example:
            # Stripe webhook: subscription deleted (immediate cancellation)
            await kit.plan_service.cancel_plan(user_id, immediate=True)

            # Stripe webhook: subscription scheduled for cancellation
            await kit.plan_service.cancel_plan(user_id, immediate=False)
        """
        # Check authorization if callback is configured
        await self._check_authorization("cancel_plan", user_id, auth_context)
        async with self._create_uow(session=session) as uow:
            result = await uow.plans.cancel_user_plan(user_id, immediate=immediate)

        # Invalidate user plan cache AFTER transaction commit. Skip with an
        # external session: the kit does not commit there — the caller owns
        # the transaction and must invalidate after committing.
        if result:
            if session is None:
                await self._user_plan_cache.invalidate(user_id)

            logger.info(
                "plan_cancelled",
                user_id=str(user_id),
                immediate=immediate,
            )

        return result

    async def resume_plan(
        self,
        user_id: UUID,
        session: AsyncSession | None = None,
        auth_context: dict[str, Any] | None = None,
    ) -> bool:
        """
        Undo a scheduled cancellation (``cancel_plan(immediate=False)``).

        Use this when a payment webhook says the subscription will renew again
        (Stripe/Polar "uncanceled"). The same plan row stays active, so its
        ``ends_at`` and usage counters are kept: unlike :meth:`assign_plan`,
        resuming does not hand the user a fresh quota.

        .. warning:: **SECURITY: Privileged Operation**

            See :meth:`assign_plan` for authorization requirements and
            ``auth_context`` usage.

        Args:
            user_id: User UUID
            session: Optional external session for transaction participation
            auth_context: Optional dict with caller info for authorization callback

        Returns:
            True if a cancelled plan was resumed, False if the active plan was
            not cancelled or there is no active plan

        Raises:
            PlanAuthorizationError: If authorization callback returns False
        """
        await self._check_authorization("resume_plan", user_id, auth_context)
        async with self._create_uow(session=session) as uow:
            result = await uow.plans.resume_user_plan(user_id)

        # Invalidate after commit; with an external session the caller owns
        # the transaction and must invalidate after committing.
        if result:
            if session is None:
                await self._user_plan_cache.invalidate(user_id)
            logger.info("plan_resumed", user_id=str(user_id))

        return result

    async def extend_plan(
        self,
        user_id: UUID,
        new_ends_at: date,
        session: AsyncSession | None = None,
        auth_context: dict[str, Any] | None = None,
        *,
        paid_until: date | None = None,
    ) -> UserPlan:
        """
        Extend user's current plan end date.

        Use this when a payment webhook indicates subscription renewal, or to keep
        access open for a grace period.

        It is for renewals that keep the billing day. A late payment that starts a
        new billing cycle on the day it is made can open two allowances here: the
        period running then, and the next one on the plan's reset day. For that,
        use :meth:`assign_plan`, once per payment (deduplicate on your side).

        The dates are stored as given, so an old renewal delivered late undoes a
        newer one. Running at the same moment as :meth:`assign_plan` for the
        user, this can raise ``UserPlanNotFoundError``; a retry works. After a
        plan has lapsed, the one ``assign_plan`` creates resets monthly limits on
        the day it starts, not on the provider's billing day.

        A plan with a grace period carries two dates: ``new_ends_at`` for access
        and ``paid_until`` for what was paid. Monthly limits start over only for
        paid time, so moving ``paid_until`` forward opens the next period, once:
        repeating the same call changes nothing.

        .. warning:: **SECURITY: Privileged Operation**

            This method modifies a user's subscription. See :meth:`assign_plan`
            for authorization requirements and ``auth_context`` usage.

        .. warning:: **Idempotency Not Handled**

            This method does NOT handle idempotency internally. Duplicate webhook
            calls with the same ``new_ends_at`` are idempotent (setting same date
            twice has no effect), but calls with different dates will override.

            **You must deduplicate webhook events** to prevent issues where a retry
            carries stale data. See :meth:`assign_plan` for implementation guidance.

        Args:
            user_id: User UUID
            new_ends_at: New plan end date
            session: Optional external session for transaction participation
            auth_context: Optional dict with caller info for authorization callback
            paid_until: End of the paid time (None keeps it; required with a new
                end date once the plan has one)

        Returns:
            Updated UserPlan entity

        Raises:
            UserPlanNotFoundError: If user has no active plan
            InvalidPlanDatesError: If paid_until is missing or outside the plan's dates
            PlanAuthorizationError: If authorization callback returns False

        Example:
            # Stripe webhook: invoice paid (renewal)
            await kit.plan_service.extend_plan(
                user_id=user.id,
                new_ends_at=datetime.fromisoformat(event.current_period_end).date(),
            )
        """
        # Check authorization if callback is configured
        await self._check_authorization("extend_plan", user_id, auth_context)
        async with self._create_uow(session=session) as uow:
            # Use FOR UPDATE to prevent concurrent modifications
            user_plan = await uow.plans.get_user_active_plan(user_id, for_update=True)
            if user_plan is None:
                raise UserPlanNotFoundError()

            updated_plan = await uow.plans.update_user_plan(
                user_plan,
                ends_at=new_ends_at,
                paid_until=_paid_until_for(user_plan, new_ends_at, paid_until),
            )

            if updated_plan is None:
                raise UserPlanNotFoundError()

        # Invalidate user plan cache AFTER transaction commit. Skip with an
        # external session: the kit does not commit there — the caller owns
        # the transaction and must invalidate after committing.
        if session is None:
            await self._user_plan_cache.invalidate(user_id)

        logger.info(
            "plan_extended",
            user_id=str(user_id),
            user_plan_id=str(user_plan.id),
            new_ends_at=str(new_ends_at),
        )

        return updated_plan

    async def update_plan_limits(
        self,
        user_id: UUID,
        custom_limits: dict[str, int],
        session: AsyncSession | None = None,
        auth_context: dict[str, Any] | None = None,
    ) -> UserPlan:
        """
        Update custom limits for user's current plan.

        Use this when you need to override plan limits for specific users
        (e.g., promotional offers, enterprise contracts).

        .. warning:: **SECURITY: Privileged Operation**

            This method modifies a user's quota limits, which can grant additional
            resources. This should typically be restricted to admin users only.
            See :meth:`assign_plan` for authorization requirements.

        .. warning:: **Idempotency Not Handled**

            This method does NOT handle idempotency internally. Duplicate calls
            with the same ``custom_limits`` are idempotent, but you should still
            deduplicate requests to avoid unnecessary database writes.

            See :meth:`assign_plan` for idempotency implementation guidance.

        Args:
            user_id: User UUID
            custom_limits: Custom limits override (e.g., {"api_calls": 10000})
            session: Optional external session for transaction participation
            auth_context: Optional dict with caller info for authorization callback

        Returns:
            Updated UserPlan entity

        Raises:
            UserPlanNotFoundError: If user has no active plan
            InvalidCustomLimitsError: If custom_limits values are invalid
            PlanAuthorizationError: If authorization callback returns False

        Example:
            # Give a user extra API calls
            await kit.plan_service.update_plan_limits(
                user_id=user.id,
                custom_limits={"api_calls": 10000, "ai_generation": 500},
            )
        """
        # Check authorization if callback is configured
        await self._check_authorization("update_plan_limits", user_id, auth_context)
        # Validate inputs
        self._validate_custom_limits(custom_limits)

        async with self._create_uow(session=session) as uow:
            # Use FOR UPDATE lock to prevent lost update in concurrent merges
            # Without this, two concurrent requests could each read the same
            # custom_limits, merge their own changes, and the second write
            # would overwrite the first's changes (lost update problem)
            user_plan = await uow.plans.get_user_active_plan(user_id, for_update=True)
            if user_plan is None:
                raise UserPlanNotFoundError()

            # Merge with existing custom limits (safe now due to row lock)
            merged_limits = {**user_plan.custom_limits, **custom_limits}

            updated_plan = await uow.plans.update_user_plan(
                user_plan,
                custom_limits=merged_limits,
            )

            if updated_plan is None:
                raise UserPlanNotFoundError()

        # Invalidate user plan cache AFTER transaction commit. Skip with an
        # external session: the kit does not commit there — the caller owns
        # the transaction and must invalidate after committing.
        if session is None:
            await self._user_plan_cache.invalidate(user_id)

        logger.info(
            "plan_limits_updated",
            user_id=str(user_id),
            user_plan_id=str(user_plan.id),
            custom_limits=custom_limits,
        )

        return updated_plan

    async def reset_usage(
        self,
        user_id: UUID,
        feature_code: str | None = None,
        session: AsyncSession | None = None,
        auth_context: dict[str, Any] | None = None,
    ) -> None:
        """
        Reset usage counters for a user.

        Use this when:
        - A new billing period starts
        - Manually resetting usage (e.g., customer support)
        - Testing

        .. warning:: **SECURITY: Privileged Operation**

            This method resets a user's usage counters, which effectively grants
            additional quota. This should typically be restricted to admin users
            or automated billing systems. See :meth:`assign_plan` for authorization
            requirements.

        .. warning:: **Idempotency Not Handled**

            This method does NOT handle idempotency internally. Duplicate calls
            will reset usage multiple times, which may cause incorrect billing
            if usage occurred between resets.

            **You must deduplicate requests** when calling from webhooks.
            See :meth:`assign_plan` for implementation guidance.

        Args:
            user_id: User UUID
            feature_code: Specific feature to reset (None = reset all features)
            session: Optional external session for transaction participation
            auth_context: Optional dict with caller info for authorization callback

        Raises:
            UserPlanNotFoundError: If user has no active plan
            FeatureNotFoundError: If feature_code doesn't exist
            PlanAuthorizationError: If authorization callback returns False

        Example:
            # Reset all usage for a user
            await kit.plan_service.reset_usage(user_id)

            # Reset specific feature usage
            await kit.plan_service.reset_usage(user_id, "api_calls")
        """
        # Check authorization if callback is configured
        await self._check_authorization("reset_usage", user_id, auth_context)
        async with self._create_uow(session=session) as uow:
            # Lock the active plan row so concurrent reset / assign_plan /
            # check_and_consume_quota observe a consistent snapshot.
            user_plan = await uow.plans.get_user_active_plan(user_id, for_update=True)
            if user_plan is None:
                raise UserPlanNotFoundError()

            if feature_code is not None:
                # Reset specific feature
                feature = await uow.plans.get_feature_by_code(feature_code)
                if feature is None:
                    raise FeatureNotFoundError(feature_code)

                await uow.usage.reset_usage(
                    user_plan.id,
                    feature.id,
                    anchor=user_plan.started_at,
                    paid_through=user_plan.paid_through,
                )

                logger.info(
                    "usage_reset",
                    user_id=str(user_id),
                    feature_code=feature_code,
                )
            else:
                # Reset all usage for this user plan in a single query
                reset_count = await uow.usage.reset_all_usage(
                    user_plan.id,
                    anchor=user_plan.started_at,
                    paid_through=user_plan.paid_through,
                )

                logger.info(
                    "all_usage_reset",
                    user_id=str(user_id),
                    features_reset=reset_count,
                )

    async def get_user_plan_or_none(
        self,
        user_id: UUID,
        session: AsyncSession | None = None,
    ) -> UserPlan | None:
        """
        Get user's active plan without raising an exception.

        Unlike get_user_plan(), returns None instead of raising
        UserPlanNotFoundError if the user has no active plan.

        Args:
            user_id: User UUID
            session: Optional external session for transaction participation

        Returns:
            UserPlan entity or None
        """
        async with self._create_uow(session=session, auto_commit=False) as uow:
            return await uow.plans.get_user_active_plan(user_id)

    async def get_user_plan_with_details(
        self,
        user_id: UUID,
        session: AsyncSession | None = None,
    ) -> tuple[UserPlan, Plan] | None:
        """
        Get user's active plan with full plan details.

        This is an optimized method that returns both the UserPlan and full Plan
        (with permissions and limits). Results are cached for performance.

        Use this when you need both the user's subscription info AND the plan
        details (e.g., for profile responses).

        Args:
            user_id: User UUID
            session: Optional external session for transaction participation

        Returns:
            Tuple of (UserPlan, Plan) or None if no active plan

        Example:
            result = await kit.plan_service.get_user_plan_with_details(user.id)
            if result:
                user_plan, plan = result
                # Access user_plan.started_at, user_plan.ends_at, etc.
                # Access plan.permissions, plan.limits, etc.
        """
        # Check cache first
        cached = await self._user_plan_cache.get(user_id)
        if cached is not None:
            user_plan, plan = cached
            # Check if plan has expired since caching
            if user_plan.is_expired:
                await self._user_plan_cache.invalidate(user_id)
                return None
            logger.debug("user_plan_cache_hit", user_id=str(user_id))
            return cached

        # Cache stampede protection: per-key locking with double-check.
        # OrderedDict + LRU eviction prevents unbounded growth under
        # high-cardinality user_id traffic.
        async with self._user_plan_fetch_locks_lock:
            if user_id in self._user_plan_fetch_locks:
                self._user_plan_fetch_locks.move_to_end(user_id)
            else:
                if len(self._user_plan_fetch_locks) >= MAX_FETCH_LOCKS:
                    _evict_unlocked_lock(self._user_plan_fetch_locks)
                self._user_plan_fetch_locks[user_id] = asyncio.Lock()
            lock = self._user_plan_fetch_locks[user_id]

        async with lock:
            # Double-check cache (another request might have populated it)
            cached = await self._user_plan_cache.get(user_id)
            if cached is not None:
                user_plan, plan = cached
                if user_plan.is_expired:
                    await self._user_plan_cache.invalidate(user_id)
                    return None
                return cached

            # Cache miss - fetch from DB
            fetch_ts = self._user_plan_cache.get_fetch_timestamp()

            async with self._create_uow(session=session, auto_commit=False) as uow:
                result = await uow.plans.get_user_active_plan_with_details(user_id)

            # After the UoW. Skip with an external session: the caller owns the
            # transaction, so we could be caching data that is never committed.
            if result is not None and session is None:
                user_plan, plan = result
                await self._cache_user_plan(user_id, user_plan, plan, fetch_ts)

            return result

    # =========================================================================
    # Cache Management
    # =========================================================================

    async def invalidate_plan_cache(self, plan_code: str) -> None:
        """
        Invalidate cached plan by code.

        Call this when a plan's permissions or limits change.

        Args:
            plan_code: Plan code to invalidate
        """
        await self._plan_cache.invalidate(plan_code)
        logger.debug("plan_cache_invalidated", plan_code=plan_code)

    async def invalidate_all_plan_cache(self) -> None:
        """
        Invalidate all cached plans.

        Call this when plans are modified globally.
        """
        await self._plan_cache.invalidate_all()

    async def invalidate_user_plan_cache(self, user_id: UUID) -> None:
        """
        Invalidate cached user plan by user ID.

        Call this when a user's plan assignment changes.

        Args:
            user_id: User UUID to invalidate
        """
        await self._user_plan_cache.invalidate(user_id)
        logger.debug("user_plan_cache_invalidated", user_id=str(user_id))

    async def invalidate_all_user_plan_cache(self) -> None:
        """
        Invalidate all cached user plans.

        Call this when plans are modified globally (e.g., plan limits change).
        """
        await self._user_plan_cache.invalidate_all()

    # =========================================================================
    # Plan Listing Methods (for public display)
    # =========================================================================

    async def get_all_plans(
        self,
        session: AsyncSession | None = None,
    ) -> list[Plan]:
        """
        Get all plans with their features and limits.

        This is an optimized method that loads all plans with their
        nested relationships in a minimal number of queries.

        Plans are cached as a complete list and individually for subsequent
        single-plan lookups.

        Args:
            session: Optional external session for transaction participation

        Returns:
            List of all Plan entities with permissions and limits
        """
        # Check cache first
        cached_plans = await self._plan_cache.get_all()
        if cached_plans is not None:
            return cached_plans

        # Stampede protection: serialize concurrent cold-cache fetches behind a
        # single lock so only one caller hits the DB. Reuses the per-key lock
        # dict with a sentinel that cannot collide with a plan code (plan codes
        # are validated as identifiers, never start with `__`).
        all_plans_key = "__all_plans__"
        async with self._fetch_locks_lock:
            if all_plans_key in self._fetch_locks:
                self._fetch_locks.move_to_end(all_plans_key)
            else:
                if len(self._fetch_locks) >= MAX_FETCH_LOCKS:
                    _evict_unlocked_lock(self._fetch_locks)
                self._fetch_locks[all_plans_key] = asyncio.Lock()
            lock = self._fetch_locks[all_plans_key]

        async with lock:
            # Double-check cache after acquiring the lock
            cached_plans = await self._plan_cache.get_all()
            if cached_plans is not None:
                return cached_plans

            # Get fetch timestamp BEFORE DB query for stale write prevention
            fetch_ts = self._plan_cache.get_fetch_timestamp()

            async with self._create_uow(session=session, auto_commit=False) as uow:
                plans = await uow.plans.get_all_plans()

            # Cache the complete list and individual plans after the UoW.
            # Best-effort: a cache failure must not turn a successful DB read
            # into an error (cache-standards.md). Skip with an external session:
            # the caller owns the transaction, so we could be caching data that
            # is never committed.
            if session is None:
                try:
                    await self._plan_cache.set_all(plans, fetched_at=fetch_ts)
                except Exception:
                    logger.warning("plan_cache_set_all_failed", exc_info=True)

            logger.debug(
                "all_plans_loaded",
                count=len(plans),
            )

            return plans

    async def get_all_features(
        self,
        session: AsyncSession | None = None,
    ) -> list[Feature]:
        """
        Get all features.

        Args:
            session: Optional external session for transaction participation

        Returns:
            List of all Feature entities
        """
        # Serve from the in-process cache while fresh. Skip the cache with an
        # external session: the caller owns the transaction and may read data
        # that is never committed.
        if (
            session is None
            and self._features_cache is not None
            and time.monotonic() - self._features_cached_at < self._features_cache_ttl
        ):
            return self._features_cache

        async with self._create_uow(session=session, auto_commit=False) as uow:
            features = await uow.plans.get_all_features()

            if session is None:
                self._features_cache = features
                self._features_cached_at = time.monotonic()

            logger.debug(
                "all_features_loaded",
                count=len(features),
            )

            return features
