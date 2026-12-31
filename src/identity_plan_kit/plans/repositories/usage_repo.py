"""Usage repository for tracking feature usage."""

from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from identity_plan_kit.plans.domain.entities import FeatureUsage, PeriodType
from identity_plan_kit.plans.models.feature_usage import FeatureUsageModel
from identity_plan_kit.plans.models.user_plan import UserPlanModel
from identity_plan_kit.shared.exceptions import BaseError, ValidationError
from identity_plan_kit.shared.logging import get_logger
from identity_plan_kit.shared.repository import BaseRepository, affected_rows
from identity_plan_kit.shared.uuid7 import uuid7

logger = get_logger(__name__)

# Default lifetime period boundaries (can be overridden via config)
DEFAULT_LIFETIME_START_YEAR = 2000
DEFAULT_LIFETIME_END_YEAR = 2100


def utc_today() -> date:
    """
    The day periods are computed for.

    A caller that needs one window in several places takes it once and passes it
    as ``on``, so midnight can't fall between them.
    """
    return datetime.now(UTC).date()


def _month_start(months: int, day: int) -> date:
    """``day`` of month number ``months`` (year * 12 + month - 1), or the month's last day."""
    year, month_index = divmod(months, 12)
    month = month_index + 1
    return date(year, month, min(day, monthrange(year, month)[1]))


def period_range(
    period: PeriodType | None,
    on: date | None = None,
    anchor: date | None = None,
    paid_through: date | None = None,
) -> tuple[date, date]:
    """
    First and last day of the period that contains ``on`` (default: today, UTC).

    Uses UTC so daily/monthly period boundaries don't shift with the
    deploy server's local timezone — every other date computation in the
    codebase uses ``datetime.now(UTC).date()``.

    A monthly period starts on ``anchor``'s day of the month (the plan's
    ``started_at``), or on that month's last day when the month is shorter.
    Each start is computed from ``anchor``, so it never drifts: an anchor on
    Jan 31 gives Jan 31, Feb 28, Mar 31. Without ``anchor`` it is the calendar
    month.

    A monthly period opens only if it starts before ``paid_through`` (the plan's
    ``paid_through``): from that date on, on a last day or in a grace period, the
    last paid period goes on, with the same dates. The first one always exists.
    """
    day = on or utc_today()

    if period == PeriodType.DAILY:
        return day, day
    if period == PeriodType.MONTHLY:
        anchor_day = anchor.day if anchor else 1
        if paid_through is not None:
            last_day = paid_through - timedelta(days=1)
            day = min(day, max(last_day, anchor) if anchor else last_day)
        months = day.year * 12 + day.month - 1
        if day < _month_start(months, anchor_day):
            months -= 1
        next_start = _month_start(months + 1, anchor_day)
        return _month_start(months, anchor_day), next_start - timedelta(days=1)
    # No period = lifetime (use far future date)
    return (
        date(DEFAULT_LIFETIME_START_YEAR, 1, 1),
        date(DEFAULT_LIFETIME_END_YEAR, 12, 31),
    )


class QuotaExceededInRepoError(BaseError):
    """Repo-internal signal that atomic quota check exceeded the limit.

    Translated by the service layer into the public ``QuotaExceededError``.
    """

    code = "QUOTA_EXCEEDED_INTERNAL"
    message = "Quota exceeded"
    status_code = 429

    def __init__(self, current_usage: int, limit: int, requested: int) -> None:
        self.current_usage = current_usage
        self.limit = limit
        self.requested = requested
        super().__init__(message="Quota exceeded")


def _current_counters(anchor: date, paid_through: date) -> ColumnElement[bool]:
    """The counters in use today: their period contains today, or it is the last paid month."""
    today = utc_today()
    start, end = period_range(
        PeriodType.MONTHLY, on=today, anchor=anchor, paid_through=paid_through
    )
    return or_(
        and_(FeatureUsageModel.start_period <= today, FeatureUsageModel.end_period >= today),
        and_(FeatureUsageModel.start_period == start, FeatureUsageModel.end_period == end),
    )


class UsageRepository(BaseRepository[FeatureUsageModel, FeatureUsage]):
    """Repository for feature usage data access."""

    _model_class = FeatureUsageModel
    _entity_class = FeatureUsage

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def lock_counters(self, user_plan_id: UUID) -> None:
        """
        Serialize changes that touch the credit pool. Take it before any counter.

        They change two counters each, so without it two of them, or one and a
        usage reset, can wait for each other. Charges of features without a cost
        don't take it and aren't blocked by it.

        Args:
            user_plan_id: User plan UUID
        """
        await self._session.execute(
            select(UserPlanModel.id)
            .where(UserPlanModel.id == user_plan_id)
            .with_for_update(key_share=True)  # FOR NO KEY UPDATE
        )

    async def get_current_usage(
        self,
        user_plan_id: UUID,
        feature_id: UUID,
        period: PeriodType | None,
        *,
        anchor: date,
        paid_through: date,
        on: date | None = None,
    ) -> int:
        """
        Get current usage for a feature in the current period.

        Args:
            user_plan_id: User plan UUID
            feature_id: Feature UUID
            period: Period type (daily/monthly/None)
            anchor: The plan's ``started_at``; monthly periods start on its day
            paid_through: The plan's ``paid_through``; no month opens from it on
            on: The day whose period this is (default: today, UTC)

        Returns:
            Current usage count
        """
        start, end = self._get_period_range(period, anchor, on, paid_through=paid_through)

        stmt = select(FeatureUsageModel.feature_usage).where(
            FeatureUsageModel.user_plan_id == user_plan_id,
            FeatureUsageModel.feature_id == feature_id,
            FeatureUsageModel.start_period == start,
            FeatureUsageModel.end_period == end,
        )
        result = await self._session.execute(stmt)
        usage = result.scalar_one_or_none()

        return usage or 0

    async def record_usage(
        self,
        user_plan_id: UUID,
        feature_id: UUID,
        amount: int,
        period: PeriodType | None,
        *,
        anchor: date,
        paid_through: date,
        on: date | None = None,
    ) -> int:
        """
        Record feature usage, creating or updating the usage record.

        Uses upsert for atomicity.

        Args:
            user_plan_id: User plan UUID
            feature_id: Feature UUID
            amount: Amount to add
            period: Period type
            anchor: The plan's ``started_at``; monthly periods start on its day
            paid_through: The plan's ``paid_through``; no month opens from it on
            on: The day whose period this is (default: today, UTC)

        Returns:
            New total usage

        Raises:
            ValidationError: If amount is not a positive integer
        """
        # A negative or zero amount would let callers reset their counter
        # via `feature_usage + amount` and bypass the quota.
        if amount <= 0:
            raise ValidationError(message=f"amount must be a positive integer, got {amount}")

        start, end = self._get_period_range(period, anchor, on, paid_through=paid_through)

        # Upsert usage record
        stmt = insert(FeatureUsageModel).values(
            id=uuid7(),
            user_plan_id=user_plan_id,
            feature_id=feature_id,
            feature_usage=amount,
            start_period=start,
            end_period=end,
        )
        stmt = stmt.on_conflict_do_update(
            constraint="uq_usage_plan_feature_period",
            set_={"feature_usage": FeatureUsageModel.feature_usage + amount},
        ).returning(FeatureUsageModel.feature_usage)

        result = await self._session.execute(stmt)
        new_usage = result.scalar_one()
        await self._session.flush()

        return new_usage

    async def atomic_check_and_consume(
        self,
        user_plan_id: UUID,
        feature_id: UUID,
        amount: int,
        limit: int,
        period: PeriodType | None,
        *,
        anchor: date,
        paid_through: date,
        on: date | None = None,
    ) -> int:
        """
        Atomically check quota and consume if within limit.

        P0 FIX: Prevents TOCTOU race condition by using conditional UPDATE/INSERT
        that only succeeds if the resulting usage is within the limit.

        For unlimited quotas (limit=-1), this always succeeds.

        Args:
            user_plan_id: User plan UUID
            feature_id: Feature UUID
            amount: Amount to consume (0 = no-op, returns current usage)
            limit: Usage limit (-1 for unlimited)
            period: Period type
            anchor: The plan's ``started_at``; monthly periods start on its day
            paid_through: The plan's ``paid_through``; no month opens from it on
            on: The day whose period this is (default: today, UTC)

        Returns:
            New total usage after consumption

        Raises:
            QuotaExceededInRepoError: If consumption would exceed limit
            ValidationError: If amount is negative
        """
        if amount < 0:
            raise ValidationError(message=f"amount must be a non-negative integer, got {amount}")

        # amount=0 is a no-op: return current usage without touching the counter.
        if amount == 0:
            return await self.get_current_usage(
                user_plan_id, feature_id, period, anchor=anchor, paid_through=paid_through, on=on
            )

        start, end = self._get_period_range(period, anchor, on, paid_through=paid_through)

        # For unlimited, just record usage without checking
        if limit == -1:
            return await self.record_usage(
                user_plan_id,
                feature_id,
                amount,
                period,
                anchor=anchor,
                paid_through=paid_through,
                on=on,
            )

        # Check if initial amount alone exceeds limit (fast fail).
        # Fetch real current usage so the error surfaces accurate numbers
        # to clients instead of a misleading current_usage=0.
        if amount > limit:
            current = await self.get_current_usage(
                user_plan_id, feature_id, period, anchor=anchor, paid_through=paid_through, on=on
            )
            raise QuotaExceededInRepoError(current_usage=current, limit=limit, requested=amount)

        # Use INSERT...ON CONFLICT DO UPDATE with WHERE clause for atomic operation
        # This handles both new record creation and existing record update atomically
        #
        # The WHERE clause on ON CONFLICT DO UPDATE ensures:
        # - INSERT succeeds if no conflict and amount <= limit (guaranteed by check above)
        # - UPDATE only happens if current_usage + amount <= limit
        #
        # If WHERE clause fails (limit would be exceeded), RETURNING returns nothing
        upsert_stmt = insert(FeatureUsageModel).values(
            id=uuid7(),
            user_plan_id=user_plan_id,
            feature_id=feature_id,
            feature_usage=amount,
            start_period=start,
            end_period=end,
        )

        upsert_stmt = upsert_stmt.on_conflict_do_update(
            constraint="uq_usage_plan_feature_period",
            set_={"feature_usage": FeatureUsageModel.feature_usage + amount},
            # Only update if the new total is within the limit
            where=FeatureUsageModel.feature_usage + amount <= limit,
        ).returning(FeatureUsageModel.feature_usage)

        result = await self._session.execute(upsert_stmt)
        new_usage = result.scalar_one_or_none()

        if new_usage is not None:
            await self._session.flush()
            return new_usage

        # RETURNING was None - this means ON CONFLICT DO UPDATE's WHERE clause
        # didn't match (limit would be exceeded)
        # Get current usage for the error message
        current = await self.get_current_usage(
            user_plan_id, feature_id, period, anchor=anchor, paid_through=paid_through, on=on
        )
        raise QuotaExceededInRepoError(current_usage=current, limit=limit, requested=amount)

    async def release_usage(
        self,
        user_plan_id: UUID,
        feature_id: UUID,
        amount: int,
        *,
        period_start: date,
        period_end: date,
    ) -> int:
        """
        Give back usage in one period, never going below zero.

        The row is matched on both ends of the window, so it is exactly the one
        that was charged.

        Args:
            user_plan_id: User plan UUID
            feature_id: Feature UUID
            amount: Amount to give back
            period_start: First day of the period to give back to
            period_end: Last day of that period

        Returns:
            New total usage (0 when the period has no usage record)

        Raises:
            ValidationError: If amount is not a positive integer
        """
        if amount <= 0:
            raise ValidationError(message=f"amount must be a positive integer, got {amount}")

        stmt = (
            update(FeatureUsageModel)
            .where(
                FeatureUsageModel.user_plan_id == user_plan_id,
                FeatureUsageModel.feature_id == feature_id,
                FeatureUsageModel.start_period == period_start,
                FeatureUsageModel.end_period == period_end,
            )
            .values(feature_usage=func.greatest(FeatureUsageModel.feature_usage - amount, 0))
            .returning(FeatureUsageModel.feature_usage)
        )
        result = await self._session.execute(stmt)
        new_usage = result.scalar_one_or_none()
        await self._session.flush()

        return new_usage or 0

    async def get_all_usage(
        self,
        user_plan_id: UUID,
        *,
        anchor: date,
        paid_through: date,
    ) -> list[FeatureUsage]:
        """
        Get all current usage for a user plan.

        Args:
            user_plan_id: User plan UUID
            anchor: The plan's ``started_at``
            paid_through: The plan's ``paid_through``

        Returns:
            List of current usage records
        """
        stmt = (
            select(FeatureUsageModel)
            .options(selectinload(FeatureUsageModel.feature))
            .where(
                FeatureUsageModel.user_plan_id == user_plan_id,
                _current_counters(anchor, paid_through),
            )
        )
        result = await self._session.execute(stmt)
        models = result.scalars().all()

        return [self._to_entity(m) for m in models]

    async def reset_usage(
        self,
        user_plan_id: UUID,
        feature_id: UUID,
        *,
        anchor: date,
        paid_through: date,
    ) -> None:
        """
        Reset usage for a feature (manual reset).

        Args:
            user_plan_id: User plan UUID
            feature_id: Feature UUID
            anchor: The plan's ``started_at``
            paid_through: The plan's ``paid_through``
        """
        stmt = (
            update(FeatureUsageModel)
            .where(
                FeatureUsageModel.user_plan_id == user_plan_id,
                FeatureUsageModel.feature_id == feature_id,
                _current_counters(anchor, paid_through),
            )
            .values(feature_usage=0)
        )
        await self._session.execute(stmt)
        await self._session.flush()

    async def reset_all_usage(
        self,
        user_plan_id: UUID,
        *,
        anchor: date,
        paid_through: date,
    ) -> int:
        """
        Reset all usage for a user plan in a single query.

        More efficient than calling reset_usage() in a loop.

        Args:
            user_plan_id: User plan UUID
            anchor: The plan's ``started_at``
            paid_through: The plan's ``paid_through``

        Returns:
            Number of usage records reset
        """
        stmt = (
            update(FeatureUsageModel)
            .where(
                FeatureUsageModel.user_plan_id == user_plan_id,
                _current_counters(anchor, paid_through),
            )
            .values(feature_usage=0)
        )
        result = await self._session.execute(stmt)
        await self._session.flush()
        return affected_rows(result)

    def _get_period_range(
        self,
        period: PeriodType | None,
        anchor: date,
        on: date | None = None,
        *,
        paid_through: date | None = None,
    ) -> tuple[date, date]:
        """Get start and end dates of the period that ``on`` is counted in."""
        return period_range(period, on=on, anchor=anchor, paid_through=paid_through)

    def _to_entity(
        self,
        model: FeatureUsageModel,
        extra_fields: dict[str, Any] | None = None,  # noqa: ARG002 - matches BaseRepository contract
    ) -> FeatureUsage:
        """
        Convert model to entity.

        Note: This method expects the feature relationship to be loaded.
        """
        if model.feature is None:
            logger.error(
                "feature_usage_missing_feature_relationship",
                feature_usage_id=str(model.id),
                feature_id=str(model.feature_id),
            )
            raise RuntimeError(
                f"FeatureUsage {model.id} has no feature loaded. "
                "Ensure selectinload(FeatureUsageModel.feature) is used in the query."
            )

        return FeatureUsage(
            id=model.id,
            user_plan_id=model.user_plan_id,
            feature_id=model.feature_id,
            feature_code=model.feature.code,
            usage=model.feature_usage,
            start_period=model.start_period,
            end_period=model.end_period,
        )
